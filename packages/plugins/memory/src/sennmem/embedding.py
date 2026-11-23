"""Local llama.cpp embedding server: lifecycle and a loopback-only client.

The server runs ``[embedding]`` from ``config/model_config.toml`` (validated by
``tei_memory.model_config``) in its own session. Its PID file records the exact
argv and kernel start time, so ``stop`` signals only the process this module
started. Nothing is downloaded (``--offline``) and text is sent only to a
loopback origin. Inputs longer than the configured context fail; they are
never truncated.
"""
from __future__ import annotations

from contextlib import contextmanager
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import signal
import socket
import subprocess
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
import urllib.request

from ._owned_server import spawn as spawn_owned_server

SERVER_STATE = 'server.json'
SERVER_LOG = 'server.log'


class EmbeddingError(RuntimeError):
    pass


def embedding_settings(model_config):
    """Return the validated ``[embedding]`` table of a loaded model configuration."""
    from packages.plugins.memory.src.tei_memory.model_config import _validate_embedding

    settings = model_config.get('embedding')
    if settings is None:
        raise EmbeddingError('Model configuration has no [embedding] table')
    _validate_embedding(settings)
    if not settings['enabled']:
        raise EmbeddingError('[embedding] is disabled')
    return dict(settings)


def file_sha256(path):
    digest = hashlib.sha256()
    with Path(path).open('rb') as stream:
        while block := stream.read(1 << 22):
            digest.update(block)
    return digest.hexdigest()


def _endpoint(settings):
    url = urlsplit(settings['base_url'])
    return url.hostname, url.port or (443 if url.scheme == 'https' else 80)


def server_argv(settings, log_path):
    host, port = _endpoint(settings)
    context = str(settings['context_tokens'])
    # One slot keeps the whole context per input; batch == ubatch lets a
    # non-causal model encode a full-context input in one pass.
    return [settings['server'], '-m', settings['model_path'], '--embedding', '--pooling', settings['pooling'],
            '-c', context, '-b', context, '-ub', context, '-np', '1', '-ngl', str(settings['gpu_layers']),
            '--host', host, '--port', str(port), '--no-webui', '--offline', '--log-file', str(log_path),
            '-to', str(max(1, math.ceil(settings['timeout'])))]


def _start_time(pid):
    """Kernel start time (clock ticks) of a live process, or None."""
    try:
        stat = Path(f'/proc/{pid}/stat').read_text()
    except OSError:
        return None
    return int(stat[stat.rindex(')') + 2:].split()[19])


def _argv(pid):
    try:
        return Path(f'/proc/{pid}/cmdline').read_bytes().rstrip(b'\0').decode().split('\0')
    except OSError:
        return None


def _runs(pid, argv):
    """The process executes argv; a script's interpreter may precede it (shebang)."""
    actual = _argv(pid)
    return actual is not None and len(actual) >= len(argv) and actual[len(actual) - len(argv):] == argv


def _owned(record):
    """True only while the recorded process is the exact one this module started."""
    pid = record['pid']
    return _start_time(pid) == record['start_time'] and _runs(pid, record['argv'])


def _port_open(host, port):
    try:
        with socket.create_connection((host, port), timeout=0.5):
            return True
    except OSError:
        return False


def _reap(pid, *, block=False):
    """Collect a child of this process; other processes are reaped by their parent."""
    try:
        os.waitpid(pid, 0 if block else os.WNOHANG)
    except ChildProcessError:
        pass


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        raise EmbeddingError('Embedding server attempted a redirect')


