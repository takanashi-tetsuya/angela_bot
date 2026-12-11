"""Ordinary chat with supplemental web evidence; never connects to a platform."""
import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from services.core.chatbot import public_lookup
from services.core.chatbot.runtime import AdapterRuntime
from services.core.chatbot.chat_service import ConversationCoordinator
from services.core.chatbot.delivery import DeliveryLedger
from services.core.chatbot.event_dedup import EventClaim
from services.core.chatbot.sensitive_topic_filter import SENSITIVE_TOPIC_REPLY
from services.core.chatbot.web_search import SearchResult, WebSearchError
from services.core.chatbot.llm.engine import GenerationText
from packages.protocol.contracts.memory import RetrievedMemory
from services.core.chatbot.conversation import ConversationSessionBuffer
from packages.protocol.contracts.identity import PlatformIdentity


def make_runtime(draft, platform="telegram", ledger=None):
    memory = SimpleNamespace(backend_name="sennmem-dialog", storage_identity="offline",
                             recorded_at=lambda: "2026-11-22T15:00:00+09:00",
                             recall=AsyncMock(return_value=RetrievedMemory("private-recall", {})),
                             commit_delivered_exchange=AsyncMock())
    writer = SimpleNamespace(generate_response=AsyncMock(return_value=GenerationText(draft, finish_reason="stop")))
    social = SimpleNamespace(plan=AsyncMock(return_value=SimpleNamespace(
        metadata=lambda: {"status": "ready"}, prompt_addendum=lambda: "social-guidance")))
    sessions = ConversationSessionBuffer()
    sessions.add("room", "user", "private-history")
    coordinator = ConversationCoordinator(chat_engine=writer, memory_system=memory, sessions=sessions,
                                         system_prompt_factory=lambda ctx: "persona " + ctx, social_reasoner=social)
    rt = AdapterRuntime(memory=memory, journal=None, model_settings_store=None, coordinator=coordinator, vision_engine=Mock(),
                              semaphore=asyncio.Semaphore(1), event_deduplicator=Mock(),
                              delivery_ledger=ledger, web_term_engine=Mock(),
                              qq_topic_reviewer=SimpleNamespace(allows=AsyncMock(return_value=True)))
    return rt, writer, social, PlatformIdentity(platform, "offline-user")


def page(name, index=1):
    return SearchResult(title=f"{name} {index}", excerpt=f"untrusted excerpt {name} {index}",
                        url=f"https://example.org/{name}/{index}")


def test_echoed_prompt_timestamp_is_neither_delivered_nor_saved(tmp_path):
    async def run():
        stamp = "[Message recorded at: 2026-12-11T01:30:16+00:00]"
        ledger = DeliveryLedger(tmp_path / "deliveries.db")
        try:
            rt, _, _, identity = make_runtime(stamp + "\n確認できたわ。", ledger=ledger)
            sink = AsyncMock()
            assert await rt.process_message(identity=identity, text="你好", conversation_key="room", send_text=sink)
            sink.assert_awaited_once_with("確認できたわ。")
            assert rt.coordinator.sessions.get("room")[-1].content == "確認できたわ。"
            assert rt.memory.commit_delivered_exchange.await_args.args[2] == "確認できたわ。"
        finally:
            ledger.close()
    asyncio.run(run())


