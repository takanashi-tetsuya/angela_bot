from copy import deepcopy
from dataclasses import FrozenInstanceError, asdict, replace
import hashlib
import json
import sqlite3

import pytest

from packages.plugins.memory.src.sennmem.store import MemoryStore
from packages.plugins.memory.src.sennmem.types import (
    EXPLORATION_RELATIONS,
    INDEX_KINDS,
    Association,
    Concept,
    Episode,
    ExplorationEdge,
    HardLink,
    IndexNode,
)


def document():
    return {
        "format_version": 1,
        "index_nodes": [
            asdict(IndexNode("i:action", "尋找", "action", scope="story-a")),
            asdict(IndexNode("i:person", "小林", "person", scope="story-a")),
        ],
        "exploration_edges": [asdict(ExplorationEdge("x:who", "i:action", "i:person", "Who", .8, .9, status="belief"))],
        "concepts": [asdict(Concept("c:person", "小林", "第一個故事的人物"))],
        "episodes": [asdict(Episode("e:visit", "小林前往圖書館，尋找一本書。", source="fixture", sentence_count=1))],
        "associations": [asdict(Association("a:visit", "c:person", "e:visit", .7, .6, status="inferred"))],
        "hardlinks": [
            asdict(HardLink("h:person", "i:person", "concept", "c:person")),
            asdict(HardLink("h:visit", "i:action", "episode", "e:visit")),
        ],
    }


def test_persistent_records_rename_keep_hardlinks_and_exact_statuses(tmp_path):
    path = tmp_path / "nested" / "memory.sqlite"
    with MemoryStore(path) as store:
        store.import_document(document())
        old_link = store.hardlinks("i:person")[0]
        store.put_index_node(replace(store.get_index_node("i:person"), label="小林甲"))
        store.put_concept(replace(store.get_concept("c:person"), name="小林甲"))
        store.put_episode(replace(store.get_episode("e:visit"), summary="小林甲到圖書館找書。"))
        assert store.hardlinks("i:person") == [old_link]
        assert store.statistics() == {"index_nodes": 2, "exploration_edges": 1, "concepts": 1, "episodes": 1, "associations": 1, "hardlinks": 2}
        expected = store.export_document()
    with MemoryStore(path) as reopened:
        assert reopened.export_document() == expected
        assert reopened.get_index_node("i:person").label == "小林甲"
        assert reopened.get_concept("c:person").name == "小林甲"
        assert reopened.exploration_edges()[0].status == "belief"
        assert reopened.associations()[0].status == "inferred"
        assert reopened.get_episode("e:visit").sentence_count == 1  # Five-to-twenty is a usual scale, not a validity rule.


def test_same_name_different_scopes_and_ids_are_never_merged():
    with MemoryStore(":memory:") as store:
        store.put_index_node(IndexNode("i:alice:a", "Alice", "person", scope="a"))
        store.put_index_node(IndexNode("i:alice:b", "Alice", "person", scope="b"))
        store.put_concept(Concept("c:alice:a", "Alice"))
        store.put_concept(Concept("c:alice:b", "Alice"))
        store.put_hardlink(HardLink("h:a", "i:alice:a", "concept", "c:alice:a"))
        store.put_hardlink(HardLink("h:b", "i:alice:b", "concept", "c:alice:b"))
        assert [node.scope for node in store.index_nodes()] == ["a", "b"]
        assert len(store.concepts()) == 2
        assert store.hardlinks("i:alice:a")[0].target_id == "c:alice:a"
        assert store.hardlinks("i:alice:b")[0].target_id == "c:alice:b"
        assert store.hardlinks("unknown") == []


@pytest.mark.parametrize("record,method", [
    (ExplorationEdge("bad", "i:action", "missing", "Where"), "put_exploration_edge"),
    (Association("bad", "missing", "e:visit"), "put_association"),
    (Association("bad", "c:person", "missing"), "put_association"),
    (HardLink("bad", "missing", "concept", "c:person"), "put_hardlink"),
    (HardLink("bad", "i:person", "concept", "missing"), "put_hardlink"),
    (HardLink("bad", "i:person", "concept", "e:visit"), "put_hardlink"),
    (HardLink("bad", "i:person", "episode", "c:person"), "put_hardlink"),
])
def test_dangling_or_wrong_type_link_is_rejected_without_mutation(record, method):
    with MemoryStore(":memory:") as store:
        store.import_document(document())
        original = store.export_document()
        with pytest.raises(ValueError):
            getattr(store, method)(record)
        assert store.export_document() == original


