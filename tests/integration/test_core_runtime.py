"""Launch the real service in a separate application home and exercise local-only operations."""
import asyncio
import os
from pathlib import Path
import platform
import sys

from websockets.asyncio.client import connect

from services.core.event_bus import decode_message, encode_message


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
            peer = await connect(f"ws://127.0.0.1:{port}/", proxy=None)

            async def send(kind, **payload):
                await peer.send(encode_message({"type": kind, "payload": payload}))

            async def receive(kind):
                event = decode_message(await asyncio.wait_for(peer.recv(), timeout=15))
                assert event["type"] == kind, event
                return event["payload"]

            try:
                await send("session.hello", token="test-token")
                await receive("session.ready")
                assert not (tmp_path / "data/desktop").exists()
                await send("chat.send", text="/identity")
                assert (await receive("avatar.state"))["state"] == "thinking"
                assert (await receive("avatar.action"))["action"] == "think"
                assert (await receive("avatar.emotion"))["emotion"] == "neutral"
                assert (await receive("avatar.state"))["state"] == "speaking"
                assert (await receive("avatar.action"))["action"] == "speak"
                await receive("speech.start")
                replies = []
                while True:
                    event = decode_message(await asyncio.wait_for(peer.recv(), timeout=5))
                    if event["type"] == "speech.end":
                        break
                    assert event["type"] == "chat.reply", event
                    replies.append(event["payload"]["text"])
                assert (await receive("avatar.state"))["state"] == "idle"
                assert (await receive("avatar.action"))["action"] == "idle"
                text = "\n".join(replies)
                assert "平台：desktop" in text and "ID：local" in text
                await send("tool.request", name="system_name")
                assert (await receive("tool.request"))["name"] == "system_name"
                info = await receive("tool.result")
                assert info["level"] == "L0" and info["exit_code"] == 0
                assert info["output"].strip() == platform.system()
                await send("tool.request", name="write_file", arguments={"path": "note.txt", "content": "hello"})
                assert (await receive("tool.request"))["name"] == "write_file"
                preview = await receive("tool.approval_requested")
                assert preview["level"] == "L2" and "hello" in preview["argv"]
                assert not (tmp_path / "tool_workspace/note.txt").exists()
                await send("tool.approval", request_id=preview["request_id"], approved=True)
                assert (await receive("avatar.state"))["state"] == "working"
                assert (await receive("avatar.action"))["action"] == "work"
                assert (await receive("avatar.state"))["state"] == "idle"
                assert (await receive("avatar.action"))["action"] == "idle"
                result = await receive("tool.result")
                assert result["status"] == "ok" and result["exit_code"] == 0
                assert (tmp_path / "tool_workspace/note.txt").read_text() == "hello"
                await send("tool.request", name="sudo")
                await receive("tool.request")
                assert (await receive("tool.result"))["level"] == "L3"
            finally:
                await peer.close()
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
