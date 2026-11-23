"""Telegram incoming-message through delivered journal, with synthetic users and two fake transports."""
import asyncio
import json
from itertools import count
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from services.core.adapters import telegram as tg
from services.core.chatbot.chat_service import ConversationCoordinator
from services.core.chatbot.event_dedup import PersistentEventDeduplicator
from services.core.chatbot.group_floor import GroupFloor
from services.core.chatbot.initiative import GroupAttention
from services.core.chatbot.runtime import AdapterRuntime
from services.core.chatbot.llm.engine import GenerationText
from services.core.chatbot.llm.user_settings import UserModelSettingsStore
from packages.protocol.contracts.memory import RetrievedMemory
from services.core.chatbot.conversation import ConversationJournal, ConversationSessionBuffer

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


class OfflineEngine:
    def __init__(self):
        self.decisions = []
        self.writes = []
        self.decision = '{"action":"speak"}'
        self.answer = '可以先到官網查時間。'
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.hold = None

    async def generate_response(self, *, messages, task_context="", **kwargs):
        deciding = task_context == "group:attention"
        target = self.decisions if deciding else self.writes
        target.append([turn.content for turn in messages])
        if self.hold == ("attention" if deciding else "writer"):
            self.started.set()
            await self.release.wait()
        result = self.decision if deciding else self.answer
        if isinstance(result, Exception):
            raise result
        return GenerationText(result, model="offline", finish_reason="stop")


class Chat:
    def __init__(self, runtime, engine):
        self.runtime = runtime
        self.engine = engine
        self.tasks = []
        self.ids = count(1)
        self.bot = SimpleNamespace(id=999, username="AronaBot", send_message=AsyncMock(), send_chat_action=AsyncMock())
        app = SimpleNamespace(bot_data={"group_floor":GroupFloor(), "group_attention":GroupAttention(),
                                       "attention_pending":set(), "adapter_runtime":runtime},
                              create_task=self.task)
        self.context = SimpleNamespace(application=app, bot=self.bot)

    def task(self, coro, **kwargs):
        task = asyncio.create_task(coro)
        self.tasks.append(task)
        return task

    async def post(self, text, *, user=7, chat=-100, thread=5):
        sender = SimpleNamespace(id=user, username=f"u{user}", full_name=f"user {user}", is_bot=False)
        message = SimpleNamespace(text=text, caption=None, reply_to_message=None, photo=None, sticker=None,
                                  message_thread_id=thread)
        update = SimpleNamespace(effective_chat=SimpleNamespace(id=chat,type="supergroup"), effective_user=sender,
                                 effective_message=message, message=message,update_id=next(self.ids))
        await tg.handle_message(update,self.context)
        return update

    async def drain(self):
        if self.tasks:
            await asyncio.wait_for(asyncio.gather(*self.tasks),3)
        tasks = list(tg.user_debounce_tasks.values())
        if tasks:
            await asyncio.wait_for(asyncio.gather(*tasks),3)

    def sent(self):
        return [call.kwargs["text"] for call in self.bot.send_message.await_args_list]


@pytest.fixture
async def chat(monkeypatch,tmp_path):
    # Keep the real test-disk journal write on this loop. The restricted test
    # namespace can lose worker-thread wakeups during asyncio shutdown.
    async def on_loop(fn, /, *args, **kwargs):
        return fn(*args, **kwargs)
    monkeypatch.setattr(asyncio, "to_thread", on_loop)
    monkeypatch.setenv("TELEGRAM_GROUP_MODE","attention")
    monkeypatch.setenv("BOT_DEBOUNCE_WAIT","0")
    for name in ("TELEGRAM_TEST_INVITE", "TELEGRAM_WHITELIST_ENABLED"):
        monkeypatch.delenv(name,raising=False)
    engine = OfflineEngine()
    memory = SimpleNamespace(backend_name="sennmem-dialog", storage_identity="synthetic", recorded_at=lambda: "2026-11-01T12:00:00+09:00",
        recall=AsyncMock(return_value=RetrievedMemory("", {"backend":"sennmem-dialog","events":[]})),
        commit_delivered_exchange=AsyncMock())
    journal = ConversationJournal(tmp_path/"journal",batch_exchanges=1)
    coordinator = ConversationCoordinator(chat_engine=engine, fast_chat_engine=engine, memory_system=memory,
        system_prompt_factory=lambda context: context,sessions=ConversationSessionBuffer(),journal=journal)
    ledger = PersistentEventDeduplicator(tmp_path/"events.sqlite")
    runtime = AdapterRuntime(memory=memory,journal=journal,ingestion_worker=None,growth_worker=None,
        model_settings_store=UserModelSettingsStore(tmp_path/"settings"),coordinator=coordinator,vision_engine=engine,
        semaphore=asyncio.Semaphore(2),event_deduplicator=ledger)
    fixture = Chat(runtime,engine)
    try:
        yield fixture
    finally:
        engine.release.set()
        await fixture.drain()
        ledger.close()