class EmbeddingClient:
    """Minimal client for llama-server ``/health``, ``/props``, ``/tokenize`` and ``/v1/embeddings``."""

    def __init__(self, base_url, *, timeout, max_tokens, model_name='embedding'):
        from packages.plugins.memory.src.tei_memory.model_config import _validate_embedding

        probe = {'enabled': True, 'type': 'llama_cpp_server', 'name': model_name, 'server': '/x',
                 'model_path': '/x', 'base_url': base_url, 'pooling': 'cls', 'context_tokens': max_tokens,
                 'gpu_layers': 0, 'timeout': timeout}
        _validate_embedding(probe)  # same loopback, limit and timeout rules as the configuration
        self.base_url = base_url.rstrip('/')
        self.timeout = timeout
        self.max_tokens = max_tokens
        self.model_name = model_name
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())

    @classmethod
    def from_settings(cls, settings):
        return cls(settings['base_url'], timeout=settings['timeout'], max_tokens=settings['context_tokens'],
                   model_name=settings['name'])

    def _request(self, path, payload=None, *, timeout=None):
        data = None if payload is None else json.dumps(payload, ensure_ascii=False).encode()
        request = urllib.request.Request(self.base_url + path, data=data, method='GET' if data is None else 'POST',
                                         headers={'Content-Type': 'application/json'})
        try:
            with self._opener.open(request, timeout=timeout or self.timeout) as response:
                return response.status, json.loads(response.read() or b'null')
        except HTTPError as error:
            body = error.read()[:400].decode(errors='replace')
            return error.code, {'error': body}
        except (URLError, OSError, ValueError) as error:
            raise EmbeddingError(f'Embedding server request {path} failed: {type(error).__name__}') from error

    def healthy(self):
        try:
            status, _ = self._request('/health', timeout=2)
        except EmbeddingError:
            return False
        return status == 200

    def props(self):
        status, body = self._request('/props')
        if status != 200 or not isinstance(body, dict):
            raise EmbeddingError(f'/props returned HTTP {status}')
        return body

    def token_count(self, text):
        status, body = self._request('/tokenize', {'content': text, 'add_special': True})
        tokens = body.get('tokens') if isinstance(body, dict) else None
        if status != 200 or not isinstance(tokens, list):
            raise EmbeddingError(f'/tokenize returned HTTP {status}')
        return len(tokens)

    def token_counts(self, texts):
        return [self.token_count(text) for text in texts]

    def embed(self, texts, *, batch_size=32, counts=None):
        """L2-normalised float32 vectors in input order; overlong or empty input fails."""
        import numpy as np

        texts = list(texts)
        if any(not isinstance(text, str) or not text.strip() for text in texts):
            raise ValueError('Embedding inputs must be nonblank strings')
        counts = self.token_counts(texts) if counts is None else list(counts)
        overlong = [index for index, count in enumerate(counts) if count > self.max_tokens]
        if overlong:
            raise ValueError(f'{len(overlong)} inputs exceed {self.max_tokens} tokens; first index {overlong[0]}')
        vectors = []
        for start in range(0, len(texts), batch_size):
            batch = texts[start:start + batch_size]
            status, body = self._request('/v1/embeddings', {'input': batch, 'model': self.model_name,
                                                            'encoding_format': 'float'})
            rows = body.get('data') if isinstance(body, dict) else None
            if status != 200 or not isinstance(rows, list) or len(rows) != len(batch):
                raise EmbeddingError(f'/v1/embeddings returned HTTP {status} with an unexpected body')
            rows = sorted(rows, key=lambda row: row.get('index', -1))
            if [row.get('index') for row in rows] != list(range(len(batch))):
                raise EmbeddingError('/v1/embeddings returned misaligned indices')
            matrix = np.asarray([row.get('embedding') for row in rows], dtype=np.float32)
            if matrix.ndim != 2 or not np.isfinite(matrix).all() or (vectors and matrix.shape[1] != vectors[0].shape[1]):
                raise EmbeddingError('/v1/embeddings returned malformed vectors')
            norms = np.linalg.norm(matrix, axis=1, keepdims=True)
            if (norms == 0).any():
                raise EmbeddingError('/v1/embeddings returned a zero vector')
            vectors.append(matrix / norms)
        return np.concatenate(vectors) if vectors else np.zeros((0, 0), dtype=np.float32)


