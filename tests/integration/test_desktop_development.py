import asyncio
import json
from unittest.mock import AsyncMock

import pytest

from services.core.desktop_development import EngineFactory, plan_development


def test_fast_model_only_sees_the_explicit_request(monkeypatch):
    engine = AsyncMock()
    engine.generate_response.return_value = '{"name":"read_file","arguments":{"path":"notes.md"}}'
    def factory(name):
        assert name == "chat_fast"
        return engine
    monkeypatch.setattr(EngineFactory, "create", factory)
    assert asyncio.run(plan_development("/dev 讀取 notes.md")) == {"name": "read_file", "arguments": {"path": "notes.md"}}
    messages, = engine.generate_response.call_args.args
    assert [(m.role, m.content) for m in messages] == [("user", "讀取 notes.md")]
    assert "notes.md" not in engine.generate_response.call_args.kwargs["system_prompt"]


@pytest.mark.parametrize("request_text,reply", [
    ("讀取 notes.md", '{"name":"read_file","arguments":{"path":"other.md"}}'),
    ("讀取 /ungranted/notes.md", '{"name":"read_file","arguments":{"path":"notes.md"}}'),
    ("系統名稱", '{"name":"sudo","arguments":{}}'),
    ("讀取 notes.md", '[{"name":"read_file","arguments":{"path":"notes.md"}}]'),
    ("UTC 時間", '{"name":"utc_time","arguments":{},"approved":true}'),
    ("UTC 時間", '{"name":"utc_time","name":"system_name","arguments":{}}'),
    ("UTC 時間", '{"name":"utc_time","arguments":null}'),
    ("UTC 時間", '{"name":"utc_time","arguments":{"argv":["date"]}}'),
    ("複合需求", '{"name":"unsupported","arguments":{}}'),
    ("下載 Python unittest 文件", '{"name":"fetch_url","arguments":{"resource":"external"}}'),
])
def test_bad_or_unbound_model_proposal_is_rejected(request_text, reply, monkeypatch):
    engine = AsyncMock()
    engine.generate_response.return_value = reply
    monkeypatch.setattr(EngineFactory, "create", lambda _: engine)
    with pytest.raises(ValueError):
        asyncio.run(plan_development(request_text))


def test_mock_returns_typed_proposals_without_touching_files():
    assert asyncio.run(plan_development("執行測試 test_math.py", mock=True)) == {
        "name": "run_tests", "arguments": {"path": "test_math.py"}}
    assert asyncio.run(plan_development("/dev 寫入 notes.md Hello", mock=True)) == {
        "name": "write_file", "arguments": {"path": "notes.md", "content": "Hello"}}
    with pytest.raises(ValueError):
        asyncio.run(plan_development("讀取 ../other.md", mock=True))
    with pytest.raises(ValueError):
        asyncio.run(plan_development("", mock=True))


PYTHON_PAGE = "https://docs.python.org/3/library/unittest.html"
GODOT_PAGE = "https://docs.godotengine.org/en/stable/classes/class_skeleton3d.html"


@pytest.mark.parametrize("verb,url", [
    ("讀取", GODOT_PAGE),
    ("fetch", PYTHON_PAGE),
    ("下載", "https://docs.python.org:443/ja/3/library/pathlib.html"),
    ("read", "https://docs.godotengine.org/zh_TW/stable/"),
])
def test_documentation_request_preserves_exact_destination(verb, url, monkeypatch):
    proposal = {"name": "fetch_url", "arguments": {"url": url}}
    engine = AsyncMock()
    engine.generate_response.return_value = json.dumps(proposal)
    monkeypatch.setattr(EngineFactory, "create", lambda _: engine)
    assert asyncio.run(plan_development(f"/dev {verb} {url}", mock=True)) == proposal
    assert asyncio.run(plan_development(f"/dev {verb} 「{url}」。")) == proposal


@pytest.mark.parametrize("request_text,arguments", [
    ("下載 Python unittest 文件", {"url": PYTHON_PAGE}),
    (f"下載 {PYTHON_PAGE}", {"url": GODOT_PAGE}),
    (f"比較 {PYTHON_PAGE} 和 {GODOT_PAGE}", {"url": GODOT_PAGE}),
    (f"下載 {PYTHON_PAGE}?lang=en", {"url": PYTHON_PAGE}),
    (f"下載 {PYTHON_PAGE}(other)", {"url": PYTHON_PAGE}),
    (f"下載 https://example.org/?redirect={PYTHON_PAGE}", {"url": PYTHON_PAGE}),
    (f"下載 {PYTHON_PAGE} Python unittest", {"resource": "python_docs"}),
    ("下載 Godot 文件", {"resource": "python_docs"}),
    ("下載 https://example.org/", {"url": "https://example.org/"}),
    ("下載 http://docs.python.org/3/", {"url": "http://docs.python.org/3/"}),
    ("下載 https://docs.godotengine.org/en/latest/", {"url": "https://docs.godotengine.org/en/latest/"}),
])
def test_fetch_rejects_unbound_ambiguous_or_unauthorized_destinations(request_text, arguments, monkeypatch):
    engine = AsyncMock()
    engine.generate_response.return_value = json.dumps({"name": "fetch_url", "arguments": arguments})
    monkeypatch.setattr(EngineFactory, "create", lambda _: engine)
    with pytest.raises(ValueError):
        asyncio.run(plan_development(request_text))


def test_named_documentation_shortcut_works_without_a_url(monkeypatch):
    proposal = {"name": "fetch_url", "arguments": {"resource": "python_docs"}}
    engine = AsyncMock()
    engine.generate_response.return_value = json.dumps(proposal)
    monkeypatch.setattr(EngineFactory, "create", lambda _: engine)
    assert asyncio.run(plan_development("/dev 下載 Python unittest 文件", mock=True)) == proposal
    assert asyncio.run(plan_development("/dev 下載 Python unittest 文件")) == proposal


def test_desktop_dev_write_requires_separate_human_decision(tmp_path):
    from services.core.agent import DesktopSession
    from services.core.event_bus import EventBus
    from services.tool_gateway.server import GatewaySession

    async def exercise():
        workspace = tmp_path / "workspace"
        workspace.mkdir(mode=0o700)
        # Permit the independent automated check to reach the user's approval dialog.
        gateway = GatewaySession(workspace=workspace, audit_path=tmp_path / "audit.jsonl", reviewer=lambda _: True)
        bus, pending = EventBus(), asyncio.Queue()
        bus.subscribe(pending.put)
        session = DesktopSession(None, gateway, bus, mock=True)
        async def receive(kind):
            async with asyncio.timeout(5):
                while True:
                    event = await pending.get()
                    if event["type"] == kind:
                        return event["payload"]
        try:
            await session.handle({"type": "chat.send", "payload": {"text": "/dev 寫入 notes.md Hello"}})
            preview = await receive("tool.approval_requested")
            assert preview["name"] == "write_file" and preview["level"] == "L2"
            assert "Hello" in preview["argv"] and not (workspace / "notes.md").exists()
            await session.handle({"type": "tool.approval", "payload": {
                "request_id": preview["request_id"], "approved": False}})
            assert (await receive("tool.result"))["status"] == "denied"
            assert not (workspace / "notes.md").exists()
        finally:
            await session.close()
    asyncio.run(exercise())
