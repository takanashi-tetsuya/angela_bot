"""Exercise the planning plugin through the host writer and delivery path."""
import asyncio
import json

import pytest

from services.core.chatbot.chat_service import ConversationCoordinator
from packages.protocol.contracts.memory import RetrievedMemory
from services.core.chatbot.conversation import ConversationSessionBuffer
from packages.protocol.contracts.identity import PlatformIdentity
from packages.plugins.psychology import SocialReasoner

from .test_social_reasoning import CURRENT, PRIVATE_HINT, FakeEngine, payload


class FakeMemory:
    def __init__(self):
        self.committed = []

    async def recall(self, *_args, **_kwargs):
        return RetrievedMemory("", raw_result={"memories": [], "domains": {}})

    async def commit_delivered_exchange(self, _identity, user, assistant, **_kwargs):
        self.committed.append((user, assistant))


def test_coordinator_keeps_actual_history_writer_and_delivered_memory_separate():
    async def check():
        identity = PlatformIdentity("test", "social-user")
        sessions = ConversationSessionBuffer()
        sessions.add(identity.key, "user", "Old preference: coffee.", message_id="old")
        sessions.add(identity.key, "assistant", "I noted coffee.", message_id="assistant")

        def response(call):
            packet = json.loads(call["messages"][0].content)
            return payload(packet["sources"][-1]["id"])

        planner_engine = FakeEngine(response)
        writer = FakeEngine("REAL_WRITER_REPLY: tea it is.")
        memory = FakeMemory()
        coordinator = ConversationCoordinator(
            chat_engine=writer, memory_system=memory, sessions=sessions,
            system_prompt_factory=lambda context: "Existing writer persona. " + context,
            social_reasoner=SocialReasoner(planner_engine))
        reply = await coordinator.handle(identity=identity, text=CURRENT, defer_commit=True)
        assert reply.generation_metadata["social_reasoning"]["status"] == "ready"
        packet = json.loads(planner_engine.calls[0]["messages"][0].content)
        assert [(s["role"], s["content"]) for s in packet["sources"]] == [
            ("user", "Old preference: coffee."), ("assistant", "I noted coffee."), ("user", CURRENT)]
        assert [(t.role, t.content) for t in writer.calls[0]["messages"]] == [
            ("user", "Old preference: coffee."), ("assistant", "I noted coffee."), ("user", CURRENT)]
        assert PRIVATE_HINT in writer.calls[0]["system_prompt"]
        assert "Existing writer persona." in writer.calls[0]["system_prompt"]
        assert PRIVATE_HINT not in json.dumps(reply.generation_metadata)
        assert memory.committed == []
        await reply.finalize()
        await reply.finalize()
        assert memory.committed == [(CURRENT, reply.text)]
        assert PRIVATE_HINT not in repr(memory.committed)
        assert PRIVATE_HINT not in repr(sessions.get(identity.key))
        assert sessions.get(identity.key)[-1].content == reply.text
    asyncio.run(check())


@pytest.mark.parametrize("invalid", ["broken JSON", payload("turn:does-not-exist")])
def test_coordinator_still_runs_existing_writer_after_invalid_plan(invalid):
    async def check():
        memory = FakeMemory()
        writer = FakeEngine("EXISTING_WRITER_RESPONSE")
        planner_engine = FakeEngine(invalid)
        coordinator = ConversationCoordinator(
            chat_engine=writer, memory_system=memory, sessions=ConversationSessionBuffer(),
            system_prompt_factory=lambda _: "BASE_PERSONA",
            social_reasoner=SocialReasoner(planner_engine))
        reply = await coordinator.handle(identity=PlatformIdentity("test", "fallback"),
                                         text=CURRENT, defer_commit=True)
        assert reply.text == "EXISTING_WRITER_RESPONSE"
        assert len(writer.calls) == len(planner_engine.calls) == 1
        assert writer.calls[0]["system_prompt"].startswith("BASE_PERSONA")
        assert "【角色當輪反應】" not in writer.calls[0]["system_prompt"]
        assert reply.generation_metadata["social_reasoning"]["status"] == "invalid_or_unavailable"
    asyncio.run(check())


def test_valid_noop_keeps_writer_persona_and_reports_ready_without_injecting_guidance():
    async def check():
        writer = FakeEngine("REAL_WRITER_REPLY")
        planner = FakeEngine({"hint": "", "refs": []})
        coordinator = ConversationCoordinator(
            chat_engine=writer, memory_system=FakeMemory(), sessions=ConversationSessionBuffer(),
            system_prompt_factory=lambda _: "BASE_PERSONA",
            social_reasoner=SocialReasoner(planner))
        reply = await coordinator.handle(identity=PlatformIdentity("test", "noop"),
                                         text=CURRENT, defer_commit=True)
        assert reply.text == "REAL_WRITER_REPLY"
        assert len(writer.calls) == len(planner.calls) == 1
        assert writer.calls[0]["system_prompt"].startswith("BASE_PERSONA")
        assert "【角色當輪反應】" not in writer.calls[0]["system_prompt"]
        assert reply.generation_metadata["social_reasoning"]["status"] == "ready"
        assert reply.generation_metadata["social_reasoning"]["has_guidance"] is False
        assert reply.generation_metadata["social_reasoning"]["source_count"] == 0
    asyncio.run(check())