def test_import_rolls_back_prior_updates_and_inserts_if_later_reference_is_invalid():
    with MemoryStore(":memory:") as store:
        store.import_document(document())
        original = store.export_document()
        incoming = deepcopy(original)
        incoming["index_nodes"][0]["label"] = "changed but must roll back"
        incoming["concepts"].append(asdict(Concept("c:new", "新概念")))
        incoming["hardlinks"].append(asdict(HardLink("h:broken", "i:action", "episode", "e:absent")))
        with pytest.raises(ValueError, match="target does not exist"):
            store.import_document(incoming)
        assert store.export_document() == original
        with pytest.raises(KeyError):
            store.get_concept("c:new")


def test_hardlink_repoint_and_direct_database_deletion_are_checked(tmp_path):
    path = tmp_path / "memory.sqlite"
    with MemoryStore(path) as store:
        store.import_document(document())
        original = store.hardlinks("i:person")
        with pytest.raises(ValueError):
            store.put_hardlink(HardLink("h:person", "i:person", "episode", "c:person"))
        assert store.hardlinks("i:person") == original
    with sqlite3.connect(path) as connection:
        connection.execute("PRAGMA foreign_keys = ON")
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []
        for statement, parameters in (
            ("DELETE FROM concepts WHERE id = ?", ("c:person",)),
            ("DELETE FROM episodes WHERE id = ?", ("e:visit",)),
            ("DELETE FROM index_nodes WHERE id = ?", ("i:person",)),
            ("UPDATE concepts SET id = ? WHERE id = ?", ("changed", "c:person")),
            ("UPDATE episodes SET id = ? WHERE id = ?", ("changed", "e:visit")),
        ):
            with pytest.raises(sqlite3.IntegrityError):
                connection.execute(statement, parameters)


@pytest.mark.parametrize("field", ["atomic_memories", "atomic_propositions", "embeddings", "vector_index", "layers", "unknown"])
def test_document_rejects_unknown_third_layer_collections(field):
    value = document()
    value[field] = []
    with MemoryStore(":memory:") as store:
        with pytest.raises(ValueError, match="outside the two-layer contract"):
            store.import_document(value)
        assert sum(store.statistics().values()) == 0


def test_import_is_strict_and_roundtrips_all_six_arrays():
    original = document()
    with MemoryStore(":memory:") as first, MemoryStore(":memory:") as second:
        first.import_document(original)
        second.import_document(json.loads(json.dumps(first.export_document(), ensure_ascii=False)))
        assert first.export_document() == second.export_document()
        assert set(first.export_document()) == {"format_version", "index_nodes", "exploration_edges", "concepts", "episodes", "associations", "hardlinks"}
        for altered in (
            {**original, "format_version": True},
            {**original, "format_version": 2},
            {**original, "concepts": {}},
            {**original, "concepts": [original["concepts"][0]] * 2},
            {**original, "index_nodes": [{**original["index_nodes"][0], "vector": [0, 1]}]},
            {key: value for key, value in original.items() if key != "hardlinks"},
        ):
            before = first.export_document()
            with pytest.raises(ValueError):
                first.import_document(altered)
            assert first.export_document() == before


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), -float("inf"), -0.1, 1.1, True, "0.8"])
def test_weights_and_confidence_require_finite_unit_values(bad):
    for record_type, args in (
        (ExplorationEdge, ("x", "source", "target", "Why")),
        (Association, ("a", "concept", "episode")),
    ):
        with pytest.raises(ValueError):
            record_type(*args, weight=bad)
        with pytest.raises(ValueError):
            record_type(*args, confidence=bad)


@pytest.mark.parametrize("factory", [
    lambda: IndexNode("", "label", "action"),
    lambda: IndexNode("id", "  ", "person"),
    lambda: IndexNode("id", "label", "episode"),
    lambda: Concept("id", ""),
    lambda: Episode("id", "\n"),
    lambda: Episode("id", "summary", sentence_count=-1),
    lambda: Episode("id", "summary", sentence_count=True),
    lambda: HardLink("h", "i", "atomic", "a"),
    lambda: ExplorationEdge("x", "i", "j", "causes"),
    lambda: ExplorationEdge("x", "i", "j", "Why", status="fact_proven_by_similarity"),
    lambda: Association("a", "c", "e", relation=""),
])
def test_invalid_contract_records_are_rejected(factory):
    with pytest.raises(ValueError):
        factory()


