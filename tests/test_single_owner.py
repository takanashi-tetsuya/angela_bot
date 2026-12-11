import asyncio
import json
import sqlite3
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from angela.conversation import commands
from angela.domain import Identity, Inbound, Reply
from angela.infra import clock
from angela.migrate import migrate
from angela.surfaces.platforms import dingtalk, discord, slack, teams, xmpp
from angela.surfaces.platforms._support import AdapterRuntime, DebouncedDispatcher

from .conftest import FakeLLM, FakeMemory, RecordingChannel, call, make_config, respond
from .helpers import build_app
from .test_migrate import old_bot

OWNER = Identity("telegram", "42")


async def drain(dispatcher):
    await asyncio.gather(*list(dispatcher._tasks.values()))


async def test_same_owner_on_two_surfaces(tmp_path):
    llm = FakeLLM(respond("ok"), respond("ok"))
    app = build_app(make_config(tmp_path), llm)
    try:
        await app.assistant.handle(
            Inbound(Identity("desktop", "owner"), "sample_user_fact"), RecordingChannel("desktop")
        )
        await app.assistant.handle(Inbound(OWNER, "continue"), RecordingChannel())
        assert any("sample_user_fact" in str(m["content"]) for m in llm.requests[-1]["messages"])
    finally:
        await app.close()


async def test_one_reminder_after_lost_ack_and_redelivery(tmp_path):
    steps = [call("schedule_task", kind="reminder", text="test", when="+30"), respond("ok")]
    app = build_app(make_config(tmp_path), FakeLLM(*steps, *steps))
    d = DebouncedDispatcher(AdapterRuntime(app.assistant), wait_seconds=0)
    send = AsyncMock(side_effect=[ConnectionError("lost acknowledgement"), None])
    try:
        for _ in range(2):
            d.submit(
                conversation_key="42",
                identity=OWNER,
                text="Remind me in half an hour",
                send_text=send,
                event_id="77",
                event_scope="bot",
            )
            await drain(d)
        assert len(app.assistant.s.mind.active_tasks()) == 1
    finally:
        await d.close()
        await app.close()


async def test_stop_before_debounce_then_redelivery(tmp_path):
    config = make_config(tmp_path)
    sink = RecordingChannel()
    kwargs = dict(conversation_key="42", identity=OWNER, text="Hi", send_text=sink.send, event_id="101")
    app = build_app(config, FakeLLM(respond("ok")))
    d = DebouncedDispatcher(AdapterRuntime(app.assistant), wait_seconds=2)
    assert d.submit(**kwargs)
    await d.close()
    await app.close()
    app = build_app(config, FakeLLM(respond("ok")))
    d = DebouncedDispatcher(AdapterRuntime(app.assistant), wait_seconds=0)
    try:
        d.submit(**kwargs)
        await drain(d)
        for turn in app.assistant.resumable_turns(clock.utcnow()):
            app.assistant.s.notifier.observe(sink)
            await app.assistant.resume(turn)
        assert sink.sent == ["ok"]
    finally:
        await d.close()
        await app.close()


async def test_resumed_owner_turn_reaches_memory_once(tmp_path):
    mem = FakeMemory()
    app = build_app(make_config(tmp_path), FakeLLM(respond("ok")), mem)
    a = app.assistant
    try:
        turn = a.s.events.start("owner", "telegram", {"text": "sample"})
        a.s.history.append("user", "sample", "telegram", turn_id=turn.id)
        a.s.notifier.observe(RecordingChannel())
        assert await a.resume(turn)
    finally:
        await app.close()
    assert mem.ingested == [[{"role": "user", "content": "sample"}]]


async def test_no_false_confirmation_on_failed_delete(tmp_path):
    mem = FakeMemory()
    await mem.remember("sample")
    mem.forget = AsyncMock(return_value=False)
    app = build_app(make_config(tmp_path), FakeLLM(), mem)
    try:
        reply = await commands.run(app.assistant, "/forget " + mem.items[0].id, "telegram")
        mem.forget.assert_awaited_once()
        assert "忘れたよ" not in reply
    finally:
        await app.close()