class LlamaServer:
    """Start, inspect and stop one llama-server owned through ``state_dir``."""

    def __init__(self, settings, state_dir, *, process_owned=False):
        self.settings = dict(settings)
        self.state_dir = Path(state_dir).absolute()
        self.process_owned = process_owned
        self.client = EmbeddingClient.from_settings(self.settings)

    @contextmanager
    def _lock(self):
        self.state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        with (self.state_dir / 'server.lock').open('a') as stream:
            try:
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as error:
                raise EmbeddingError('Another embedding-server command holds this state directory') from error
            yield

    def _record(self):
        path = self.state_dir / SERVER_STATE
        if not path.exists():
            return None
        record = json.loads(path.read_text())
        if not isinstance(record, dict) or not {'pid', 'start_time', 'argv'} <= set(record):
            raise EmbeddingError(f'Unrecognised embedding server state: {path}')
        return record

    def _write_record(self, record):
        path = self.state_dir / SERVER_STATE
        temporary = path.with_name(path.name + '.tmp')
        temporary.write_text(json.dumps(record, ensure_ascii=False, indent=1) + '\n')
        os.replace(temporary, path)

    def status(self):
        record = self._record()
        running = bool(record) and _owned(record)
        result = {'running': running, 'healthy': running and self.client.healthy(),
                  'base_url': self.settings['base_url'], 'state_dir': str(self.state_dir)}
        if record:
            result.update({key: record[key] for key in ('pid', 'model_path', 'model_sha256', 'started_at')
                           if key in record})
            result['stale_state'] = not running
        return result

    def start(self, *, startup_timeout=180.0):
        """Start (or adopt the already running owned) server; returns its state record."""
        with self._lock():
            record = self._record()
            if record and _owned(record):
                if not self._wait_healthy(record['pid'], startup_timeout):
                    raise EmbeddingError('The running embedding server never became healthy')
                return record
            host, port = _endpoint(self.settings)
            if _port_open(host, port):
                raise EmbeddingError(f'{host}:{port} is already in use by a process this state does not own')
            for key in ('server', 'model_path'):
                if not Path(self.settings[key]).is_file():
                    raise EmbeddingError(f'embedding.{key} does not exist: {self.settings[key]}')
            model_sha256 = file_sha256(self.settings['model_path'])
            log_path = self.state_dir / SERVER_LOG
            argv = server_argv(self.settings, log_path)
            environment = {key: value for key, value in os.environ.items() if not key.lower().endswith('_proxy')}
            spawn = spawn_owned_server if self.process_owned else subprocess.Popen
            with open(os.devnull, 'rb') as stdin, (self.state_dir / 'server.stdout.log').open('ab') as stdout:
                process = spawn(argv, stdin=stdin, stdout=stdout, stderr=subprocess.STDOUT,
                                start_new_session=True, env=environment, close_fds=True)
            start_time = None
            for _ in range(100):
                start_time = _start_time(process.pid)
                if start_time is not None and _runs(process.pid, argv):
                    break
                time.sleep(0.02)
            else:
                process.kill()
                process.wait()
                raise EmbeddingError(f'Embedding server exited or never exec\'d its argv; see {log_path}')
            record = {'pid': process.pid, 'start_time': start_time, 'argv': argv,
                      'model_path': self.settings['model_path'], 'model_sha256': model_sha256,
                      'base_url': self.settings['base_url'], 'started_at': time.time()}
            self._write_record(record)
            if not self._wait_healthy(process.pid, startup_timeout, process):
                self._abandon(record)
                raise EmbeddingError(f'Embedding server did not become healthy; see {log_path}')
            try:
                props = self.client.props()
            except EmbeddingError:
                self._abandon(record)
                raise
            reported = props.get('model_path')
            if reported is None or Path(reported).resolve() != Path(self.settings['model_path']).resolve():
                self._abandon(record)
                raise EmbeddingError('Embedding server does not report the configured model path')
            record['props'] = {key: props[key] for key in ('model_path', 'build_info', 'total_slots') if key in props}
            self._write_record(record)
            return record

    def _wait_healthy(self, pid, timeout, process=None):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if process is not None and process.poll() is not None:
                return False
            if process is None and _start_time(pid) is None:
                return False
            if self.client.healthy():
                return True
            time.sleep(0.25)
        return False

    def _terminate(self, record, *, grace=20.0):
        pid = record['pid']
        if not _owned(record):
            _reap(pid)
            return False
        try:
            group = pid if os.getpgid(pid) == pid else None
        except ProcessLookupError:
            return True
        (os.killpg if group else os.kill)(pid, signal.SIGTERM)
        deadline = time.monotonic() + grace
        while time.monotonic() < deadline:
            if not _owned(record):
                # Not owned any more means it is exiting; collect it if it is our child.
                _reap(pid, block=True)
                return True
            _reap(pid)
            time.sleep(0.1)
        if _owned(record):
            (os.killpg if group else os.kill)(pid, signal.SIGKILL)
        _reap(pid, block=True)
        return True

    def _abandon(self, record):
        self._terminate(record)
        (self.state_dir / SERVER_STATE).unlink(missing_ok=True)

    def stop(self, *, grace=20.0):
        """Stop the owned server; a stale or foreign record is removed without signalling."""
        with self._lock():
            record = self._record()
            if record is None:
                return {'stopped': False, 'reason': 'not_running'}
            stopped = self._terminate(record, grace=grace)
            (self.state_dir / SERVER_STATE).unlink()
            return {'stopped': stopped, 'reason': 'terminated' if stopped else 'stale_state', 'pid': record['pid']}


@contextmanager
def running_server(settings, state_dir, *, startup_timeout=180.0):
    """Yield (client, record); stops the server afterwards only if this call started it."""
    server = LlamaServer(settings, state_dir)
    existed = server.status()['running']
    record = server.start(startup_timeout=startup_timeout)
    try:
        yield server.client, record
    finally:
        if not existed:
            server.stop()
