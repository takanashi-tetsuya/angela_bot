"""Process-level ownership of automatic BGE inference and explicit CLI daemons."""
import json
import os
from pathlib import Path
import select
import signal
import socket
import subprocess
import sys

import pytest


@pytest.fixture
def fake_server(tmp_path):
    executable = tmp_path / "llama-server"
    executable.write_text(f"#!{sys.executable}\n" + """
import json, sys
from http.server import BaseHTTPRequestHandler, HTTPServer

def option(name):
    return sys.argv[sys.argv.index(name) + 1]

class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        body = json.dumps({"model_path": option("-m")}).encode()
        self.send_response(200)
        self.end_headers()
        self.wfile.write(body)

HTTPServer((option("--host"), int(option("--port"))), Handler).serve_forever()
""")
    executable.chmod(0o755)
    model = tmp_path / "test.gguf"
    model.write_bytes(b"fake weights")
    return executable, model


OWNER = """
from concurrent.futures import ThreadPoolExecutor
import sys
from packages.plugins.memory.src.sennmem import pq16_encoder
from packages.plugins.memory.src.sennmem.embedding import file_sha256

executable, model = sys.argv[1:]
pq16_encoder.MODEL_SHA256 = file_sha256(model)
with ThreadPoolExecutor(max_workers=1) as pool:
    encoder = pool.submit(pq16_encoder.LocalEncoder, executable, model).result()
assert encoder.server.client.healthy()
print(encoder.server.status()["pid"], flush=True)
sys.stdin.readline()
"""


@pytest.mark.parametrize("owner_signal", [None, signal.SIGTERM, signal.SIGKILL])
def test_encoder_dies_with_its_process_after_starting_worker_exits(tmp_path, fake_server, owner_signal):
    owner = subprocess.Popen(
        [sys.executable, "-c", OWNER, *fake_server],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
        env={**os.environ, "TMPDIR": str(tmp_path)},
    )
    server_fd = None
    try:
        assert select.select([owner.stdout], [], [], 15)[0], "Encoder startup timed out"
        server_fd = os.pidfd_open(int(owner.stdout.readline()))
        assert not select.select([server_fd], [], [], 0)[0]
        if owner_signal:
            owner.send_signal(owner_signal)
        else:
            owner.stdin.close()
        assert owner.wait(timeout=10) == (-owner_signal if owner_signal else 0)
        assert select.select([server_fd], [], [], 5)[0], "Inference server outlived its owner"
    finally:
        owner.kill()
        owner.wait()
        if server_fd is not None:
            if not select.select([server_fd], [], [], 0)[0]:
                signal.pidfd_send_signal(server_fd, signal.SIGKILL)
            os.close(server_fd)


def test_explicit_cli_server_survives_start_command_until_stop(tmp_path, fake_server):
    executable, model = fake_server
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    config = tmp_path / "model.toml"
    template = Path(__file__).resolve().parents[2] / "packages/plugins/memory/config/model_config.example.toml"
    config.write_text(template.read_text() + f"""
[embedding]
enabled = true
type = "llama_cpp_server"
name = "bge-m3"
server = {json.dumps(str(executable))}
model_path = {json.dumps(str(model))}
base_url = "http://127.0.0.1:{port}"
pooling = "cls"
context_tokens = 128
gpu_layers = 0
timeout = 5
""")

    def cli(action):
        result = subprocess.run(
            [sys.executable, "-m", "packages.plugins.memory", "embedding-server", action,
             "--model-config", str(config), "--state-dir", str(tmp_path / "state")],
            capture_output=True, text=True, timeout=15, check=True,
        )
        return json.loads(result.stdout)

    record = cli("start")
    try:
        assert cli("status")["healthy"]
    finally:
        assert cli("stop") == {"stopped": True, "reason": "terminated", "pid": record["pid"]}
    assert not cli("status")["running"]