async def test_explicit_name_skips_floor_inference_while_writer_answers(chat):
    await chat.post("@AronaBot 幫我看一下展覽時間")
    await chat.drain()
    assert chat.engine.decisions == []
    assert len(chat.engine.writes) == 1
    assert chat.sent() == [chat.engine.answer]


async def test_public_request_uses_room_text_for_writer_only(chat):
    shared = "水彩班的座位代碼是珊瑚甲"
    outside = "茶會座位代碼是琥珀乙"
    other_topic = "陶藝教室代碼是琉璃丙"
    await chat.post(shared,user=8)
    await chat.post(outside,user=8,chat=-101)
    await chat.post(other_topic,user=8,thread=6)
    prompt = "大家知道要去哪查附近的開館時間嗎？"
    update = await chat.post(prompt)
    await chat.drain()
    assert len(chat.engine.decisions) == len(chat.engine.writes) == 1
    for packet in [chat.engine.decisions[0],chat.engine.writes[0]]:
        visible = " ".join(packet)
        assert shared in visible and outside not in visible and other_topic not in visible
    identity = tg.telegram_identity(update)
    assert identity.platform_user_id == "group:-100:5:7"
    turns = chat.runtime.coordinator.sessions.get(tg.telegram_conversation_key(update,identity))
    assert [(turn.role,turn.content) for turn in turns] == [("user",prompt),("assistant",chat.engine.answer)]
    files = list(chat.runtime.journal.root.rglob("*.ready.txt"))
    assert len(files) == 1 and identity.storage_key in files[0].parts
    rows = [json.loads(line.removeprefix("conversation_record: ")) for line in files[0].read_text().splitlines()
            if line.startswith("conversation_record: ")]
    assert [row["content"] for row in rows] == [prompt,chat.engine.answer]
    assert all(marker not in files[0].read_text() for marker in [shared,outside,other_topic])
    writes = chat.runtime.memory.commit_delivered_exchange
    writes.assert_awaited_once()
    assert writes.await_args.args[:3] == (identity,prompt,chat.engine.answer)
    assert shared not in str(writes.await_args)
    assert shared not in str(chat.runtime.memory.recall.await_args)


@pytest.mark.parametrize("decision", [TimeoutError("model unavailable"), "not json",'{"action":"wait"}'])
async def test_uncertain_or_wait_decision_never_reaches_writer(chat,decision):
    chat.engine.decision = decision
    await chat.post("各位知道怎麼調整展架的高度嗎？")
    await chat.drain()
    assert len(chat.engine.decisions) == 1
    assert chat.engine.writes == [] and chat.sent() == []


@pytest.mark.parametrize("hold",["attention","writer"])
async def test_human_interjection_cancels_in_flight_voluntary_turn(chat,hold):
    chat.engine.hold = hold
    await chat.post("大家知道週六幾點開館嗎？")
    await asyncio.wait_for(chat.engine.started.wait(),3)
    await chat.post("我看過公告了，九點開門。",user=8)
    chat.engine.release.set()
    await chat.drain()
    assert chat.sent() == []
    assert not list(chat.runtime.journal.root.rglob("*.ready.txt"))


async def test_voluntary_turn_can_complete_two_paragraphs(chat):
    chat.engine.answer = "可以查公告。\n\n入口也有一份。"
    await chat.post("各位知道能去哪裡看時間表嗎？")
    await chat.drain()
    assert chat.sent() == ["可以查公告。","入口也有一份。"]
    assert len(list(chat.runtime.journal.root.rglob("*.ready.txt"))) == 1


@pytest.mark.parametrize("action", ["wait", "speak"])
async def test_replayed_group_update_never_repeats_a_completed_decision(chat,action):
    chat.engine.decision = json.dumps({"action":action})
    update = await chat.post("大家知道教室星期幾開放嗎？")
    await chat.drain()
    await tg.handle_message(update,chat.context)
    await chat.drain()
    assert len(chat.engine.decisions) == 1
    assert len(chat.sent()) == int(action == "speak")
