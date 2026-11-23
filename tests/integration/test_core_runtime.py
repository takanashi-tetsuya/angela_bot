"""Launch the real service in a separate application home and exercise local-only operations."""
import asyncio
import os
from pathlib import Path
import platform
import sys

from services.core.event_bus import decode_event, encode_event


def test_real_runtime_identity_and_approved_command_in_isolated_home(tmp_path):
    root = Path(__file__).resolve().parents[2]
    profile = (root / "services/core/chatbot/config/openai_tiered.toml").read_text()
    # This command stays inside AdapterRuntime. Any accidental model request has no provider to reach.
    profile = profile.replace("https://api.openai.com/v1", "http://127.0.0.1:1/v1")
    profile = profile.replace("https://api.siliconflow.cn/v1", "http://127.0.0.1:1/v1")
    (tmp_path / "profile.toml").write_text(profile)
    environment = {
        "PATH": os.defpath, "ANGELA_HOME": str(tmp_path), "PYTHON_DOTENV_DISABLED": "1",
        "PYTHONDONTWRITEBYTECODE": "1", "ANGELA_DESKTOP_TOKEN": "test-token", "ANGELA_DESKTOP_PORT": "0",
        "MODEL_CONFIG_PATH": "profile.toml", "OPENAI_API_KEY": "test-key", "SILICONFLOW_API_KEY": "test-key",
        "AEVNEMA_SOCIAL_REASONING": "false", "SENNMEM_MEMORY_MODE": "baseline",
    }

    async def exercise():
        child = await asyncio.create_subprocess_exec(
            sys.executable, "-m", "services.core.agent", cwd=root, env=environment,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        try:
            line = await asyncio.wait_for(child.stdout.readline(), timeout=10)
            assert line.startswith(b"Angela desktop service listening on 127.0.0.1:"), line
            port = int(line.rsplit(b":", 1)[-1])
            reader, writer = await asyncio.open_connection("127.0.0.1", port)

            async def send(kind, **payload):
                writer.write(encode_event({"type": kind, "payload": payload}))
                await writer.drain()

            async def receive(kind):
                event = decode_event(await asyncio.wait_for(reader.readline(), timeout=15))
                assert event["type"] == kind, event
                return event["payload"]

            try:
                await send("session.hello", token="test-token")
                await receive("session.ready")
                assert not (tmp_path / "data/desktop").exists()
                await send("chat.send", text="/identity")
                assert (await receive("avatar.state"))["expression"] == "thinking"
                assert (await receive("avatar.state"))["animation"] == "talk"
                replies = []
                while True:
                    event = decode_event(await asyncio.wait_for(reader.readline(), timeout=5))
                    if event["type"] == "avatar.state":
                        assert event["payload"]["expression"] == "neutral"
                        break
                    assert event["type"] == "chat.reply", event
                    replies.append(event["payload"]["text"])
                text = "\n".join(replies)
                assert "平台：desktop" in text and "ID：local" in text
                await send("tool.request", name="system_name")
                preview = await receive("tool.approval_requested")
                await send("tool.approval", request_id=preview["request_id"], approved=True)
                result = await receive("tool.result")
                assert result["status"] == "ok" and result["output"].strip() == platform.system()
            finally:
                writer.close()
                await writer.wait_closed()
        finally:
            if child.returncode is None:
                child.terminate()
            try:
                _, errors = await asyncio.wait_for(child.communicate(), timeout=10)
            except TimeoutError:
                child.kill()
                await child.wait()
                raise
            assert child.returncode == 0, errors.decode(errors="replace")

    asyncio.run(exercise())
    assert (tmp_path / "data/desktop/events.sqlite").is_file()
    assert (tmp_path / "data/desktop/delivery.sqlite").is_file()
    assert (tmp_path / "logs/tool_gateway.jsonl").is_file()