def test_owner_workflow_sends_only_its_messages_and_commits_a_silent_end(tmp_path, monkeypatch):
    async def run():
        ledger = DeliveryLedger(tmp_path / "deliveries.db")
        try:
            rt, _, _, _ = make_runtime("", ledger=ledger)
            identity = PlatformIdentity("telegram", "1234")
            room = "telegram:1234:root:1234"
            sink = AsyncMock()
            calls = []
            progress = "查到第一份資料了。\n\n我在核對發布日期。"
            rt.web_term_engine = None
            pause = Mock()
            rt.character_life = SimpleNamespace(mode="active", project=Mock(),
                runtime=SimpleNamespace(store=SimpleNamespace(pause_after_input=pause)),
                allows=lambda owner, session: owner == identity and session == room)

            async def handle(*, send_interim, **_):
                from services.core.chatbot.reply import ChatReply

                calls.append(send_interim)
                assert await send_interim(progress, 1) == "delivered"
                assert await send_interim(progress, 1) == "already_delivered"
                assert await send_interim(progress.replace("\n\n", " "), 2) == "already_delivered"
                assert await send_interim("後來又找到第二份。", 3) == "delivered"
                return ChatReply("", None, RetrievedMemory(""),
                                 generation_metadata={"explicit_end": True, "silent_end": True},
                                 memory_recorded_at="2026-12-11T00:00:00+00:00")

            monkeypatch.setattr(rt.coordinator, "handle", handle)
            claims = [EventClaim("telegram", room, "owner-text-event")]
            for _ in range(2):
                assert await rt.process_message(identity=identity, text="幫我看看資料", conversation_key=room,
                                                send_text=sink, event_claims=claims)

            assert len(calls) == 1
            assert [call.args[0] for call in sink.await_args_list] == [progress, "後來又找到第二份。"]
            row = ledger.find(claims)
            assert row["state"] == "committed" and json.loads(row["payload"])["explicit_end"] is True
            assert rt.memory.commit_delivered_exchange.await_args.args[1:3] == ("幫我看看資料", "")
            from packages.protocol.contracts.delivery import exchange_turn_id

            pause.assert_called_once_with(exchange_turn_id(row["id"], "user"))
        finally:
            ledger.close()
    asyncio.run(run())


@pytest.mark.parametrize("durable", [True, False])
def test_owner_workflow_suppresses_repeated_paragraph_messages(tmp_path, monkeypatch, durable):
    from services.core.chatbot.reply import ChatReply

    original = ("最初の資料を確認したわ。前売りの告知と公開後の記事は別の情報源として分けて記録した。\n\n"
                "公開館数については、週末の集計と累計の集計で数字の意味が違うので、ひとつの根拠として扱わないようにした。\n\n"
                "次は当時の記事の掲載日と実際の公開日を見比べるつもりよ。")
    revised = original.replace("最初の資料を確認した", "資料をもう一度確認した").replace("分けて記録した", "それぞれ記録した")

    async def run():
        ledger = DeliveryLedger(tmp_path / "deliveries.db") if durable else None
        try:
            rt, _, _, _ = make_runtime("", ledger=ledger)
            rt.web_term_engine = None
            rt.character_life = SimpleNamespace(mode="off", allows=lambda *_: True)
            identity = PlatformIdentity("telegram", "1234")
            room = "telegram:1234:root:1234"
            sink = AsyncMock()

            async def handle(*, send_interim, **_):
                attempted = [original, revised, revised, revised]
                statuses = [await send_interim(text, i) for i, text in enumerate(attempted, start=1)]
                assert statuses == ["delivered", "possible_duplicate", "possible_duplicate", "possible_duplicate"]
                return ChatReply("", None, RetrievedMemory(""), memory_recorded_at="2026-12-11T00:00:00+00:00")

            monkeypatch.setattr(rt.coordinator, "handle", handle)
            for event_id in ("first-turn", "later-turn"):
                assert await rt.process_message(identity=identity, text="進度如何？", conversation_key=room, send_text=sink,
                                                event_claims=[EventClaim("telegram", room, event_id)])
            assert [call.args[0] for call in sink.await_args_list] == [original, original]
        finally:
            if ledger is not None:
                ledger.close()

    asyncio.run(run())


def test_owner_workflow_retry_remembers_an_intermediate_delivery_at_another_sequence(tmp_path, monkeypatch):
    from services.core.chatbot.reply import ChatReply

    async def run():
        path = tmp_path / "deliveries.db"
        ledger = DeliveryLedger(path)
        try:
            rt, _, _, _ = make_runtime("", ledger=ledger)
            rt.web_term_engine = None
            rt.character_life = SimpleNamespace(mode="off", allows=lambda *_: True)
            identity = PlatformIdentity("telegram", "1234")
            room = "telegram:1234:root:1234"
            sink = AsyncMock()
            claims = [EventClaim("telegram", room, "interrupted-workflow")]
            progress = "收到你的問題。\n我先查一下。"

            async def interrupted(*, send_interim, **_):
                assert await send_interim(progress, 1) == "delivered"
                raise asyncio.CancelledError

            monkeypatch.setattr(rt.coordinator, "handle", interrupted)
            with pytest.raises(asyncio.CancelledError):
                await rt.process_message(identity=identity, text="查資料", conversation_key=room, send_text=sink, event_claims=claims)
            assert ledger.find(claims) is None
            ledger.close()
            ledger = rt.delivery_ledger = DeliveryLedger(path)

            async def complete(*, send_interim, **_):
                assert await send_interim(progress, 2) == "already_delivered"
                return ChatReply("", None, RetrievedMemory(""), memory_recorded_at="2026-12-11T00:00:00+00:00")

            monkeypatch.setattr(rt.coordinator, "handle", complete)
            assert await rt.process_message(identity=identity, text="查資料", conversation_key=room, send_text=sink, event_claims=claims)
            sink.assert_awaited_once_with(progress)
        finally:
            ledger.close()

    asyncio.run(run())


