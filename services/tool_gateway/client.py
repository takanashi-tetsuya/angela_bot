"""One private tool service per authenticated connection; approval IDs never cross pipes."""
import json
import os
import selectors
import subprocess
import sys
from threading import Lock
from time import monotonic

from packages.protocol.contracts.paths import application_home
from packages.protocol.contracts.tool_limits import TOOL_FRAME_BYTES as MAX_FRAME


class GatewayClient:
    _service_args = ("-m", "services.tool_gateway.server")

    def __init__(self):
        self._process = None
        self._closed = False
        self._lifecycle = Lock()
        self._io = Lock()

    def _worker(self):
        with self._lifecycle:
            if self._closed:
                raise OSError("Tool service is closed")
            if self._process is None:
                env = {"PATH": os.defpath, "LC_ALL": "C.UTF-8", "PYTHONDONTWRITEBYTECODE": "1",
                       "ANGELA_HOME": str(application_home())}
                for key in ("MODEL_CONFIG_PATH", "ANGELA_GUARDIAN_BIN", "ANGELA_REVIEWED_TESTS", "ANGELA_REVIEWED_TEST_FILE", "ANGELA_REVIEWED_TEST_SHA256"):
                    if key in os.environ:
                        env[key] = os.environ[key]
                self._process = subprocess.Popen(
                    [sys.executable, "-I", *self._service_args],
                    env=env, cwd="/", stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL, bufsize=0, close_fds=True,
                )
            return self._process

    def _exchange(self, message):
        wire = (json.dumps(message, ensure_ascii=False, allow_nan=False) + "\n").encode()
        if len(wire) > MAX_FRAME:
            raise ValueError("Gateway request exceeds the size limit")
        with self._io:
            worker = self._worker()
            try:
                pending = memoryview(wire)
                result = bytearray()
                deadline = monotonic() + 90
                with selectors.DefaultSelector() as ready:
                    ready.register(worker.stdin, selectors.EVENT_WRITE)
                    ready.register(worker.stdout, selectors.EVENT_READ)
                    while not result.endswith(b"\n"):
                        events = ready.select(max(0, deadline - monotonic()))
                        if not events or monotonic() > deadline:
                            raise TimeoutError("Tool service timed out")
                        for key, _ in events:
                            if key.fileobj is worker.stdin:
                                sent = os.write(worker.stdin.fileno(), pending[:4096])
                                pending = pending[sent:]
                                if not pending:
                                    ready.unregister(worker.stdin)
                            else:
                                block = os.read(worker.stdout.fileno(), 8192)
                                if not block or len(result) + len(block) > MAX_FRAME:
                                    raise OSError("Invalid tool service response")
                                result.extend(block)
                event = json.loads(result)
            except (OSError, ValueError):
                self.close()
                raise OSError("Tool service interrupted") from None
            if event["type"] == "error":
                raise ValueError(event["payload"]["message"])
            return event

    def request(self, name, arguments=None):
        return self._exchange({"name": name, "arguments": {} if arguments is None else arguments})

    def decide(self, request_id, approved):
        return self._exchange({"request_id": request_id, "approved": approved})

    def close(self):
        with self._lifecycle:
            self._closed = True
            p, self._process = self._process, None
        if p is not None:
            try:
                p.terminate()
                try:
                    p.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    p.kill()
                    p.wait()
            finally:
                p.stdin.close()
                p.stdout.close()
