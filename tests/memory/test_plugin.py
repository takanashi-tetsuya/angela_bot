import asyncio
from functools import wraps
from uuid import uuid4

import pytest

from packages.protocol.contracts.identity import PlatformIdentity
from packages.protocol.contracts.memory import MemoryRoute
from packages.plugins.memory import create_memory_backend
from packages.plugins.memory.src.sennmem.cli import main
from packages.plugins.memory.src.sennmem.store import MemoryStore

pytestmark = pytest.mark.usefixtures("bge_m3")


def async_test(function):
    @wraps(function)
    def run(*args, **kwargs):
        return asyncio.run(function(*args, **kwargs))
    return run


def test_native_six_array_roundtrip(tmp_path):
    from pathlib import Path
    import json
    fixture = Path(__file__).resolve().parents[2] / "packages/plugins/memory/examples/two_layer_memory.json"
    db = tmp_path / "memory.sqlite"
    target = tmp_path / "result.json"
    main(["import", "--db", str(db), "--input", str(fixture)])
    main(["query", "--db", str(db), "--question", "領取樣本的是誰？", "--intent", "Who",
          "--max-expansions", "2", "--max-branches", "7", "--output", str(target)])
    report = json.loads(target.read_text())
    assert report["seed_selection"]["selection"] == "pq16"
    assert report["hardlinks"] and report["episodes"]
    update = tmp_path / "update.json"
    main(["apply-index", "--db", str(db), "--input", str(target), "--output", str(update)])
    assert not any(json.loads(update.read_text())["applied"].values())
    with MemoryStore(db) as store:
        assert set(store.statistics()) == {"index_nodes", "exploration_edges", "hardlinks",
                                           "episodes", "associations", "concepts"}


@async_test
async def test_graph_dialog_is_audience_bound_and_keeps_erasure(tmp_path, monkeypatch):
    monkeypatch.setenv("SENNMEM_MEMORY_MODE", "baseline")
    person = PlatformIdentity("matrix", "reader")
    route = MemoryRoute(True, False, False, "private")
    memory = create_memory_backend(tmp_path)
    await memory.initialize()
    try:
        delivery_id = uuid4().hex
        for _ in range(2):
            await memory.commit_delivered_exchange(person, "請叫我小禾。", "好。",
                recorded_at="2026-10-04T07:30:00+09:00", session_id="room-a", delivery_id=delivery_id)
        hit = await memory.recall(person, "我的稱呼是什麼？", route, session_id="room-a")
        assert hit.raw_result["current_address"]["value"] == "小禾"
        assert hit.raw_result["graph"]["hardlinks"] > 0
        assert hit.raw_result["graph"]["l2_episodes"] == 1
        assert not (await memory.recall(person, "我的稱呼是什麼？", route, session_id="room-b")).context
        source = hit.raw_result["current_address"]["source_id"]
        assert memory.forget_source(person, "room-a", source)
        assert not (await memory.recall(person, "我的稱呼是什麼？", route, session_id="room-a")).context
    finally:
        await memory.close()


@async_test
async def test_named_knowledge_graph_returns_only_authorized_evidence(tmp_path, monkeypatch):
    from pathlib import Path
    fixture = Path(__file__).resolve().parents[2] / "packages/plugins/memory/examples/two_layer_memory.json"
    db = tmp_path / "stories.sqlite"
    main(["import", "--db", str(db), "--input", str(fixture)])
    registry = tmp_path / "domains.toml"
    registry.write_text("""version = 1
[storage]
user_database_dir = "users"
common_database_path = "public.sqlite"
[[knowledge_base]]
id = "stories"
path = "stories.sqlite"
readers = ["console:reader"]
""")
    monkeypatch.setenv("SENNMEM_DOMAINS_CONFIG", str(registry))
    monkeypatch.setenv("SENNMEM_MEMORY_MODE", "baseline")
    memory = create_memory_backend(tmp_path)
    await memory.initialize()
    route = MemoryRoute(False, False, True, "knowledge")
    try:
        with pytest.raises(PermissionError):
            await memory.recall(PlatformIdentity("console", "outsider"), "採集", route,
                                knowledge_bases=("stories",))
        person = PlatformIdentity("console", "reader")
        hit = await memory.recall(person, "領取樣本的是誰？", route, knowledge_bases=("stories",))
        assert not hit.error
        graph = hit.raw_result["domains"]["knowledge:stories"]
        assert graph["evidence"] and hit.domains == ("knowledge:stories",)
        stats = await memory.stats(person)
        assert stats["sennmem-dialog"]["document_libraries"][0]["episodes"] > 0
    finally:
        await memory.close()


@async_test
async def test_private_pq_entry_changes_which_episode_is_ranked_first(tmp_path, monkeypatch):
    from packages.protocol.contracts.delivery import exchange_turn_id
    from packages.plugins.memory.src.sennmem.dialog_graph import _id

    monkeypatch.setenv("SENNMEM_MEMORY_MODE", "baseline")
    person = PlatformIdentity("matrix", "reader")
    memory = create_memory_backend(tmp_path)
    await memory.initialize()
    route = MemoryRoute(True, False, False, "private")
    try:
        topics = {}
        for topic in ("astronomy telescope", "pottery wheel"):
            delivery = uuid4().hex
            await memory.commit_delivered_exchange(person, f"I like {topic}.", "OK.",
                delivery_id=delivery, session_id="room", recorded_at="2026-10-01T11:00:00+09:00")
            topics[topic] = exchange_turn_id(delivery, "user")
        for topic, source_id in topics.items():
            result = await memory.recall(person, f"Tell me about my {topic} project.", route, session_id="room")
            assert result.raw_result["graph"]["first_seed"] == "index-" + _id("topic", topic)
            assert result.raw_result["events"][0]["id"] == source_id
        # No text or typed claims may escape when the graph supplies no entry.
        monkeypatch.setattr("packages.plugins.memory.src.sennmem.pq16.select_seeds", lambda *a, **kw: {})
        empty = await memory.recall(person, "What do I like?", route, session_id="room")
        assert not empty.context and not empty.raw_result["claims"]
    finally:
        await memory.close()


def test_scope_restricts_pq_entry_and_diffusion(tmp_path):
    from packages.plugins.memory.src.sennmem.application import MemoryApplication
    from packages.plugins.memory.src.sennmem.contracts import RecallRequest
    from packages.plugins.memory.src.sennmem.types import Episode, HardLink, IndexNode

    path = tmp_path / "scoped.sqlite"
    with MemoryStore(path) as store:
        for scope, label in (("allowed", "astronomy telescope"), ("restricted", "pottery wheel")):
            store.put_index_node(IndexNode(scope, label, "thing", scope=scope))
            store.put_episode(Episode(scope, "Evidence for " + label))
            store.put_hardlink(HardLink("link-" + scope, scope, "episode", scope))
    app = MemoryApplication(path)
    try:
        full = app.recall(RecallRequest("pottery wheel"), exploration_options={"seed_budget": 1})
        assert list(full.trace["seeds"]) == ["restricted"]
        limited = app.recall(RecallRequest("pottery wheel", allowed_scopes=("allowed",)))
        assert list(limited.trace["seeds"]) == ["allowed"]
        assert {row["episode_id"] for row in limited.evidence} == {"allowed"}
        empty = app.recall(RecallRequest("pottery wheel", allowed_scopes=()))
        assert not empty.trace["seeds"] and not empty.evidence
    finally:
        app.close()