async def test_explicit_no_recall_skips_notes_and_automatic_search(tmp_path):
    mem = FakeMemory()
    mem.search = AsyncMock(return_value=[])
    llm = FakeLLM(respond("ok"))
    app = build_app(make_config(tmp_path, memory={"plan_recall": True}), llm, mem)
    try:
        app.assistant.s.notes.add("sample_note", "owner", by="owner")
        await app.assistant.handle(Inbound(OWNER, "不要查記憶，直接回答這個問題"), RecordingChannel())
        assert "sample_note" not in str(llm.requests[-1]["messages"])
        mem.search.assert_not_awaited()
    finally:
        await app.close()


async def test_discord_guild_cannot_receive_private_data(tmp_path):
    cfg = make_config(tmp_path, owner={"ids": {"discord": ["42"]}})
    app = build_app(cfg, FakeLLM())
    app.assistant.s.notes.add("sample_private_note", "owner", by="owner")
    d = DebouncedDispatcher(AdapterRuntime(app.assistant), wait_seconds=0)

    class Client:
        user = SimpleNamespace(id=1)
        guild_mode = "mentions"
        allowed_users = allowed_channels = allowed_guilds = set()
        message_limit = 1900
        dispatcher = d

    room = SimpleNamespace(id=7, send=AsyncMock())
    msg = SimpleNamespace(
        author=SimpleNamespace(id=42),
        mentions=[Client.user],
        channel=room,
        guild=SimpleNamespace(id=8),
        content="<@1> /notes",
        id=123,
    )
    try:
        await discord.DiscordAdapter.on_message(Client(), msg)
        await drain(d)
        await app.assistant.deliver(Reply("sample_private_reminder"))
        texts = [c.args[0] for c in room.send.call_args_list]
        assert not any("sample_private_" in text for text in texts), texts
    finally:
        await d.close()
        await app.close()


@pytest.fixture
def imported(tmp_path):
    old = tmp_path / "old"
    now = clock.utcnow()
    old_bot(old, now=now)
    with sqlite3.connect(old / "data/recent_context.sqlite") as db:
        db.executemany(
            "INSERT INTO recent_exchange VALUES (?,?,?,?,?,?,?,?)",
            [
                (
                    "telegram:43:root:43",
                    "other",
                    "r5",
                    "other_account",
                    None,
                    "ok",
                    now.timestamp() - 80,
                    None,
                ),
                (
                    "telegram:42:root:42",
                    "picture",
                    "r6",
                    "machine_caption",
                    "",
                    "ok",
                    now.timestamp() - 60,
                    None,
                ),
            ],
        )
    with sqlite3.connect(old / "data/autonomy/scheduled-work.sqlite") as db:
        db.execute(
            "INSERT INTO work(id,goal,interval_seconds,next_at,status,kind,origin)"
            " VALUES ('repeat','daily',86400,?,'active','dialogue_reminder','self')",
            (now.timestamp() + 3600,),
        )
    cfg = make_config(tmp_path / "new")
    migrate(cfg, old)
    db = sqlite3.connect(cfg.data_dir / "angela.sqlite")
    try:
        yield db
    finally:
        db.close()


def test_keep_repeat_interval(imported):
    assert imported.execute("SELECT interval_seconds FROM tasks WHERE text='daily'").fetchone() == (86400,)


@pytest.mark.parametrize("excluded", ["other_account", "machine_caption"])
def test_only_owner_words_enter_memory(imported, excluded):
    words = [json.loads(r[0])["text"] for r in imported.execute("SELECT payload FROM memory_queue")]
    assert "妹はミオ" in words
    assert excluded not in words


