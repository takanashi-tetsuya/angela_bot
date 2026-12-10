import os
import secrets
import tempfile
import unittest
from pathlib import Path

from services.mind.daemon import endpoint_path, publish_endpoint, read_endpoint, unit


class CoreDaemonTests(unittest.TestCase):
    def test_private_endpoint_roundtrip_and_permission(self):
        with tempfile.TemporaryDirectory() as tmp:
            token = secrets.token_urlsafe(32)
            publish_endpoint(tmp, 41321, token)
            self.assertEqual(read_endpoint(tmp), {"port": 41321, "token": token})
            path = endpoint_path(tmp)
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            path.chmod(0o644)
            with self.assertRaises(PermissionError):
                read_endpoint(tmp)

    def test_endpoint_symlink_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = endpoint_path(tmp)
            path.parent.mkdir(parents=True)
            target = Path(tmp) / "secret"
            target.write_text("not an endpoint")
            path.symlink_to(target)
            with self.assertRaises(OSError):
                read_endpoint(tmp)

    def test_unit_no_secrets_or_shell(self):
        result = unit(Path("/home/user/a b"), Path("/home/user/.venv/bin/python"), messaging=False)
        self.assertIn('WorkingDirectory="/home/user/a b"', result)
        self.assertIn("-m services.mind.daemon serve --no-telegram", result)
        self.assertNotIn("TOKEN", result)
        self.assertIn("UMask=0077", result)


class CoreServiceLifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def test_core_publishes_endpoint_until_shutdown(self):
        import asyncio
        from unittest.mock import patch
        from services.mind.daemon import serve

        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            calls = []
            class FakeAgent:
                def __init__(self, token):
                    calls.append("created")
                    self.token = token
                async def start(self, port):
                    calls.append("started")
                    return 41321
                async def close(self):
                    calls.append("closed")
            with patch("services.mind.daemon.application_home", return_value=home), \
                    patch("services.core.chatbot.settings.load_environment"), \
                    patch("services.core.chatbot.settings.has_chat_configuration", return_value=True):
                task = asyncio.create_task(serve(messaging=False, agent_factory=FakeAgent))
                for _ in range(20):
                    await asyncio.sleep(0)
                    if endpoint_path(home).exists():
                        break
                self.assertEqual(read_endpoint(home)["port"], 41321)
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                self.assertFalse(endpoint_path(home).exists())
                self.assertEqual(calls, ["created", "started", "closed"])
