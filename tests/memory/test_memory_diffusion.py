"""Finite membership navigation, independent roots, and durable preservation."""

from dataclasses import replace
import json
from types import SimpleNamespace

import pytest

from packages.plugins.memory.src.sennmem.diffusion import spread_activation
from packages.plugins.memory.src.sennmem.store import MemoryStore
from packages.plugins.memory.src.sennmem.types import Association, Concept, Episode, HardLink, IndexNode


def populate(store, concepts, episodes, links):
    for identifier in concepts:
        store.put_concept(Concept(identifier, f"name {identifier}"))
    for identifier in episodes:
        store.put_episode(Episode(identifier, f"summary {identifier}", source=f"source:{identifier}", source_text=f"original {identifier}"))
    for identifier, concept, episode, weight in links:
        store.put_association(Association(identifier, concept, episode, weight=weight))


def node(result, key):
    return next(item for item in result["nodes"] if item["key"] == key)


def test_two_hop_decay_preserves_colon_ids_and_original_membership_identity():
    with MemoryStore(":memory:") as store:
        populate(store, ["person:one", "person:two"], ["event:1"],
                 [("membership:1", "person:one", "event:1", .5), ("membership:2", "person:two", "event:1", .5)])
        result = spread_activation(store, {"concept:person:one": 1}, damping=.8, max_hops=2)
        assert result["status"] == "complete" and result["expansions"] == 2
        assert node(result, "episode:event:1")["activation"] == pytest.approx(.4)
        other = node(result, "concept:person:two")
        assert other["id"] == "person:two"
        assert other["activation"] == pytest.approx(.16)
        assert other["paths"] == {"concept:person:one": ["membership:1", "membership:2"]}
        assert result["episodes"][0]["summary"] == "summary event:1"
        assert result["episodes"][0]["source"] == "source:event:1"
        assert [row["association_id"] for row in result["trace"]] == ["membership:1", "membership:2"]
        assert all(row["navigation"] == "concept_episode_membership" for row in result["trace"])
        assert all(row["relation"] == "involves" for row in result["trace"])
        json.dumps(result, allow_nan=False)


def test_distinct_seeds_combine_but_alternative_paths_from_one_seed_do_not():
    with MemoryStore(":memory:") as store:
        populate(store, ["root", "bridge", "other"], ["middle", "target"], [
            ("direct", "root", "target", .5), ("first", "root", "middle", .8),
            ("second", "bridge", "middle", .8), ("third", "bridge", "target", .8),
            ("other_clue", "other", "target", .3)])
        one = spread_activation(store, {"concept:root": 1}, damping=1, max_hops=4)
        target = node(one, "episode:target")
        assert target["activation"] == pytest.approx(.8 ** 3)
        assert target["contributions"] == pytest.approx({"concept:root": .8 ** 3})
        assert target["paths"]["concept:root"] == ["first", "second", "third"]
        both = spread_activation(store, {"concept:root": 1, "concept:other": 1}, damping=1, max_hops=4)
        target = node(both, "episode:target")
        assert target["activation"] == pytest.approx(1 - (1 - .8 ** 3) * (1 - .3))
        assert set(target["contributions"]) == {"concept:root", "concept:other"}


def test_weaker_short_path_remains_available_after_stronger_long_path():
    with MemoryStore(":memory:") as store:
        populate(store, ["root", "remote", "junction"], ["short", "long1", "long2", "goal"], [
            ("short1", "root", "short", .4), ("short2", "junction", "short", .4),
            ("long1", "root", "long1", .9), ("long2", "remote", "long1", .9),
            ("long3", "remote", "long2", .9), ("long4", "junction", "long2", .9),
            ("goal", "junction", "goal", 1)])
        result = spread_activation(store, {"concept:root": 1}, damping=1, max_hops=4)
        assert node(result, "concept:junction")["activation"] == pytest.approx(.9 ** 4)
        target = node(result, "episode:goal")
        assert target["activation"] == pytest.approx(.4 ** 2)
        assert target["paths"]["concept:root"] == ["short1", "short2", "goal"]


def test_unit_weight_cycles_and_parallel_memberships_never_amplify_a_root():
    with MemoryStore(":memory:") as store:
        populate(store, ["a", "b"], ["x", "y"], [
            ("ax", "a", "x", 1), ("ay", "a", "y", 1),
            ("bx", "b", "x", 1), ("by", "b", "y", 1),
            ("parallel", "a", "x", 1)])
        result = spread_activation(store, {"concept:a": .3}, damping=1, max_hops=100)
        assert result["status"] == "complete"
        assert result["expansions"] < 30
        for item in result["nodes"]:
            assert item["activation"] == pytest.approx(.3)
            assert len(item["contributions"]) == 1
            assert len(item["paths"]["concept:a"]) <= 3
        assert result["pruned"]["cycles"] > 0


