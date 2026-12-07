"""Exercise desktop platform launch policy and a real, harmless local child process."""
import asyncio
from contextlib import redirect_stderr
import io
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from apps.desktop.platform_session import configured_bot_session
from scripts import bootstrap_desktop


class PlatformSessionTests(unittest.TestCase):
    def test_default_requests_platforms_but_previews_and_setup_do_not(self):
        for args in ([], ["--real"], ["--no-models", "--real"], ["--experimental-microphone"]):
            with self.subTest(args=args):
                self.assertTrue(bootstrap_desktop.desktop_platforms_requested(args))
        for flag in ("--no-bot", "--mock", "--standalone", "--playground", "--headless",
                     "--setup-only", "--vision-only"):
            with self.subTest(flag=flag):
                self.assertFalse(bootstrap_desktop.desktop_platforms_requested([flag]))

    def test_probe_obeys_configured_enabled_platforms_and_does_not_return_secrets(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "config.toml").write_text("""
schema_version = 1
[models]
mode = "configured"
[platforms.telegram]
enabled = true
bot_token_env = "TELEGRAM_BOT_TOKEN"
[platforms.discord]
enabled = true
bot_token_env = "DISCORD_BOT_TOKEN"
[platforms.qq]
enabled = false
""")
            (root / ".env").write_text("TELEGRAM_BOT_TOKEN=synthetic-token\nDISCORD_BOT_TOKEN=synthetic-token\n")
            with patch.dict(os.environ, {"ANGELA_HOME": folder}):
                result = bootstrap_desktop.configured_adapters(sys.executable)
            self.assertEqual(result, {"enabled": ["telegram", "discord"], "extras": ["discord"]})

    def test_default_bootstrap_passes_autostart_only_when_enabled(self):
        for args, platforms, expected in (
            ([], {"enabled": ["telegram"], "extras": []}, True),
            (["--no-models"], {"enabled": [], "extras": []}, False),
            (["--no-bot"], {"enabled": ["telegram"], "extras": []}, False),
            (["--setup-only"], {"enabled": ["telegram"], "extras": []}, False),
        ):
            with self.subTest(args=args):
                with (patch.object(sys, "argv", ["./start", *args]),
                      patch.object(bootstrap_desktop, "bootstrap_godot", return_value="/fake/godot"),
                      patch.object(bootstrap_desktop, "godot_version", return_value=f"{bootstrap_desktop.GODOT_VERSION}.stable.fixture"),
                      patch.object(bootstrap_desktop, "bootstrap_uv", return_value="/fake/uv"),
                      patch.object(bootstrap_desktop, "configured_adapters", return_value=platforms),
                      patch.object(bootstrap_desktop.subprocess, "run"),
                      patch.object(bootstrap_desktop.os, "execv") as launch):
                    bootstrap_desktop.main()
                self.assertEqual("--start-configured-bot" in launch.call_args.args[1], expected)

    def test_managed_child_is_terminated_when_desktop_exits(self):
        async def run():
            async with configured_bot_session(dict(os.environ),
                    command=[sys.executable, "-c", "import time; time.sleep(60)"]) as child:
                self.assertIsNotNone(child)
                self.assertIsNone(child.returncode)
            self.assertIsNotNone(child.returncode)
        asyncio.run(run())

    def test_child_failure_is_observed_without_ending_desktop_session(self):
        async def run():
            async with configured_bot_session(dict(os.environ),
                    command=[sys.executable, "-c", "raise SystemExit(7)"]) as child:
                self.assertEqual(await child.wait(), 7)
                await asyncio.sleep(0)
        output = io.StringIO()
        with redirect_stderr(output):
            asyncio.run(run())
        self.assertIn("exit 7", output.getvalue())
        self.assertIn("desktop remains available", output.getvalue())


if __name__ == "__main__":
    unittest.main()
