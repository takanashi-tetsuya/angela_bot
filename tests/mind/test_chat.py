"""Real desktop writer, SENNMEM source lookup, two SQLite ledgers and retry/forget boundaries."""
import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from packages.plugins.memory.dialog_backend import DialogBackend
from packages.protocol.contracts.delivery import exchange_turn_id
from packages.protocol.contracts.identity import PlatformIdentity
from services.core.adapters.desktop import DesktopChat
from services.core.chatbot.character_life import CharacterLife
from services.core.chatbot.chat_service import ConversationCoordinator
from services.core.chatbot.conversation import ConversationSessionBuffer
from services.core.chatbot.delivery import DeliveryLedger
from services.core.chatbot.llm.engine import GenerationText
from services.core.chatbot.runtime import AdapterRuntime
from services.core.chatbot.trace import live
from services.core.chatbot.web_answer import WebEvidence
from services.core.chatbot.web_search import SearchResult
from services.core.chatbot.web_terms import TurnNeeds
from services.core.event_bus import EventBus
from services.core.state_manager import StateManager
from services.mind.model import NoteDraft, ThoughtDraft
from services.mind.store import MindStore


OWNER = PlatformIdentity("desktop", "local")
SESSION = OWNER.key + ":session:default"
SHARED = "色の近いカードを並べてみたい。"
PRIVATE = "さっき二人だけで話した静かな海のことを考えていた。"


def mind_at(path, mode="active"):
    store = MindStore(path / "mind.sqlite")
    runtime = SimpleNamespace(mode=mode, owner=OWNER.key, store=store, wake=Mock(),
                              revoke_dialogue=lambda source: store.revoke("desktop.dialogue", source))
    return runtime, CharacterLife(runtime)


def note(store, text, audience="local"):
    snap = store.snapshot()
    # Only the public artwork was selected as input to this proposal.
    snap = snap.model_copy(update={"events": [e for e in snap.events if e.id == snap.board.event_id], "notes": []})
    assert store.commit(snap, ThoughtDraft(note=NoteDraft(text=text, links=[snap.board.event_id],
                                                          audience=audience)))


def test_writer_uses_only_shareable_notes_on_private_desktop_and_protects_traces(tmp_path, monkeypatch):
    async def run():
        mind, life = mind_at(tmp_path)
        note(mind.store, SHARED, "shareable")
        note(mind.store, PRIVATE)
        memory = Mock()
        writer_calls = []
        def respond(**kwargs):
            rows = [m.content for m in kwargs["messages"]]
            writer_calls.append((rows, kwargs["system_prompt"]))
            live.emit("model_request", "test wire", data={"wire": rows})
            return GenerationText("一緒に試してみよう。" if any(SHARED in row for row in rows) else "こんにちは。",
                                  finish_reason="stop")
        engine = SimpleNamespace(generate_response=AsyncMock(side_effect=respond))
        host = ConversationCoordinator(chat_engine=engine, memory_system=memory,
                                      system_prompt_factory=lambda _: "system",
                                      sessions=ConversationSessionBuffer())
        memory.recorded_at.return_value = None
        light = TurnNeeds(terms=(), memory_scope="none", social_plan=False)
        common = dict(identity=OWNER, conversation_key=SESSION, turn_needs=light, defer_commit=True,
                      text="今日どうしようか？", character_life=life)
        monkeypatch.setattr(live, "_recorder", None)
        recorder = live.configure(tmp_path / "trace" / "rows.jsonl")
        try:
            once = await host.handle(**common)
            assert once.text == "一緒に試してみよう。"
            attempts = json.dumps(once.generation_metadata, ensure_ascii=False)
            assert SHARED not in attempts and PRIVATE not in attempts
            assert "request" not in once.generation_metadata["attempts"][0]
            messages, prompt = writer_calls[-1]
            assert len(messages) == 3 and json.loads(messages[-3])["notes"] == [SHARED]
            assert messages[-2].startswith("TURN CONTEXT")
            assert SHARED not in prompt and PRIVATE not in str(writer_calls)
            assert not host.sessions.get(SESSION)
            note(mind.store, "新しい色で試してみよう。", "shareable")
            await host.handle(**common)
            assert "新しい色で試してみよう。" in str(writer_calls[-1][0])
            for changes in ({"identity": PlatformIdentity("telegram", "local")},
                            {"conversation_key": "desktop:local:group"},
                            {"public_group_context": "public"}):
                await host.handle(**{**common, **changes})
                assert SHARED not in str(writer_calls[-1])
            evidence = WebEvidence(query="colors", results=(SearchResult(title="colors", excerpt="test",
                                                                          url="https://test.invalid/"),))
            query = {**common, "web_evidence": evidence}
            await host.handle(**query)
            assert SHARED not in str(writer_calls[-1])
            assert SHARED not in recorder.path.read_text() and PRIVATE not in recorder.path.read_text()
        finally:
            recorder.close()
    asyncio.run(run())