def test_one_shared_budget_prioritizes_effective_activation_across_seeds():
    with MemoryStore(":memory:") as store:
        populate(store, ["a", "b"], ["low", "high"], [("low", "a", "low", .1), ("high", "b", "high", .9)])
        result = spread_activation(store, {"concept:a": 1, "concept:b": .5}, damping=1, max_expansions=1)
        assert result["status"] == "budget_exhausted"
        assert result["expansions"] == 1 and result["remaining_frontier"] == 1
        assert result["trace"][0]["association_id"] == "high"
        assert [episode["id"] for episode in result["episodes"]] == ["high"]
        assert spread_activation(store, {"concept:a": 1}, max_expansions=0)["status"] == "budget_exhausted"
        zero_hop = spread_activation(store, {"concept:a": 1}, max_hops=0, max_expansions=0)
        assert zero_hop["status"] == "complete" and zero_hop["expansions"] == 0


def test_threshold_decay_and_repeated_search_never_change_or_delete_memory(tmp_path):
    path = tmp_path / "memory.sqlite"
    with MemoryStore(path) as store:
        populate(store, ["a", "b"], ["x"], [("ax", "a", "x", .5), ("bx", "b", "x", .5)])
        store.put_index_node(IndexNode("abstract", "person", "person"))
        store.put_hardlink(HardLink("link", "abstract", "concept", "b"))
        before = store.export_document()
        for _ in range(4):
            result = spread_activation(store, {"concept:a": 1}, damping=.8, min_activation=.5)
            assert result["episodes"] == []
            assert result["pruned"]["below_threshold"] == 1
        assert store.export_document() == before
    with MemoryStore(path) as store:
        assert store.export_document() == before
        assert store.get_episode("x").source_text == "original x"
        assert store.get_concept(store.hardlinks("abstract")[0].target_id).id == "b"
        assert spread_activation(store, {"concept:b": 1}, damping=1)["episodes"][0]["id"] == "x"


def test_confidence_zero_weights_and_provenance_are_preserved():
    with MemoryStore(":memory:") as store:
        populate(store, ["a"], ["x", "blocked"], [("edge", "a", "x", .8), ("blocked", "a", "blocked", 0)])
        store.put_association(Association("edge", "a", "x", weight=.8, confidence=.5,
                                          relation="witness_belief", source="source:test#sentence2", status="belief"))
        before = store.export_document()
        result = spread_activation(store, {"concept:a": 1}, damping=1)
        assert node(result, "episode:x")["activation"] == pytest.approx(.4)
        assert all(episode["id"] != "blocked" for episode in result["episodes"])
        assert result["trace"][0]["relation"] == "witness_belief"
        assert result["trace"][0]["association_source"] == "source:test#sentence2"
        assert result["trace"][0]["association_status"] == "belief"
        assert store.export_document() == before


def test_snapshot_order_is_irrelevant_and_readonly_weight_view_changes_retrieval():
    with MemoryStore(":memory:") as store:
        populate(store, ["a"], ["x", "y"], [("ax", "a", "x", .9), ("ay", "a", "y", .6)])
        baseline = spread_activation(store, {"concept:a": 1}, max_expansions=1)
        shuffled = SimpleNamespace(concepts=lambda: store.concepts()[::-1], episodes=lambda: store.episodes()[::-1], associations=lambda: store.associations()[::-1])
        assert spread_activation(shuffled, {"concept:a": 1}, max_expansions=1) == baseline
        routed = SimpleNamespace(concepts=store.concepts, episodes=store.episodes,
                                 associations=lambda: [replace(edge, weight=.01 if edge.id == "ax" else edge.weight) for edge in store.associations()])
        changed = spread_activation(routed, {"concept:a": 1}, max_expansions=1)
        assert baseline["episodes"][0]["id"] == "x"
        assert changed["episodes"][0]["id"] == "y"
        assert store.associations()[0].weight == .9


@pytest.mark.parametrize("seed", ["bad", "concept:", "concept:missing", "atom:a", "episode:a"])
def test_invalid_or_wrong_type_seed_is_rejected(seed):
    with MemoryStore(":memory:") as store:
        populate(store, ["a"], [], [])
        with pytest.raises(ValueError, match="Seed"):
            spread_activation(store, {seed: 1})


@pytest.mark.parametrize("value", [-.1, 1.1, float("nan"), float("inf"), True, "0.5"])
def test_nonfinite_or_invalid_seed_weights_are_rejected(value):
    with MemoryStore(":memory:") as store:
        populate(store, ["a"], [], [])
        with pytest.raises(ValueError, match="seed activation"):
            spread_activation(store, {"concept:a": value})


def test_empty_disabled_and_isolated_seeds_complete_without_work():
    with MemoryStore(":memory:") as store:
        populate(store, ["a"], [], [])
        assert spread_activation(store, {})["nodes"] == []
        assert spread_activation(store, {"concept:a": 0})["nodes"] == []
        result = spread_activation(store, {"concept:a": 1}, max_expansions=0)
        assert result["status"] == "complete" and result["remaining_frontier"] == 0
        assert result["nodes"][0]["paths"] == {"concept:a": []}
        with pytest.raises(ValueError, match="max_hops"):
            spread_activation(store, {}, max_hops=True)
        with pytest.raises(ValueError, match="max_expansions"):
            spread_activation(store, {}, max_expansions=-1)
        with pytest.raises(ValueError, match="damping"):
            spread_activation(store, {}, damping=float("nan"))