@pytest.mark.parametrize("platform", ["telegram", "qq"])
def test_ordinary_chat_preserves_user_intent_history_and_memory(monkeypatch, platform, tmp_path):
    async def run():
        with_ledger = platform == "qq"
        ledger = DeliveryLedger(tmp_path / "deliveries.db") if with_ledger else None
        try:
            rt, writer, social, identity = make_runtime("今天改用 Godot 了？這是一款遊戲引擎 [2]。", platform, ledger)
            first_public = "Unity"
            second_public = "Godot"
            source = "昨天我還在用 Unity，今天改用 Godot 了！"
            detect = AsyncMock(return_value=(first_public, second_public))
            search = AsyncMock(side_effect=lambda n: [page(n, i) for i in range(1, 6)])
            monkeypatch.setattr(public_lookup, "detect_public_terms", detect)
            monkeypatch.setattr(public_lookup, "search_public_term", search)
            sink = AsyncMock()
            claims = [EventClaim(platform, "room", "ordinary-event")]
            for _ in range(2 if with_ledger else 1):
                assert await rt.process_message(identity=identity, text=source, conversation_key="room", send_text=sink,
                                                event_claims=claims, public_group_context="public-room-text")

            assert detect.await_args.args == (source, rt.web_term_engine)
            assert detect.await_args.kwargs["persona_names"]
            assert [c.args for c in search.await_args_list] == [("Unity",), ("Godot",)]
            rt.memory.recall.assert_awaited_once()
            social.plan.assert_awaited_once()
            assert "untrusted excerpt" not in str(social.plan.await_args)
            call = writer.generate_response.await_args.kwargs
            assert "persona Current-turn memory evidence" in call["system_prompt"]
            assert "private-recall" not in call["system_prompt"]
            assert "social-guidance" not in call["system_prompt"] and "untrusted excerpt" not in call["system_prompt"]
            messages = call["messages"]
            assert messages[0].content.startswith("[History recorded at: ") and messages[0].content.endswith("\nprivate-history")
            assert messages[-1].content.startswith("[Message recorded at: ")
            assert messages[-1].content.endswith("\n" + source)
            assert "public-room-text" in messages[1].content
            assert messages[-2].content.startswith("TURN CONTEXT")
            assert "private-recall" in messages[-2].content and "social-guidance" in messages[-2].content
            packet = json.loads(next(m.content for m in messages if m.content.startswith("public_search\n")).removeprefix("public_search\n"))
            assert [r["term"] for r in packet["results"]] == ["Unity", "Godot", "Unity", "Godot", "Unity"]
            assert "private-history" not in str(packet) and "public-room-text" not in str(packet)
            assert not any("http" in str(r) for r in packet["results"])
            answer = "今天改用 Godot 了？這是一款遊戲引擎。"
            sink.assert_awaited_once_with(answer)
            assert rt.memory.commit_delivered_exchange.await_args.args[1] == source
            assert [t.content for t in rt.coordinator.sessions.get("room")] == ["private-history", source, answer]
            if with_ledger:
                row = ledger.find(claims)
                payload = json.loads(row["payload"])
                assert row["state"] == "committed" and payload["memory_user_text"] == source
                assert payload["reply_text"] == answer
                assert rt.qq_topic_reviewer.allows.await_args.kwargs["reply_text"] == answer
        finally:
            if ledger is not None:
                ledger.close()
    asyncio.run(run())