def test_explicit_private_reflection_stays_on_device_and_screen_reply_takes_precedence(tmp_path):
    async def run():
        mind, life = mind_at(tmp_path)
        note(mind.store, PRIVATE)
        factory = AsyncMock(side_effect=AssertionError("private thought reached chat writer"))
        desktop = DesktopChat(factory)
        desktop.bind_mind(mind)
        bus = EventBus()
        sent = []
        async def collect(event):
            if event["type"] == "chat.reply":
                sent.append(event["payload"]["text"])
        bus.subscribe(collect)
        await desktop.handle("你現在在想什麼？", bus, StateManager(bus))
        assert PRIVATE in sent[-1]
        await desktop.handle("你現在在想什麼？", bus, StateManager(bus),
                             local_reply=AsyncMock(return_value="グラフが見えるわ。"))
        assert sent[-1] == "グラフが見えるわ。"
        assert life.local_focus_reply("/search 你現在在想什麼？") is None
        factory.assert_not_called()
        assert mind.store.snapshot().focus
    asyncio.run(run())


def test_delivered_handoff_recovers_without_resend_and_forgetting_removes_derivatives(tmp_path, monkeypatch):
    async def run():
        mind, life = mind_at(tmp_path)
        memory = DialogBackend(tmp_path / "dialog")
        await memory.initialize()
        actual = life.project
        def make_runtime(life):
            model = SimpleNamespace(generate_response=AsyncMock(return_value=GenerationText(
                "覚えておくわ。", finish_reason="stop")))
            return AdapterRuntime(memory=memory, journal=None, model_settings_store=None, vision_engine=None, event_deduplicator=None,
                                  semaphore=asyncio.Semaphore(1),
                                  coordinator=ConversationCoordinator(sessions=ConversationSessionBuffer(),
                                      chat_engine=model, memory_system=memory, system_prompt_factory=lambda _: ""),
                                  delivery_ledger=DeliveryLedger(tmp_path / "delivery.sqlite"), character_life=life)
        rt = make_runtime(life)
        sink = AsyncMock()
        source = "この作品には静かな海の色が似合うと思う。"
        monkeypatch.setattr(life, "project", Mock(side_effect=OSError("temporarily unavailable")))
        try:
            assert await asyncio.wait_for(rt.process_message(identity=OWNER, text=source, conversation_key=SESSION, send_text=sink), 5)
            events, active = rt.session_state.snapshot()
            assert active == 0
            assert [e.phase for e in events] == [
                "admitted", "recalled", "prepared", "generated", "reviewed", "reply_ready",
                "transport_ack", "handled",
            ]
            assert len({e.turn_id for e in events}) == 1
            rows = rt.delivery_ledger.pending_mind("active")
            assert len(rows) == 1
            delivery_id = rows[0]["id"]
            assert rt.delivery_ledger.get(delivery_id)["state"] == "committed"
            sid = exchange_turn_id(delivery_id, "user")
            assert memory.delivered_source_text(OWNER, SESSION, sid) == source
        finally:
            rt.delivery_ledger.close()
        rt = make_runtime(life)
        try:
            monkeypatch.setattr(life, "project", actual)
            # Simulate crash after mind's commit, before acknowledging the handoff.
            real_ack = rt.delivery_ledger.finish_handoff
            monkeypatch.setattr(rt.delivery_ledger, "finish_handoff", Mock(side_effect=OSError("disk")))
            await rt.retry_delivery_commits()
            monkeypatch.setattr(rt.delivery_ledger, "finish_handoff", real_ack)
            await rt.retry_delivery_commits()
            await rt.retry_delivery_commits()
            sink.assert_awaited_once()
            assert not rt.delivery_ledger.pending_mind("active")
            observed = [row for row in mind.store.snapshot().events if row.producer == "desktop.dialogue"]
            assert [(row.text, row.source_id, row.audience) for row in observed] == [(source, sid, "local")]
            snap = mind.store.snapshot()
            assert mind.store.commit(snap, ThoughtDraft(note=NoteDraft(text=PRIVATE, links=[observed[0].id])))
            assert PRIVATE in life.local_focus_reply("你在想什麼？")
            await rt.command_reply(OWNER, "/forget_episode " + sid, conversation_key=SESSION)
            actual(memory, OWNER, SESSION, delivery_id, memory.storage_identity)
            assert memory.delivered_source_text(OWNER, SESSION, sid) is None
            assert not any(row.source_id == sid for row in mind.store.snapshot().events)
            assert PRIVATE not in life.local_focus_reply("你在想什麼？")
        finally:
            rt.delivery_ledger.close()
            await memory.close()
    asyncio.run(run())


