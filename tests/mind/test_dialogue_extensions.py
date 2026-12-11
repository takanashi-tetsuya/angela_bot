import asyncio
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, patch

import httpx

from packages.protocol.contracts.identity import PlatformIdentity
from packages.protocol.contracts.memory import RetrievedMemory
from packages.protocol.contracts.personal_owner import DESKTOP_SESSION
from services.core.chatbot.conversation import ChatTurn
from services.core.chatbot.dialogue_tools import get_weather, manage_tasks, search_knowledge
from services.core.chatbot.public_search_agent import generate_with_public_tool
from services.core.chatbot.web_page import explicit_urls, extract_page, page_url
from services.core.chatbot.web_search import SearchResult
from services.mind.runtime import MindRuntime
from services.mind.model import SandboxCommandDraft
from services.mind.scheduled_work import WorkResult
from tests.mind.test_native_public_tool import config, model_response


def call(name, args, index):
    return {"id": f"call{index}", "type": "function",
            "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)}}


class WebPageTests(unittest.IsolatedAsyncioTestCase):
    def test_extract_public_text_and_reject_nonpublic_addresses(self):
        page = extract_page(b"<html><title>Title</title><main><p>Article text</p>"
                            b"<script>ignored()</script><nav>navigation</nav></main></html>", "text/html")
        self.assertEqual(page["title"], "Title")
        self.assertEqual(page["text"], "Article text")
        for url in ("http://example.org/", "https://localhost/", "https://127.0.0.1/",
                    "https://example.org:8443/", "https://example.org.local/"):
            self.assertIsNone(page_url(url))
        self.assertEqual(explicit_urls("請讀 https://example.org/article。"),
                         {"https://example.org/article"})
        first = extract_page(("茶" * 6000).encode(), "text/plain")
        self.assertTrue(first["truncated"])
        second = extract_page(("茶" * 6000).encode(), "text/plain", offset=first["next_offset"])
        self.assertEqual(first["text"] + second["text"], "茶" * 6000)

    async def test_search_then_read_result_preserves_source_number_and_citation(self):
        url = "https://example.org/article"
        search = AsyncMock(return_value=[SearchResult("Article", "short excerpt", url)])
        reader = AsyncMock(return_value={"url": url, "title": "Article", "text": "Full article text", "truncated": False})
        packets = []
        replies = iter([
            model_response(calls=[call("search_web", {"term": "book"}, 1)]),
            model_response(calls=[call("read_webpage", {"result_id": 1}, 2)]),
            model_response("内容を確認したわ[1]。"),
        ])
        def transport(request):
            packets.append(json.loads(request.content))
            return next(replies)
        answer, evidence = await generate_with_public_tool(
            NS(configs=[config()]), messages=[ChatTurn("user", "查一下書籍")],
            system_prompt="persona", source_text="查一下書籍", platform="desktop",
            search=search, page_reader=reader, read_webpage_enabled=True,
            transport=httpx.MockTransport(transport))
        reader.assert_awaited_once_with(url)
        self.assertEqual(evidence.results[0].excerpt, "Full article text")
        observation = json.loads(packets[-1]["messages"][-1]["content"])
        self.assertEqual((observation["source_id"], observation["text"]), (1, "Full article text"))
        self.assertIn("[1]", answer)

    async def test_reader_cannot_fetch_a_url_the_user_or_search_did_not_supply(self):
        reader = AsyncMock()
        packets = []
        replies = iter([model_response(calls=[call("read_webpage", {"url": "https://example.org/unrequested"}, 1)]),
                        model_response("了解。")])
        def respond(request):
            packets.append(json.loads(request.content))
            return next(replies)
        await generate_with_public_tool(NS(configs=[config()]), messages=[ChatTurn("user", "こんにちは")],
            system_prompt="persona", source_text="こんにちは", platform="desktop", public_enabled=False,
            read_webpage_enabled=True, page_reader=reader, transport=httpx.MockTransport(respond))
        reader.assert_not_awaited()
        self.assertEqual(json.loads(packets[-1]["messages"][-1]["content"])["status"], "denied")

    async def test_direct_user_page_without_automatic_search(self):
        url = "https://example.org/article"
        reader = AsyncMock(return_value={"url": url, "title": "Article", "text": "Text", "truncated": False})
        replies = iter([model_response(calls=[call("read_webpage", {"url": url}, 1)]),
                        model_response("内容を読んだわ[1]。")])
        text = f"請閱讀 {url}"
        answer, evidence = await generate_with_public_tool(NS(configs=[config()]),
            messages=[ChatTurn("user", text)], system_prompt="persona", source_text=text, platform="desktop",
            public_enabled=False, read_webpage_enabled=True, page_reader=reader,
            transport=httpx.MockTransport(lambda _: next(replies)))
        reader.assert_awaited_once_with(url)
        self.assertEqual(evidence.results[0].url, url)
        self.assertIn("[1]", answer)


class ScopedToolTests(unittest.IsolatedAsyncioTestCase):
    async def test_knowledge_search_retains_only_authorized_document_evidence(self):
        owner = PlatformIdentity("desktop", "local")
        source = {"id": "doc", "original": "A source excerpt", "library": "books", "source": "chapter"}
        recall = AsyncMock(return_value=RetrievedMemory("document evidence", {"knowledge": [source]}, domains=("knowledge",)))
        host = NS(memory_system=NS(recall=recall))
        turn = NS(request=NS(identity=owner, session_key=DESKTOP_SESSION,
                             knowledge_bases=("books",), allowed_scopes=None), memory=RetrievedMemory(""))
        result = await search_knowledge(host, turn, {"query": "plot"})
        self.assertEqual(result, {"status": "ok", "sources": [source]})
        route = recall.call_args.args[2]
        self.assertFalse(route.user)
        self.assertTrue(route.knowledge)
        self.assertEqual(recall.call_args.kwargs["knowledge_bases"], ("books",))
        self.assertEqual(turn.memory.raw_result["knowledge"], [source])

    async def test_weather_requires_enabled_private_lookup_and_named_city(self):
        owner = PlatformIdentity("desktop", "local")
        turn = NS(request=NS(identity=owner, session_key=DESKTOP_SESSION, source_text="東京明天天氣"))
        with patch.dict(os.environ, {"ANGELA_WEATHER_ENABLED": "1"}), patch(
            "services.core.chatbot.dialogue_tools.weather", new=AsyncMock(return_value="public forecast")) as weather:
            self.assertEqual(await get_weather(turn, {"city": "東京", "day": "tomorrow"}),
                             {"status": "ok", "evidence": "public forecast"})
            self.assertEqual((await get_weather(turn, {"city": "大阪", "day": "tomorrow"}))["status"], "denied")
            weather.assert_awaited_once_with("東京", True)


class DialogueScheduleTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.now = 1000.
        self.calls = []
        async def quiet(_):
            return {"note": None, "revisit_after": 900}
        async def work_provider(work):
            self.calls.append(work)
            return WorkResult(checkpoint="completed text work", disposition="review",
                              sandbox_command=SandboxCommandDraft(argv=["echo", "fixture"], reason="test"))
        self.runtime = MindRuntime(Path(self.tmp.name), clock=lambda: self.now, min_interval=0,
                                   provider=quiet, work_provider=work_provider)
        with patch("services.mind.runtime.role_background", return_value=("fixture", "Angela")):
            await self.runtime.start(background=False)
        self.addAsyncCleanup(self.runtime.close)
        owner = PlatformIdentity("desktop", "local")
        self.turn = NS(request=NS(identity=owner, session_key=DESKTOP_SESSION,
            source_text="每天上網查數論", character_life=NS(runtime=self.runtime,
                allows=lambda identity, session: identity == owner and session == DESKTOP_SESSION)))

    async def test_self_managed_task_runs_repeatedly_without_command_authority(self):
        async def thought(data):
            self.calls.append(data)
            source = next(source for source in data["sources"] if source["kind"] == "wake.self")
            text = "completed text work" if len(self.calls) == 1 else "I reached a distinct conclusion about the problem"
            return {"note": {"text": text, "links": [source["id"]]},
                    "revisit_after": 600}

        self.runtime.provider = thought
        args = {"action": "create", "kind": "text", "goal": "Review number theory", "delay_minutes": 0, "repeat_minutes": 5}
        result = await manage_tasks(self.turn, args)
        self.assertEqual(result["status"], "ok")
        task_id = result["task"]["id"]
        self.assertEqual((await manage_tasks(self.turn, args))["task"]["id"], task_id)
        self.assertFalse((await manage_tasks(self.turn, args))["created"])
        with patch.object(self.runtime, "_sandbox_workspace_context", return_value={"enabled": True}), patch.object(
            self.runtime, "_execute_background_sandbox", new=AsyncMock()) as sandbox:
            self.assertTrue(await self.runtime.step())
            self.assertNotIn("sandbox_workspace", self.calls[-1])
            self.now += 300
            self.assertTrue(await self.runtime.step())
            sandbox.assert_not_awaited()
        row = (await manage_tasks(self.turn, {"action": "show", "task_id": task_id}))["task"]
        self.assertEqual((row["status"], row["runs"], row["last_result"]),
                         ("active", 2, "I reached a distinct conclusion about the problem"))
        self.assertEqual((await manage_tasks(self.turn, {"action": "pause", "task_id": task_id}))["status"], "ok")
        self.assertIsNone(self.runtime.work.due())
        self.assertEqual((await manage_tasks(self.turn, {"action": "cancel", "task_id": task_id}))["status"], "ok")

    async def test_background_wake_executes_once_without_another_chat(self):
        args = {"action": "create", "kind": "reminder", "goal": "Check the tea", "delay_minutes": 0, "repeat_minutes": 0}
        result = await manage_tasks(self.turn, args)
        task_id = result["task"]["id"]
        self.runtime.start_background()
        async with asyncio.timeout(2):
            while True:
                row = next(row for row in self.runtime.work.list() if row["id"] == task_id)
                if row["runs"]:
                    break
                await asyncio.sleep(.01)
        self.assertEqual((row["status"], row["checkpoint"]), ("review", "Check the tea"))
        runs = self.runtime.work.agent_runs()
        self.assertEqual([(item["id"], item["run"], item["checkpoint"]) for item in runs],
                         [(task_id, 1, "Check the tea")])
        self.assertIsNone(self.runtime.work.due())

    async def test_background_wake_executes_text_work_without_another_chat(self):
        async def thought(data):
            self.calls.append(data)
            source = next(source for source in data["sources"] if source["kind"] == "wake.self")
            return {"note": {"text": "completed text work", "links": [source["id"]]}, "revisit_after": 600}

        self.runtime.provider = thought
        result = await manage_tasks(self.turn, {"action": "create", "goal": "Review a math concept"})
        self.assertEqual(result["status"], "ok")
        task = result["task"]
        task_id = task["id"]
        self.assertEqual((task["kind"], task["repeat_minutes"]), ("text", 0))
        self.assertEqual(self.runtime.work.due()["id"], task_id)
        with patch.object(self.runtime, "_execute_background_sandbox", new=AsyncMock()) as sandbox:
            self.runtime.start_background()
            async with asyncio.timeout(3):
                while True:
                    row = next(row for row in self.runtime.work.list() if row["id"] == task_id)
                    if row["runs"]:
                        break
                    await asyncio.sleep(.02)
            sandbox.assert_not_awaited()
        self.assertEqual((row["status"], row["checkpoint"]), ("done", "completed text work"))
        self.assertEqual(len(self.calls), 1)

    async def test_autonomous_wake_reads_research_and_shares_one_finding(self):
        from packages.protocol.contracts.personal_owner import PersonalOwner
        from services.core.chatbot.telegram_life import SharedPersonalLife
        from services.mind.deliberation import LocalThoughtModel

        packets = []

        async def think(messages, schema, max_tokens):
            packets.append(messages)
            if len(packets) == 1:
                return {"note": None, "revisit_after": 300,
                        "research": {"action": "search_web", "target": "数論 公開資料"}}
            if len(packets) == 2:
                return {"note": None, "revisit_after": 300,
                        "research": {"action": "read_webpage", "target": "1"}}
            return {"note": {"text": "公開資料で例題を確認した。", "utterance": "面白い例題を一つ見つけたわ。",
                             "audience": "shareable", "links": ["research2"]}, "revisit_after": 900}

        self.runtime.provider = LocalThoughtModel(NS(complete_local_text=think))
        self.runtime.work.add_dialogue_task("数論の例題を調べる", 0, delay=30, kind="text")
        self.now += 30
        search = AsyncMock(return_value=[SearchResult("Example", "Public excerpt", "https://example.org/math")])
        read = AsyncMock(return_value={"url": "https://example.org/math", "title": "Example", "text": "A worked problem."})
        with patch.dict(os.environ, {"ANGELA_AUTO_PUBLIC_LOOKUP": "1"}), patch(
                "services.mind.research.search_web", search), patch("services.mind.research.read_page", read):
            self.assertTrue(await self.runtime.step())
        search.assert_awaited_once_with("数論 公開資料")
        read.assert_awaited_once_with("https://example.org/math")
        self.assertEqual(packets[0], packets[1][:len(packets[0])])
        self.assertEqual(packets[1], packets[2][:len(packets[1])])
        self.assertEqual(self.runtime.store.snapshot().next_wake, self.now + 900)
        self.assertEqual(len(self.runtime.store.research_history()), 2)
        life = SharedPersonalLife(self.runtime, PersonalOwner("42"))
        life._contact_marker().touch()
        send = AsyncMock()
        room = NS(user_id=42, thread_id=0)
        with patch.dict(os.environ, {"ANGELA_TELEGRAM_MIND_USER_ID": "42"}):
            options = {"can_send": lambda _: True, "busy": lambda _: False, "send": send}
            self.assertFalse(await life.deliver_work_notice(room, **options))
            self.assertTrue(await life.deliver_thought(room, **options))
            self.assertFalse(await life.deliver_thought(room, **options))
        send.assert_awaited_once_with(room, "面白い例題を一つ見つけたわ。")

    async def test_silent_end_persists_and_waits_for_new_input(self):
        async def think(data):
            self.calls.append(data)
            return {"note": None, "revisit_after": 60, "end_wake": len(self.calls) == 2}

        self.runtime.provider = think
        self.assertTrue(await self.runtime.step())
        self.now += 60
        self.assertTrue(await self.runtime.step())
        self.assertTrue(self.runtime.store.snapshot().wake_paused)
        self.now += 3600
        self.runtime.store.append_event("sandbox.gateway", "later", "sandbox.result", "completed")
        self.assertFalse(await self.runtime.step())
        await self.runtime.close()

        restored = MindRuntime(Path(self.tmp.name), clock=lambda: self.now, min_interval=0, provider=think)
        with patch("services.mind.runtime.role_background", return_value=("fixture", "Angela")):
            await restored.start(background=False)
        self.addAsyncCleanup(restored.close)
        self.assertFalse(await restored.step())
        self.assertEqual(len(self.calls), 2)
        restored.store.append_event("desktop.dialogue", "new-utterance", "dialogue.delivered", "one more question")
        self.assertTrue(await restored.step())
        self.assertFalse(restored.store.snapshot().wake_paused)
        self.assertEqual(len(self.calls), 3)

    async def test_task_denials_explain_which_fields_to_correct(self):
        create = {"action": "create", "goal": "Review a math concept"}
        for args, field in (
            ({"action": "create"}, "goal"),
            (dict(create, kind="unsupported"), "kind"),
            (dict(create, delay_minutes=None), "delay_minutes"),
            (dict(create, repeat_minutes=2), "repeat_minutes"),
            (dict(create, task_id="unexpected"), "create takes"),
            ({"action": "list", "goal": "irrelevant"}, "list only takes"),
            ({"action": "show"}, "task_id"),
        ):
            with self.subTest(args=args):
                result = await manage_tasks(self.turn, args)
                self.assertEqual(result["status"], "denied")
                self.assertIn(field, result["reason"])
        self.assertEqual((await manage_tasks(self.turn, {"action": "list"}))["tasks"], [])

    async def test_public_schedule_uses_user_supplied_query_and_fixed_lookup(self):
        args = {"action": "create", "kind": "public_search", "goal": "數論", "delay_minutes": 0, "repeat_minutes": 0}
        self.assertEqual((await manage_tasks(self.turn, dict(args, goal="unmentioned")))["status"], "denied")
        task = (await manage_tasks(self.turn, args))["task"]
        await self.runtime.step()
        with patch("services.core.chatbot.web_search.search_web", new=AsyncMock(
            return_value=[SearchResult("Title", "Excerpt", "https://example.org")])) as search:
            self.assertTrue(await self.runtime.step())
            search.assert_awaited_once_with("數論")
        row = (await manage_tasks(self.turn, {"action": "show", "task_id": task["id"]}))["task"]
        self.assertIn("Excerpt", row["last_result"])
        self.assertEqual(row["status"], "review")

    async def test_weather_schedule_uses_fixed_provider_when_due(self):
        self.turn.request.source_text = "每天查東京天氣"
        args = {"action": "create", "kind": "weather", "goal": "東京", "delay_minutes": 0, "repeat_minutes": 60}
        with patch.dict(os.environ, {"ANGELA_WEATHER_ENABLED": "1"}), patch(
            "services.core.chatbot.environment_status.weather", new=AsyncMock(return_value="Tokyo weather evidence")) as lookup:
            result = await manage_tasks(self.turn, args)
            self.assertEqual(result["status"], "ok")
            await self.runtime.step()
            self.assertTrue(await self.runtime.step())
            lookup.assert_awaited_once_with("東京")
        row = (await manage_tasks(self.turn, {"action": "show", "task_id": result["task"]["id"]}))["task"]
        self.assertEqual(row["last_result"], "Tokyo weather evidence")
        self.assertEqual(row["status"], "active")

    async def test_writer_offers_new_tools_and_creates_task_through_native_call(self):
        from services.core.chatbot.agent_context import recall_activity
        from services.core.chatbot.chat_service import ConversationCoordinator
        from services.core.chatbot.conversation import ConversationSessionBuffer
        from services.core.chatbot.llm.engine import GenerationText
        from services.core.chatbot.recent_context import RecentContextStore
        from services.core.chatbot.web_terms import TurnNeeds

        life = self.turn.request.character_life
        life.writer_notes = lambda *_: ()
        life.writer_previous_speech = lambda *_: None
        life.writer_self_state = lambda *_: {}
        memory = NS(backend_name="mem0", supports_documents=True,
                    recorded_at=lambda: "2026-12-11T00:00:00+00:00",
                    recall=AsyncMock(return_value=RetrievedMemory("")))
        engine = NS(configs=[config()], generate_response=AsyncMock(
            return_value=GenerationText("了解したわ。", finish_reason="stop")))
        store = RecentContextStore(Path(self.tmp.name) / "recent.sqlite", archive=True)
        self.addCleanup(store.close)
        host = ConversationCoordinator(chat_engine=engine, sessions=ConversationSessionBuffer(recent_store=store),
                                       memory_system=memory, system_prompt_factory=lambda _: "persona")
        packets = []
        stamp = "[Message recorded at: 2026-12-11T00:00:00+00:00]"
        replies = iter([model_response(stamp + "\nSet a reminder for tea.", calls=[call("manage_scheduled_tasks",
            {"action": "create", "kind": "reminder"}, 1)]), model_response(calls=[call("manage_scheduled_tasks",
            {"action": "create", "kind": "reminder", "goal": "Tea", "delay_minutes": 5}, 2)]),
                        model_response(calls=[call("send_message", {"text": stamp + "\n登録したわ。"}, 3)]),
                        model_response(calls=[call("send_message", {"text": "登録しておいたわ。"}, 4)]),
                        model_response("I can let the reminder run at the scheduled time."),
                        model_response(calls=[call("end_turn", {}, 5)])])
        def respond(request):
            packets.append(json.loads(request.content))
            return next(replies)
        real_client = httpx.AsyncClient
        send = AsyncMock(side_effect=("delivered", "possible_duplicate"))
        with patch.dict(os.environ, {"ANGELA_WEATHER_ENABLED": "1", "ANGELA_PROSPECTIVE_RECALL": "0"}), patch(
            "services.core.chatbot.public_search_agent.httpx.AsyncClient",
            side_effect=lambda **kw: real_client(**dict(kw, transport=httpx.MockTransport(respond)))):
            reply = await host.handle(identity=self.turn.request.identity, text="五分鐘後提醒我泡茶",
                conversation_key=DESKTOP_SESSION, defer_commit=True, character_life=life,
                native_public_tool=True, turn_needs=TurnNeeds(memory_scope="none", social_plan=False), send_interim=send)
        names = {entry["function"]["name"] for entry in packets[0]["tools"]}
        self.assertTrue({"search_web", "read_webpage", "search_knowledge", "get_weather",
                         "manage_scheduled_tasks"} <= names)
        self.assertNotIn("run_command", names)
        send_tool = next(entry["function"] for entry in packets[0]["tools"] if entry["function"]["name"] == "send_message")
        self.assertIn("possible_duplicate", send_tool["description"])
        tool = next(entry["function"] for entry in packets[0]["tools"]
                    if entry["function"]["name"] == "manage_scheduled_tasks")
        self.assertEqual(tool["parameters"]["required"], ["action"])
        self.assertEqual(tool["parameters"]["properties"]["repeat_minutes"]["default"], 0)
        observation = json.loads(packets[2]["messages"][-1]["content"])
        self.assertEqual(observation["status"], "ok")
        self.assertEqual((observation["task"]["execution"], observation["task"]["runs"]), ("self_wake", 0))
        self.assertEqual(packets[1]["messages"][:len(packets[0]["messages"])], packets[0]["messages"])
        self.assertEqual(packets[2]["messages"][:len(packets[1]["messages"])], packets[1]["messages"])
        self.assertEqual(packets[0]["tools"], packets[-1]["tools"])
        row = self.runtime.work.list(origin="self")[0]
        self.assertEqual((row["kind"], row["next_at"], row["interval_seconds"]),
                         ("dialogue_reminder", self.now + 300, 0))
        self.assertTrue(packets[0]["messages"][-1]["content"].startswith(stamp + "\n"))
        self.assertEqual(packets[1]["messages"][-2]["content"], "Set a reminder for tea.")
        self.assertEqual([attempt.args for attempt in send.await_args_list], [("登録したわ。", 1), ("登録しておいたわ。", 2)])
        skipped = json.loads(packets[4]["messages"][-1]["content"])
        self.assertEqual((skipped["status"], skipped["delivery"]), ("denied", "possible_duplicate"))
        self.assertIn("only the new detail or correction", skipped["reason"])
        self.assertEqual(reply.text, "")
        self.assertTrue(reply.generation_metadata["explicit_end"])
        _, activity = store.read_agent_history(DESKTOP_SESSION, desktop=True)
        records = [json.loads(item["content"]) for item in activity]
        by_call = {item["call_id"]: item for item in records if "call_id" in item}
        self.assertEqual(by_call["call1"]["result"]["status"], "denied")
        self.assertEqual(by_call["call1"]["intention"], "Set a reminder for tea.")
        self.assertEqual(by_call["call2"]["result"]["task"]["id"], row["id"])
        self.assertEqual(by_call["call1"]["trigger_id"], by_call["call2"]["trigger_id"])
        thought = next(item for item in records if item.get("kind") == "private_reflection")
        self.assertEqual(thought["text"], "I can let the reminder run at the scheduled time.")
        self.assertEqual(thought["trigger_id"], by_call["call1"]["trigger_id"])
        self.assertEqual(by_call["call3"]["result"]["text"], "登録したわ。")
        self.assertFalse(store.read_agent_history(DESKTOP_SESSION, desktop=False)[1])

        later = NS(request=self.turn.request, messages=[ChatTurn("user", "what happened to call1?")])
        recalled = recall_activity(host, later, "call1")
        self.assertEqual(len(recalled), 1)
        self.assertIn('"status":"denied"', recalled[0]["evidence"])
        self.now += 300
        self.assertTrue(await self.runtime.step())
        own_run = next(item for item in recall_activity(host, later, row["id"]) if item["id"].startswith("work:"))
        self.assertIn('"actor":"Angela","trigger":"self_scheduled_time"', own_run["evidence"])