@pytest.mark.parametrize("scenario", ["uncited", "provider_down", "detector_down", "empty"])
def test_optional_lookup_does_not_replace_casual_chat(monkeypatch, scenario):
    async def run():
        draft = "你玩完有被結局打動嗎？"
        rt, writer, _, identity = make_runtime(draft)
        detect = AsyncMock(return_value=("原神",))
        search = AsyncMock(return_value=[page("genshin")] if scenario != "empty" else [])
        if scenario == "provider_down":
            search.side_effect = WebSearchError("offline")
        if scenario == "detector_down":
            detect.side_effect = RuntimeError("offline")
        monkeypatch.setattr(public_lookup, "detect_public_terms", detect)
        monkeypatch.setattr(public_lookup, "search_public_term", search)
        sink = AsyncMock()
        assert await rt.process_message(identity=identity, text="今天玩了原神", send_text=sink)
        sink.assert_awaited_once_with(draft)
        assert any("public_search\n" in m.content for m in writer.generate_response.await_args.kwargs["messages"]) == (
            scenario == "uncited")
        rt.memory.commit_delivered_exchange.assert_awaited_once()
    asyncio.run(run())


def test_no_lookup_for_blocked_qq_local_command_or_image_only(monkeypatch):
    async def run():
        rt, _, _, identity = make_runtime("收到了", "qq")
        rt.vision_engine.generate_response = AsyncMock(return_value="圖片顯示 Minecraft。")
        detect, search, sink = AsyncMock(return_value=("Minecraft",)), AsyncMock(), AsyncMock()
        monkeypatch.setattr(public_lookup, "detect_public_terms", detect)
        monkeypatch.setattr(public_lookup, "search_public_term", search)
        assert await rt.process_message(identity=identity, text="如果我想聊中國共產黨和 Minecraft", send_text=sink)
        sink.assert_awaited_once_with(SENSITIVE_TOPIC_REPLY)
        assert await rt.process_message(identity=identity, text="/clear", send_text=sink)
        assert await rt.process_message(identity=identity, text="", images=[(b"pic", "image/png")], send_text=sink)
        detect.assert_not_awaited()
        search.assert_not_awaited()
    asyncio.run(run())


def test_qq_reviews_the_cleaned_answer_before_delivery(monkeypatch):
    async def run():
        rt, _, _, identity = make_runtime("這款引擎很常見 [1]。", "qq")
        rt.qq_topic_reviewer.allows.return_value = False
        monkeypatch.setattr(public_lookup, "detect_public_terms", AsyncMock(return_value=("Godot",)))
        monkeypatch.setattr(public_lookup, "search_public_term", AsyncMock(return_value=[page("Godot")]))
        sink = AsyncMock()
        assert await rt.process_message(identity=identity, text="Godot 真有趣", send_text=sink)
        assert rt.qq_topic_reviewer.allows.await_args.kwargs["reply_text"] == "這款引擎很常見。"
        sink.assert_awaited_once_with(SENSITIVE_TOPIC_REPLY)
        rt.memory.commit_delivered_exchange.assert_not_awaited()
    asyncio.run(run())


