"""Exercise the independent gateway and a real bounded, offline rootless Podman container."""
import os
from pathlib import Path
import shutil
import textwrap

import pytest

from services.tool_gateway.client import GatewayClient


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("ANGELA_HOME", str(tmp_path))
    g = GatewayClient()
    yield g
    g.close()


def test_gateway_isolated_worker_reads_only_granted_file(client, tmp_path, monkeypatch):
    monkeypatch.setenv("ANGELA_DESKTOP_TOKEN", "private-session-token")
    workspace = tmp_path / "tool_workspace"
    workspace.mkdir(mode=0o700)
    (workspace / "notes.md").write_text("hello")
    payload = client.request("read_file", {"path": "notes.md"})["payload"]
    assert (payload["level"], payload["output"], payload["exit_code"]) == ("L0", "hello", 0)
    env = Path(f"/proc/{client._process.pid}/environ").read_bytes()
    assert b"ANGELA_DESKTOP_TOKEN" not in env and b"SSH_AUTH_SOCK" not in env


@pytest.mark.skipif(os.getenv("ANGELA_TEST_PODMAN") != "1", reason="Set ANGELA_TEST_PODMAN=1 for rootless Podman")
def test_real_unittest_inside_rootless_podman(client, tmp_path):
    assert shutil.which("podman")
    workspace = tmp_path / "tool_workspace"
    workspace.mkdir(mode=0o700)
    (workspace / "example.py").write_text("def add(a,b): return a+b")
    (workspace / "test_example.py").write_text(textwrap.dedent("""\
        import os
        from pathlib import Path
        import unittest
        from example import add

        class TestExample(unittest.TestCase):
            def test_workspace_and_limits(self):
                self.assertEqual(add(2, 3), 5)
                self.assertEqual(os.getuid(), 65534)
                self.assertEqual(os.getcwd(), "/work")
                self.assertEqual({p.name for p in Path("/sys/class/net").iterdir()}, {"lo"})
                # --network=none isolates networking, rather than banning the socket API.
                self.assertEqual(len(Path("/proc/net/route").read_text().splitlines()), 1)
                status = dict(line.split(":", 1) for line in Path("/proc/self/status").read_text().splitlines() if ":" in line)
                self.assertEqual(status["NoNewPrivs"].strip(), "1")
                self.assertEqual(int(status["CapEff"], 16), 0)
                self.assertEqual(status["Seccomp"].strip(), "2")
                self.assertFalse(Path("/usr/local/bin/codex-linux-sandbox").exists())
                self.assertFalse(Path("/home/liu").exists())
                self.assertFalse(Path("/run/user/1000").exists())
                self.assertFalse(Path("/work/hidden.txt").exists())
                for key in ["SSH_AUTH_SOCK", "WAYLAND_DISPLAY", "DISPLAY", "OPENAI_API_KEY", "ANGELA_DESKTOP_TOKEN"]:
                    self.assertNotIn(key, os.environ)
                self.assertEqual(Path("/sys/fs/cgroup/pids.max").read_text().strip(), "32")
                self.assertEqual(Path("/sys/fs/cgroup/memory.max").read_text().strip(), str(128*1024*1024))
                quota, period = map(int, Path("/sys/fs/cgroup/cpu.max").read_text().split())
                self.assertEqual(quota, period)
        """))
    (workspace / "hidden.txt").write_text("private")
    p = client.request("run_tests", {"path": "test_example.py", "files": ["example.py"]})["payload"]
    assert (p["status"], p["exit_code"]) == ("ok", 0), p
    assert "test_workspace_and_limits" in p["output"]
    assert not (workspace / "__pycache__").exists()
    (workspace / "test_fail.py").write_text(
        "import unittest\nclass TestFailure(unittest.TestCase):\n def test_fail(self): self.fail('intentional')")
    p = client.request("run_tests", {"path": "test_fail.py"})["payload"]
    assert (p["status"], p["exit_code"]) == ("error", 1), p
    assert "intentional" in p["output"]
