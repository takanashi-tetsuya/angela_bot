"""Content-bound model checkpoints for resumable index construction."""
from __future__ import annotations

from copy import deepcopy
import fcntl
import hashlib
import inspect
import json
import os
from pathlib import Path
from threading import RLock
from uuid import uuid4


def encoded(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()


def digest(value):
    return hashlib.sha256(encoded(value)).hexdigest()


def atomic_json(path, value):
    path = Path(path)
    temporary = path.with_name('.' + path.name + '.' + uuid4().hex)
    try:
        with temporary.open('xb') as stream:
            os.chmod(temporary, 0o600)
            stream.write(encoded(value) + b'\n')
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def model_identity(backend):
    """Keys are excluded; provider/model, prompts and adapter implementation bind replay."""
    from packages.plugins.memory.src.tei_memory.model_config import public_config
    if not hasattr(backend, '_config') or not hasattr(backend, 'purpose'):
        raise ValueError('Injected model journals require an explicit identity')
    source = Path(inspect.getfile(type(backend)))
    from . import policies
    identity = {'purpose': backend.purpose, 'config': public_config(backend._config),
            'adapter_sha256': hashlib.sha256(source.read_bytes()).hexdigest(),
            'exploration_prompt_sha256': hashlib.sha256(policies.EXPLORATION_PROMPT.encode()).hexdigest()}
    settings = backend._config.get('purposes', {}).get(backend.purpose, {})
    provider = next((row for row in backend._config.get('provider', [])
                     if row['name'] == settings.get('provider')), {})
    if provider.get('type') == 'antigravity_cli':
        from packages.plugins.memory.src.tei_memory.antigravity_cli import ANTIGRAVITY_ARGV_VARIANT, TIMEOUT_POLICY
        # A numeric timeout alone cannot distinguish a wall-clock deadline
        # from a progress-renewed idle interval in saved model receipts.
        identity['transport'] = {'argv_variant': ANTIGRAVITY_ARGV_VARIANT,
                                 'timeout_policy': TIMEOUT_POLICY}
    if getattr(backend, 'token_budget', None) is not None:
        from . import wire_references
        # Logical requests can remain identical while their actual wire changes.
        # Bind the codec too, so old responses cannot silently cross that boundary.
        identity['wire_references'] = {'version': wire_references.VERSION,
            'implementation_sha256': hashlib.sha256(Path(wire_references.__file__).read_bytes()).hexdigest()}
    return identity


class ModelJournal:
    """Cache raw completed replies, including later-rejected semantic outputs.

    A repeated invalid semantic result is replayed, never rerolled to pass.
    Transport failures are preserved separately and remain retryable under the
    configured transport policy on a later explicit workflow invocation.
    """

    def __init__(self, backend, root, *, identity=None, on_result=None, result_lock=None):
        self.backend = backend
        self.root = Path(root).resolve()
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.root.chmod(0o700)
        self.identity = digest(model_identity(backend) if identity is None else identity)
        if hasattr(backend, 'purpose'):
            self.purpose = backend.purpose
        self.artifact_root = getattr(backend, 'artifact_root', self.root)
        self.request_max_chars = getattr(backend, 'request_max_chars', 200_000)
        self.on_result = on_result
        # Workflows sharing one state callback across model purposes supply one
        # shared lock. It protects only counters/callback writes, never a model
        # request, file-key wait or receipt validation.
        self._result_lock = result_lock if result_lock is not None else RLock()
        self.calls = self.reused = 0

    def _binding(self, payload):
        request_sha = digest(payload)
        key = digest({'identity': self.identity, 'request': request_sha})
        return request_sha, key, self.root / (key + '.json')

    def _read_receipt(self, path, request_sha):
        try:
            receipt = json.loads(path.read_bytes())
        except (ValueError, UnicodeError) as error:
            raise ValueError('Model journal binding or integrity mismatch') from error
        if (not isinstance(receipt, dict)
                or set(receipt) != {'version', 'identity', 'request_sha256', 'output', 'output_sha256'}
                or type(receipt['version']) is not int or receipt['version'] != 1
                or receipt['identity'] != self.identity or receipt['request_sha256'] != request_sha
                or not isinstance(receipt['output'], dict)
                or digest(receipt['output']) != receipt['output_sha256']):
            raise ValueError('Model journal binding or integrity mismatch')
        return receipt['output']

    def has_result(self, payload):
        """Check an exact completed receipt without calls, counters or callbacks.

        Receipt publication is atomic. An existing corrupt or mismatched file
        raises instead of pretending it is a cache miss and rerolling a reply.
        This probe does not create a lock file or contact the backend.
        """
        request_sha, _, path = self._binding(payload)
        if not path.exists() and not path.is_symlink():
            return False
        self._read_receipt(path, request_sha)
        return True

    def request(self, payload):
        request_sha, key, path = self._binding(payload)
        lock = self.root / (key + '.lock')
        with lock.open('a+b') as stream:
            os.chmod(lock, 0o600)
            fcntl.flock(stream, fcntl.LOCK_EX)
            if path.exists():
                output = self._read_receipt(path, request_sha)
                reused = True
            else:
                try:
                    output = self.backend.request(deepcopy(payload))
                    if not isinstance(output, dict):
                        raise ValueError('Model output must be an object')
                    output_sha = digest(output)
                except Exception as error:
                    atomic_json(self.root / (key + '.failure.' + uuid4().hex + '.json'), {
                        'identity': self.identity, 'request_sha256': request_sha,
                        'error_type': type(error).__name__})
                    raise
                atomic_json(path, {'version': 1, 'identity': self.identity, 'request_sha256': request_sha,
                                   'output': output, 'output_sha256': output_sha})
                reused = False
        with self._result_lock:
            if reused:
                self.reused += 1
            else:
                self.calls += 1
            if self.on_result is not None:
                self.on_result({'purpose': getattr(self, 'purpose', None), 'task': payload.get('task'),
                                'request_sha256': request_sha, 'reused': reused})
        return deepcopy(output)