def test_board_reason_is_bound_to_edit_receipt_and_current_author(tmp_path):
    from services.mind.model import ActionIntent

    mind, life = mind_at(tmp_path)
    store = mind.store
    question = "你為什麼這樣排？"
    assert "まだ私が" in life.local_focus_reply(question)
    source = store.append_event("desktop.dialogue", "my-story", "dialogue.delivered", "記憶の話")
    snap = store.snapshot()
    order = [card.id for card in reversed(snap.board.cards)]
    assert store.commit(snap, ThoughtDraft(
        note=NoteDraft(text=PRIVATE, links=[source, snap.board.event_id]),
        intent=ActionIntent(version=snap.board.version, order=order),
    ))
    assert "まだ私が" in life.local_focus_reply(question)
    store.apply_board_effects()
    note(store, SHARED)
    assert SHARED in life.local_focus_reply("你剛剛想到什麼？")
    answer = life.local_focus_reply("どうしてこの順番に並べたの？")
    assert PRIVATE in answer and SHARED not in answer and "第2版" in answer
    store.edit_board(2, list(reversed(order)), "manual")
    assert "あなたが変えた" in life.local_focus_reply(question)
    life.forget(OWNER, SESSION, "my-story")
    answer = life.local_focus_reply(question)
    assert "第2版" in answer and "理由までは" in answer and PRIVATE not in answer
    assert life.local_focus_reply("例えば『你在想什麼』は日本語でどう言う？") is None


def test_startup_recovers_committed_handoff_before_any_new_chat(tmp_path, monkeypatch):
    import os
    from unittest.mock import patch
    from services.core.adapters.desktop import create_desktop_runtime
    from services.core.chatbot import settings, startup

    async def run():
        mind, life = mind_at(tmp_path)
        monkeypatch.setattr(settings, "PROJECT_ROOT", tmp_path)
        monkeypatch.setattr(startup, "PROJECT_ROOT", tmp_path)
        engine = SimpleNamespace(generate_response=AsyncMock(side_effect=AssertionError("unexpected LLM call")))
        monkeypatch.setattr(startup.EngineFactory, "create", lambda _: engine)
        source = "昨日の映画を覚えておきたい。"
        with patch.dict(os.environ, {"ANGELA_HOME": str(tmp_path),
                                     "AEVNEMA_DIALOG_DIR": str(tmp_path / "dialog"),
                                     "AEVNEMA_SOCIAL_REASONING": "false"}):
            runtime = await create_desktop_runtime(character_life=life)
            memory = runtime.memory
            ledger = runtime.delivery_ledger
            try:
                payload = ledger.payload(OWNER, SESSION, source, "そうね。", commit=True)
                payload.update(memory_user_text=source, memory_store_identity=memory.storage_identity,
                               memory_backend="sennmem-dialog", mind_handoff_mode="active")
                row = ledger.prepare(payload, [])
                await memory.commit_delivered_exchange(OWNER, source, "そうね。", delivery_id=row["id"],
                                                       session_id=SESSION, recorded_at=memory.recorded_at())
                for old, new in (("prepared", "sending"), ("sending", "delivered")):
                    ledger.transition(row["id"], old, new)
                ledger.commit_with_handoff(row["id"], "active")
                assert DeliveryLedger.needs_character_recovery(ledger.path, "active")
            finally:
                await runtime.close()
            desktop = DesktopChat()
            try:
                desktop.bind_mind(mind)
                await desktop.recover_character_handoffs()
                assert not DeliveryLedger.needs_character_recovery(ledger.path, "active")
                assert any(row.text == source for row in mind.store.snapshot().events)
                engine.generate_response.assert_not_awaited()
            finally:
                await desktop.close()
    asyncio.run(run())