@pytest.mark.parametrize("transport", ["dingtalk", "xmpp", "teams", "slack"])
async def test_adapter_identity_contract(transport):
    router = Mock()
    if transport == "dingtalk":
        message = SimpleNamespace(
            sender_id="1", conversation_id="chat", session_webhook="test", text=SimpleNamespace(content="hi")
        )
        assert dingtalk.parse_dingtalk_message(message).user_key == "1"
        return
    if transport == "xmpp":
        client = SimpleNamespace(
            boundjid=SimpleNamespace(bare="bot@example.org"), allowed_jids=set(), dispatcher=router
        )
        await xmpp.XMPPAdapter._on_message(
            client, {"type": "chat", "body": "hi", "from": "owner@example.org"}
        )
    if transport == "slack":
        client = SimpleNamespace(
            bot_user_id="0",
            allowed_users={"T:1"},
            allowed_channels=set(),
            allowed_teams=set(),
            dispatcher=router,
        )
        await slack.SlackAdapter.handle_event(
            client,
            event=dict(channel_type="im", user="1", channel="D", text="hi"),
            body={"team_id": "T"},
            client=Mock(),
            event_type="message",
        )
    if transport == "teams":
        client = SimpleNamespace(
            group_mode="direct",
            allowed_users={"1"},
            allowed_tenants=set(),
            allowed_conversations=set(),
            dispatcher=router,
        )
        ctx = SimpleNamespace(
            activity={
                "from": {"id": "1"},
                "recipient": {"id": "0"},
                "text": "hi",
                "conversation": {"id": "D", "conversationType": "personal"},
            }
        )
        await teams.TeamsAdapter._on_message(client, ctx)
    router.submit.assert_called_once()
    assert router.submit.call_args.kwargs["identity"].user_id


async def test_all_transports_route_only_the_owner(tmp_path):
    from importlib import import_module

    from angela.surfaces.platforms.registry import PLATFORMS, starter

    identities = {
        "telegram": (SimpleNamespace(first_name="Name", last_name="", id=42),),
        "qq": ("42", "c2c"),
        "discord": (SimpleNamespace(id=42),),
        "slack": ("workspace", "42"),
        "teams": ({"from": {"id": "42"}},),
        "lark": ("42",),
        "wecom": ("42",),
        "dingtalk": ("corp", "42", "sender"),
        "line": ("42",),
        "whatsapp": ("phone", "42"),
        "messenger": ("page", "42"),
        "google_chat": ("app", "tenant", "users/42"),
        "xmpp": ("owner@example.org/device",),
        "matrix": ("@owner:example.org",),
    }
    assert identities.keys() == PLATFORMS.keys()
    owners = []
    for name, args in identities.items():
        assert callable(starter(name))
        module = import_module(f"angela.surfaces.platforms.{name}")
        owner = getattr(module, f"{name}_identity")(*args)
        assert owner.platform == name and owner.user_id
        owners.append(owner)
    config = make_config(tmp_path, owner={"ids": {o.platform: o.user_id for o in owners}})
    app = build_app(config, FakeLLM())
    dispatcher = DebouncedDispatcher(AdapterRuntime(app.assistant), wait_seconds=0)
    try:
        for owner in owners:
            send = AsyncMock()
            opts = dict(conversation_key="dm", text="/help", send_text=send)
            assert not dispatcher.submit(identity=Identity(owner.platform, "other"), **opts)
            assert dispatcher.submit(identity=owner, **opts)
            await drain(dispatcher)
            send.assert_awaited_once()
    finally:
        await dispatcher.close()
        await app.close()


async def test_memory_sources_are_read_only_on_request(tmp_path):
    from angela.memory.service import _items

    memory = FakeMemory()
    memory.items = _items([{"id": "fact", "memory": "tea", "metadata": {"source_message_ids": "1,2"}}])
    llm = FakeLLM(respond("answer"))
    app = build_app(make_config(tmp_path), llm, memory)
    await app.assistant.handle(Inbound(OWNER, "tea time"), RecordingChannel())
    assert "source_message_ids" not in str(llm.requests)
    text = await commands.run(app.assistant, "/sources fact", "telegram")
    assert "tea time" in text and "answer" not in text and len(llm.requests) == 1
    await app.close()
