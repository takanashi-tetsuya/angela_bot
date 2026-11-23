"""The plugin has no platform dependencies and does not write during planning."""
import asyncio
from dataclasses import dataclass
from types import SimpleNamespace

import pytest

from packages.plugins.psychology import create_psychology_plugin
from packages.plugins.psychology.contracts import PlannerMessage

from .test_social_reasoning import FakeEngine


def test_disabled_plugin_never_constructs_a_store(tmp_path, monkeypatch):
    monkeypatch.setenv("AEVNEMA_SOCIAL_REASONING", "off")
    path = tmp_path / "private" / "state.sqlite"
    assert create_psychology_plugin(None, state_path=path, is_failure_notice=lambda _: False) is None
    assert not path.parent.exists()


def test_invalid_setting_fails_before_creating_any_state(tmp_path, monkeypatch):
    monkeypatch.setenv("AEVNEMA_SOCIAL_REASONING", "maybe")
    path = tmp_path / "state.sqlite"
    with pytest.raises(ValueError, match="must be a boolean"):
        create_psychology_plugin(None, state_path=path, is_failure_notice=lambda _: False)
    assert not path.exists()


def test_host_message_and_failure_notice_survive_plugin_reopen(tmp_path, monkeypatch):
    monkeypatch.delenv("AEVNEMA_SOCIAL_REASONING", raising=False)

    @dataclass(frozen=True)
    class HostMessage(PlannerMessage):
        pass

    path = tmp_path / "state.sqlite"
    user = SimpleNamespace(key="console:1")
    turn = SimpleNamespace(role="user", content="Please ask me first.", message_id="current")
    plan_data = {"hint": "", "relationship_update": "Ask before acting.", "refs": ["T1"]}
    engine = FakeEngine(plan_data)

    def open_plugin():
        return create_psychology_plugin(
            engine,
            state_path=path,
            message_factory=HostMessage,
            is_failure_notice=lambda text: text == "Delivery failed.",
        )

    plugin = open_plugin()
    try:
        snapshot = plugin.store.read(user, "Persona")
        plan = asyncio.run(plugin.reasoner.plan(
            messages=[turn], memory=SimpleNamespace(raw_result={}, context=""), persona="Persona",
        ))
        assert isinstance(engine.calls[0]["messages"][0], HostMessage)
        # Reproduce a delivered failure receipt from an older schema-v1 installation.
        proposal = plan.propose_relationship(
            plugin.store, snapshot, user_text=turn.content, reply_text="Delivery failed.",
        )
        assert proposal["source_refs"] == ["turn:current"]
        assert plugin.store.read(user, "Persona").revision == 0
        plugin.store.commit(proposal, identity=user, user_text=turn.content,
                            reply_text="Delivery failed.", delivery_id="receipt")
    finally:
        plugin.close()

    reopened = open_plugin()
    try:
        snapshot = reopened.store.read(user, "Persona")
        assert snapshot.revision == 1
        assert snapshot.to_prompt()["kind"] == "prior_user_statement"
        assert "Delivery failed." not in snapshot.prompt_addendum()
        assert turn.content in snapshot.prompt_addendum()
        repaired = plan.propose_relationship(
            reopened.store, snapshot, user_text=turn.content, reply_text="Of course.",
        )
        assert repaired["hint"] == "Ask before acting."
        reopened.store.commit(repaired, identity=user, user_text=turn.content,
                              reply_text="Of course.", delivery_id="new-receipt")
        assert plan.propose_relationship(reopened.store, reopened.store.read(user, "Persona"),
                                        user_text=turn.content, reply_text="Of course.") is None
    finally:
        reopened.close()


def test_mixed_graph_recall_respects_the_memory_plugins_rendered_evidence():
    from packages.plugins.psychology.sources import build_packet

    turn = SimpleNamespace(role="user", content="Did I mention the author?", message_id="now")
    memory = SimpleNamespace(
        context="A scoped personal statement and a qualified library excerpt.",
        raw_result={
            "domains": {"library": {"debug": "Unselected private material"}},
            "memories": [{"id": "p1", "memory": "Earlier personal note."}],
        },
    )
    packet, refs, omitted = build_packet([turn], memory)
    assert [source["content"] for source in packet["sources"]] == [turn.content, memory.context]
    assert "Unselected private material" not in repr(packet)
    assert refs["M1"] == "memory:retrieved-context" and omitted == 0

    memory.context = "a" * 8_001
    packet, refs, omitted = build_packet([turn], memory)
    assert refs["M1"] == "memory:p1" and omitted == 1
    assert "Unselected private material" not in repr(packet)
