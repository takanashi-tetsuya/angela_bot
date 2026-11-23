"""The optional local model is configured by the operator and lives for one review."""
from pathlib import Path
import sys

import pytest

from services.tool_gateway import local_reviewer as local


@pytest.fixture
def private_home(tmp_path, monkeypatch):
    monkeypatch.setenv("ANGELA_HOME", str(tmp_path))
    monkeypatch.delenv("ANGELA_GUARDIAN_PORT", raising=False)
    return tmp_path


def configure(root):
    directory = root / "data/models/guardian"
    directory.mkdir(mode=0o700, parents=True)
    runner = root / "llama-server"
    runner.write_text(f"#!{sys.executable}\n" + '''
import http.server, sys
port = int(sys.argv[sys.argv.index("--port") + 1])
class Health(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
http.server.HTTPServer(("127.0.0.1", port), Health).serve_forever()
''')
    runner.chmod(0o700)
    model = root / "test.gguf"
    model.touch()
    path = directory / "local.toml"
    path.write_text(f'server = "{runner}"\nmodel = "{model}"\ngpu_layers = 0\n')
    path.chmod(0o600)
    return path


def test_unconfigured_optional_and_explicit_listener(private_home, monkeypatch):
    with local.review_endpoint() as port:
        assert port is None
    monkeypatch.setenv("ANGELA_GUARDIAN_PORT", "23456")
    with local.review_endpoint() as port:
        assert port == 23456
    monkeypatch.setenv("ANGELA_GUARDIAN_PORT", "0")
    with pytest.raises(ValueError):
        with local.review_endpoint():
            pass


def test_invalid_or_public_model_settings_refuse_to_run(private_home):
    path = configure(private_home)
    path.chmod(0o644)
    with pytest.raises(PermissionError):
        local._settings(path)
    path.chmod(0o600)
    path.write_text(path.read_text().replace("gpu_layers = 0", "gpu_layers = true"))
    with pytest.raises(ValueError):
        local._settings(path)


def test_ready_owned_model_and_lock_cleanup(private_home, monkeypatch):
    configure(private_home)
    monkeypatch.setenv("OPENAI_API_KEY", "test-only")
    real_spawn = local.subprocess.Popen
    children = []
    def observe(*args, **kwargs):
        children.append(real_spawn(*args, **kwargs))
        return children[-1]
    monkeypatch.setattr(local.subprocess, "Popen", observe)
    with pytest.raises(RuntimeError, match="simulated review error"):
        with local.review_endpoint() as port:
            child, = children
            assert local._owns_listener(child.pid, port)
            assert b"OPENAI_API_KEY" not in Path(f"/proc/{child.pid}/environ").read_bytes()
            with pytest.raises(BlockingIOError):
                with local.review_endpoint():
                    pass
            raise RuntimeError("simulated review error")
    assert not Path(f"/proc/{child.pid}").exists()
    with local.review_endpoint() as port:
        assert local._owns_listener(children[-1].pid, port)


def test_startup_failure_terminates_child(private_home, monkeypatch):
    configure(private_home)
    children = []
    def fail(proc, _port):
        children.append(proc)
        raise TimeoutError("simulated stalled model")
    monkeypatch.setattr(local, "_wait_ready", fail)
    with pytest.raises(TimeoutError):
        with local.review_endpoint():
            pass
    assert children[0].poll() is not None