def test_legacy_forget_scrubs_active_and_shadow_without_new_events(tmp_path):
    from services.mind.runtime import MindRuntime

    async def run():
        active = MindStore(tmp_path / "mind.sqlite")
        shadow = MindStore(tmp_path / "mind-shadow.sqlite")
        for store in (active, shadow):
            ref = store.append_event("desktop.dialogue", "source42", "dialogue.delivered", "今の私の話。")
            assert store.commit(store.snapshot(), ThoughtDraft(note=NoteDraft(text=PRIVATE, links=[ref])))
        mind = MindRuntime(tmp_path, mode="legacy")
        await mind.start(background=False)
        try:
            life = CharacterLife(mind)
            assert not life.writer_notes(OWNER, SESSION)
            assert life.local_focus_reply("你在想什麼？") is None
            life.forget(OWNER, SESSION, "source42")
            for store in (active, shadow):
                snap = store.snapshot()
                assert not any(row.source_id == "source42" for row in snap.events)
                assert not snap.notes
        finally:
            await mind.close()
    asyncio.run(run())


def test_chat_recovery_failure_leaves_character_available(tmp_path, monkeypatch):
    from services.core.adapters import desktop as adapter
    from services.core.chatbot import settings

    async def run():
        mind, life = mind_at(tmp_path)
        note(mind.store, PRIVATE)
        monkeypatch.setattr(settings, "PROJECT_ROOT", tmp_path)
        path = tmp_path / "data/desktop/delivery.sqlite"
        ledger = DeliveryLedger(path)
        try:
            row = ledger.prepare(ledger.payload(OWNER, SESSION, "a", "b", commit=True), [])
            ledger.transition(row["id"], "prepared", "sending")
            ledger.transition(row["id"], "sending", "delivered")
            ledger.commit_with_handoff(row["id"], "active")
        finally:
            ledger.close()
        factory = AsyncMock(side_effect=OSError("source unavailable"))
        monkeypatch.setattr(adapter, "create_desktop_runtime", factory)
        desktop = DesktopChat(factory)
        desktop.bind_mind(mind)
        await desktop.recover_character_handoffs()
        factory.assert_awaited_once()
        assert DeliveryLedger.needs_character_recovery(path, "active")
        assert PRIVATE in life.local_focus_reply("你在想什麼？")
    asyncio.run(run())


def test_pending_delivered_exchange_forgotten_in_legacy_cannot_restore_session_or_active_mind(tmp_path):
    from uuid import uuid4
    from services.mind.runtime import MindRuntime

    async def run():
        active_home = tmp_path / "character"
        memory = DialogBackend(tmp_path / "dialog")
        await memory.initialize()
        ledger = DeliveryLedger(tmp_path / "delivery.sqlite")
        sessions = ConversationSessionBuffer(max_messages=2)
        delivery_id = uuid4().hex
        source = exchange_turn_id(delivery_id, "user")
        text = "忘れてほしい日記の一節。"
        payload = ledger.payload(OWNER, SESSION, text, "その話、覚えているわ。", commit=True)
        payload.update(memory_user_text=text, memory_store_identity=memory.storage_identity,
                       memory_backend="sennmem-dialog", memory_recorded_at=memory.recorded_at(),
                       mind_handoff_mode="active")
        ledger.prepare(payload, [], delivery_id=delivery_id)
        ledger.transition(delivery_id, "prepared", "sending")
        ledger.transition(delivery_id, "sending", "delivered")
        # An earlier foreground delivery can leave only its assistant turn in the bounded window.
        sessions.add(SESSION, "user", text, message_id=source)
        sessions.add(SESSION, "assistant", "その話、覚えているわ。", reply_to=source)
        sessions.add(SESSION, "user", "消してはいけない別の話。")
        legacy = MindRuntime(active_home, mode="legacy")
        await legacy.start(background=False)
        try:
            rt = AdapterRuntime(memory=memory, journal=None, model_settings_store=None, vision_engine=None, event_deduplicator=None,
                                coordinator=SimpleNamespace(sessions=sessions), semaphore=asyncio.Semaphore(1),
                                delivery_ledger=ledger, character_life=CharacterLife(legacy))
            await rt.command_reply(OWNER, "/forget_episode " + source, conversation_key=SESSION)
            await rt.retry_delivery_commits()
            assert ledger.get(delivery_id)["state"] == "committed" and ledger.pending_mind("active")
            assert [t.content for t in sessions.get(SESSION)] == ["消してはいけない別の話。"]
            assert memory.delivered_source_text(OWNER, SESSION, source) is None
        finally:
            await legacy.close()
        active = MindRuntime(active_home, mode="active")
        try:
            await active.start(background=False)
            rt.character_life = CharacterLife(active)
            rt._outbox = None
            await rt.retry_delivery_commits()
            assert not ledger.pending_mind("active")
            assert all(e.source_id != source for e in active.store.snapshot().events)
        finally:
            await active.close()
            ledger.close()
            await memory.close()
    asyncio.run(run())