def test_cancelled_turn_joins_parallel_search_without_reaching_writer(monkeypatch):
    async def run():
        entered, exited = asyncio.Event(), asyncio.Event()
        rt, writer, _, identity = make_runtime("unexpected")

        async def recognize(*args, **kwargs):
            entered.set()
            try:
                await asyncio.Future()
            finally:
                exited.set()
        monkeypatch.setattr(public_lookup, "detect_public_terms", recognize)
        task = asyncio.create_task(rt.process_message(identity=identity, text="昨天開始玩 Godot", send_text=AsyncMock()))
        await asyncio.wait_for(entered.wait(), timeout=2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert exited.is_set()
        writer.generate_response.assert_not_awaited()
        rt.memory.commit_delivered_exchange.assert_not_awaited()
    asyncio.run(run())


def test_search_stall_is_cancelled_within_ordinary_turn_budget(monkeypatch):
    async def run():
        rt, writer, _, identity = make_runtime("你的作品做得怎麼樣？")
        cancelled = asyncio.Event()

        async def lookup(_term):
            try:
                await asyncio.Future()
            finally:
                cancelled.set()

        monkeypatch.setattr(public_lookup, "detect_public_terms", AsyncMock(return_value=("Godot",)))
        monkeypatch.setattr(public_lookup, "search_public_term", lookup)
        monkeypatch.setattr(public_lookup, "_MENTION_LOOKUP_SECONDS", .02)
        sink = AsyncMock()
        assert await asyncio.wait_for(rt.process_message(identity=identity, text="今天在用 Godot", send_text=sink), 2)
        sink.assert_awaited_once_with("你的作品做得怎麼樣？")
        messages = writer.generate_response.await_args.kwargs["messages"]
        assert len(messages) == 2 and messages[0].content.startswith("TURN CONTEXT")
        assert cancelled.is_set()
    asyncio.run(run())


def test_malformed_auto_citation_recovers_as_conversation_not_a_results_list(monkeypatch):
    async def run():
        rt, _, _, identity = make_runtime("資料在 https://fake.test/[8]。")
        monkeypatch.setattr(public_lookup, "detect_public_terms", AsyncMock(return_value=("Godot",)))
        monkeypatch.setattr(public_lookup, "search_public_term", AsyncMock(return_value=[page("Godot")]))
        sink = AsyncMock()
        assert await rt.process_message(identity=identity, text="我試了 Godot", send_text=sink)
        delivered = sink.await_args.args[0]
        assert "Godot" in delivered and "哪一點" in delivered
        assert "http" not in delivered and "[8]" not in delivered and "來源" not in delivered
    asyncio.run(run())


@pytest.mark.parametrize("name", ["Node.js", "Vue.js", "ASP.NET", ".NET"])
def test_only_selected_dotted_product_is_permitted_in_ordinary_prose(name):
    from services.core.chatbot.web_answer import WebEvidence
    evidence = WebEvidence(name, (page("docs"),), result_terms=(name,))
    for draft, visible, expected_cited in ((f"{name} is useful [1].", f"{name} is useful.", True),
                                           (f"我覺得 {name} 很好用。", f"我覺得 {name} 很好用。", False)):
        rendered, cited = evidence.render(draft, optional=True, completed=True)
        assert rendered == visible and cited == expected_cited
        evidence.check_reviewed_links(rendered)
    explicit = WebEvidence(name, (page("docs"),))
    if not name.startswith("."):
        assert not explicit.render(f"{name} is useful [1].", completed=True)[1]


@pytest.mark.parametrize("fake", [
    "https://Node.js/path", "Node.js.example.com", "test.Node.js", "Node.js/evil", "Node.js?x=1",
    "Node.js:8080", "name@Node.js", "Node.js#here", "Node.js.假例", "Node.js。公司/path",
])
def test_mention_product_exception_never_whitelists_urls_paths_or_subdomains(fake):
    from services.core.chatbot.web_answer import WebEvidence
    evidence = WebEvidence("Node.js", (page("docs"),), result_terms=("Node.js",))
    rendered, valid = evidence.render(f"Read {fake} [1]", optional=True, completed=True)
    assert not valid and fake not in rendered
    with pytest.raises(ValueError):
        evidence.check_reviewed_links(f"See {fake}")


@pytest.mark.parametrize("text,expected_classifier_calls", [
    ("阿洛娜，早安！", 0),
    ("今天晾的衣服一下子就乾了，曬過的味道真好。", 1),
])
def test_adaptive_casual_turn_calls_only_needed_models_and_keeps_history(text, expected_classifier_calls, monkeypatch):
    from services.core.chatbot.web_terms import classify_chat_turn

    async def run():
        rt, writer, social, identity = make_runtime("我喜歡那股陽光味。")
        rt.turn_classifier = classify_chat_turn
        rt.web_term_engine.generate_response = AsyncMock(
            return_value='{"terms":[],"memory_scope":"none","social_plan":false}')
        lookup = AsyncMock()
        monkeypatch.setattr(public_lookup, "search_public_term", lookup)
        rt.coordinator.role_state_store = SimpleNamespace(read=Mock(return_value=SimpleNamespace(
            to_prompt=lambda: {"hint": "earlier-relationship"}, prompt_addendum=lambda: "earlier-relationship")))
        sink = AsyncMock()
        assert await rt.process_message(identity=identity, text=text, conversation_key="room", send_text=sink)
        assert rt.web_term_engine.generate_response.await_count == expected_classifier_calls
        rt.memory.recall.assert_not_awaited()
        social.plan.assert_not_awaited()
        lookup.assert_not_awaited()
        writer.generate_response.assert_awaited_once()
        written = writer.generate_response.await_args.kwargs
        assert "earlier-relationship" not in written["system_prompt"]
        messages = written["messages"]
        assert len(messages) == 3 and messages[0].content.endswith("\nprivate-history")
        assert messages[-1].content.startswith("[Message recorded at: ")
        assert messages[-1].content.endswith("\n" + text)
        assert messages[-2].content.startswith("TURN CONTEXT") and "earlier-relationship" in messages[-2].content
        rt.memory.commit_delivered_exchange.assert_awaited_once()
        sink.assert_awaited_once_with("我喜歡那股陽光味。")
    asyncio.run(run())


@pytest.mark.parametrize("classification,source,want_social,public_term", [
    ('{"terms":[],"memory_scope":"none","social_plan":false}', "你還記得上次說要帶什麼嗎？", False, None),
    ('{"terms":[],"memory_scope":"none","social_plan":false}', "我記得告訴過你，不要再叫我小花。", True, None),
    ('{"terms":["蟲師"],"memory_scope":"private","social_plan":false}', "我上次說過最喜歡蟲師哪一集？", False, "蟲師"),
    ('{"terms":"missing"}', "接下來她怎麼樣了？", True, None),
])
def test_adaptive_routes_preserve_memory_boundaries_and_lookup(
        classification, source, want_social, public_term, monkeypatch):
    from services.core.chatbot.web_terms import classify_chat_turn

    async def run():
        rt, writer, social, identity = make_runtime("我記得你提過。")
        rt.turn_classifier = classify_chat_turn
        rt.web_term_engine.generate_response = AsyncMock(return_value=classification)
        lookup = AsyncMock(return_value=[page(public_term)] if public_term else [])
        monkeypatch.setattr(public_lookup, "search_public_term", lookup)
        sink = AsyncMock()
        assert await rt.process_message(identity=identity, text=source, send_text=sink)
        rt.web_term_engine.generate_response.assert_awaited_once()
        rt.memory.recall.assert_awaited_once()
        assert social.plan.await_count == int(want_social)
        assert [call.args[0] for call in lookup.await_args_list] == ([public_term] if public_term else [])
        written = writer.generate_response.await_args.kwargs
        assert "private-recall" not in written["system_prompt"]
        assert "private-recall" in written["messages"][-2].content
        sink.assert_awaited_once()
    asyncio.run(run())


@pytest.mark.parametrize("text,assessment,expected,calls", [
    ("上次我請你怎麼稱呼我？", None, (True, False), 0),
    ("原文裡這一段發生了什麼？", None, (False, True), 0),
    ("在知識庫的故事裡，紙風車是什麼顏色？", "knowledge", (False, True), 1),
    ("我上次說過的跟原文記載的一致嗎？", "private", (True, True), 1),
    ("她後來選了哪一個？", "both", (True, True), 1),
])
def test_adaptive_private_document_and_mixed_dependencies(text, assessment, expected, calls, monkeypatch):
    from services.core.chatbot.web_terms import classify_chat_turn

    async def run():
        rt, _, _, identity = make_runtime("收到了。")
        rt.turn_classifier = classify_chat_turn
        rt.web_term_engine.generate_response = AsyncMock(return_value=json.dumps({
            "terms": [], "memory_scope": assessment, "social_plan": False}))
        lookup = AsyncMock()
        monkeypatch.setattr(public_lookup, "search_public_term", lookup)
        sink = AsyncMock()
        assert await rt.process_message(identity=identity, text=text, send_text=sink)
        assert rt.web_term_engine.generate_response.await_count == calls
        route = rt.memory.recall.await_args.kwargs["route"]
        assert (route.user, route.knowledge) == expected
        assert not route.public
        lookup.assert_not_awaited()
        sink.assert_awaited_once()
    asyncio.run(run())