def test_types_are_frozen_and_constants_match_the_document():
    assert EXPLORATION_RELATIONS == ("equivalent", "opposite", "Who", "When", "Why", "Where")
    assert INDEX_KINDS == ("action", "person", "thing", "relation", "meta_relation", "explanation_pattern")
    with pytest.raises(FrozenInstanceError):
        IndexNode("i", "label", "thing").label = "changed"


def test_missing_ids_and_closed_store_have_explicit_failures():
    store = MemoryStore(":memory:")
    for getter in (store.get_index_node, store.get_concept, store.get_episode):
        with pytest.raises(KeyError):
            getter("missing")
    store.close()
    store.close()
    with pytest.raises(RuntimeError, match="closed"):
        store.statistics()


def test_weight_zero_is_stored_without_deleting_the_memory():
    with MemoryStore(":memory:") as store:
        store.import_document(document())
        store.put_association(replace(store.associations()[0], weight=0))
        assert store.associations()[0].weight == 0
        assert len(store.episodes()) == 1
        assert len(store.hardlinks()) == 2


def test_open_get_list_export_and_close_leave_database_bytes_unchanged(tmp_path):
    path = tmp_path / "memory.sqlite"
    with MemoryStore(path) as store:
        store.import_document(document())
        expected = store.export_document()
    before = path.read_bytes()
    checksum = hashlib.sha256(before).hexdigest()
    for _ in range(2):
        with MemoryStore(path) as store:
            assert store.get_index_node("i:action").label == "尋找"
            assert store.get_concept("c:person").name == "小林"
            assert store.get_episode("e:visit").summary == "小林前往圖書館，尋找一本書。"
            assert len(store.index_nodes()) == 2
            assert len(store.exploration_edges()) == 1
            assert len(store.concepts()) == len(store.episodes()) == len(store.associations()) == 1
            assert len(store.hardlinks()) == 2
            assert store.statistics()["episodes"] == 1
            assert store.export_document() == expected
        assert path.read_bytes() == before
        assert hashlib.sha256(path.read_bytes()).hexdigest() == checksum


@pytest.mark.parametrize("damage", ["missing_table", "missing_column"])
def test_broken_version_one_store_is_rejected_without_repair_or_byte_changes(tmp_path, damage):
    path = tmp_path / "broken.sqlite"
    with MemoryStore(path) as store:
        store.import_document(document())
    with sqlite3.connect(path) as connection:
        if damage == "missing_table":
            connection.execute("DROP TABLE exploration_edges")
        else:
            connection.execute("ALTER TABLE concepts DROP COLUMN description")
    before = path.read_bytes()
    with pytest.raises(ValueError, match="Broken version-1"):
        MemoryStore(path)
    assert path.read_bytes() == before
    with sqlite3.connect(path) as connection:
        if damage == "missing_table":
            assert connection.execute("SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'exploration_edges'").fetchone() is None
        else:
            assert "description" not in {row[1] for row in connection.execute("PRAGMA table_info(concepts)")}


def test_unsupported_version_is_rejected_without_changes(tmp_path):
    path = tmp_path / "future.sqlite"
    with MemoryStore(path):
        pass
    with sqlite3.connect(path) as connection:
        connection.execute("PRAGMA user_version = 2")
    before = path.read_bytes()
    with pytest.raises(ValueError, match="Unsupported two-layer memory schema version: 2"):
        MemoryStore(path)
    assert path.read_bytes() == before


def test_unversioned_database_with_existing_user_table_is_not_adopted_or_modified(tmp_path):
    path = tmp_path / "foreign.sqlite"
    with sqlite3.connect(path) as connection:
        connection.execute("CREATE TABLE external_records(id TEXT PRIMARY KEY)")
        connection.execute("INSERT INTO external_records VALUES ('keep')")
    before = path.read_bytes()
    with pytest.raises(ValueError, match="Unversioned database contains user tables"):
        MemoryStore(path)
    assert path.read_bytes() == before
    with sqlite3.connect(path) as connection:
        tables = connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
        assert tables == [("external_records",)]
        assert connection.execute("SELECT id FROM external_records").fetchall() == [("keep",)]
