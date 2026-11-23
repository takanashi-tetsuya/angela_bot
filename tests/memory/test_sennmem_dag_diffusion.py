"""Finite DAG activation, specificity, provenance and interruption contracts."""

from dataclasses import replace
import json
import math
from types import SimpleNamespace

import pytest

from packages.plugins.memory.src.sennmem.dag_diffusion import spread_activation_dag
from packages.plugins.memory.src.sennmem.execution import ExecutionStopped
from packages.plugins.memory.src.sennmem.graph_cache import CachedStore, build_graph
from packages.plugins.memory.src.sennmem.store import MemoryStore
from packages.plugins.memory.src.sennmem.types import Association, Concept, Episode


def graph(concepts, episodes, edges):
    concept_rows = [Concept(key, key) for key in concepts]
    episode_rows = [Episode(key, "summary " + key, source="source:" + key) for key in episodes]
    association_rows = [Association(*edge[:3], weight=edge[3], confidence=edge[4] if len(edge) > 4 else 1.)
                        for edge in edges]
    return SimpleNamespace(concepts=lambda: concept_rows, episodes=lambda: episode_rows,
                           associations=lambda: association_rows)


def node(result, key):
    return next(row for row in result["nodes"] if row["key"] == key)


def chain(length, weight=1.):
    concepts = [f"c{i:04d}" for i in range(length + 1)]
    episodes = [f"e{i:04d}" for i in range(length)]
    edges = []
    for i, episode in enumerate(episodes):
        edges.extend([(f"a{i}", concepts[i], episode, weight),
                      (f"b{i}", concepts[i + 1], episode, weight)])
    return graph(concepts, episodes, edges)


def group(score, targets):
    return {"score": score, "targets": targets, "full_target_count": len(set(targets))}


def test_unlimited_chain_exceeds_old_four_hops_and_thousand_expansions():
    result = spread_activation_dag(chain(600), {"concept:c0000": 1}, damping=1,
                                   normalize_degree=False)
    assert result["status"] == "complete" and result["complete"]
    assert result["expansions"] == 1200
    assert result["settled_states"] == 1201
    assert len(result["nodes"]) == 1201
    tail = result["parents"]["concept:c0000"]["concept:c0600"]
    assert tail["hop"] == 1200
    assert node(result, "concept:c0600")["activation"] == 1
    assert result["remaining_frontier"] == result["remaining_origins"] == 0
    assert all(result["settings"][key] is None for key in ("max_hops", "max_expansions", "min_activation"))
    assert all("paths" not in row for row in result["nodes"])
    assert all("path" not in row for row in result["trace"])


def test_unit_cycles_settle_once_deterministically_with_acyclic_parent_order():
    store = graph(["a", "b"], ["x", "y"],
                  [("ax", "a", "x", 1), ("ay", "a", "y", 1),
                   ("bx", "b", "x", 1), ("by", "b", "y", 1)])
    result = spread_activation_dag(store, {"concept:a": .3}, damping=1, normalize_degree=False)
    shuffled = SimpleNamespace(concepts=lambda: store.concepts()[::-1],
                               episodes=lambda: store.episodes()[::-1],
                               associations=lambda: store.associations()[::-1])
    assert spread_activation_dag(shuffled, {"concept:a": .3}, damping=1,
                                  normalize_degree=False) == result
    assert result["settled_states"] == 4 and result["expansions"] == 3
    parents = result["parents"]["concept:a"]
    assert parents["concept:b"]["parent"] == "episode:x"
    for row in parents.values():
        if row["parent"]:
            assert parents[row["parent"]]["settle_order"] < row["settle_order"]
    # Common absolute score scale cancels in a normalized origin average.
    assert all(row["activation"] == pytest.approx(1) for row in result["nodes"])
    assert result["settings"]["dag_scope"].startswith("per_origin")


def test_multiple_targets_of_one_owner_share_injection_and_never_accumulate():
    store = graph(["a", "b"], ["x"], [("ax", "a", "x", 1), ("bx", "b", "x", 1)])
    seeds = {"concept:a": .6, "concept:b": .6}
    groups = {"owner": group(.6, ["concept:a", "concept:b", "concept:a"])}
    result = spread_activation_dag(store, seeds, seed_groups=groups, damping=1)
    assert node(result, "episode:x")["activation"] == pytest.approx(.5)
    assert node(result, "episode:x")["contributions"]["owner"]["log_support"] == pytest.approx(math.log(.3))
    assert result["score_denominator"] == .6
    ablation = spread_activation_dag(store, seeds, seed_groups=groups, damping=1,
                                     normalize_injection=False)
    assert node(ablation, "episode:x")["activation"] == pytest.approx(1)
    assert groups["owner"]["targets"] == ["concept:a", "concept:b", "concept:a"]


def test_origin_weighted_average_counts_score_once_not_squared_or_noisy_or():
    store = graph(["a", "b"], ["x"], [("ax", "a", "x", .2), ("bx", "b", "x", .8)])
    result = spread_activation_dag(store, {"concept:a": 1, "concept:b": .5}, damping=1)
    target = node(result, "episode:x")
    assert target["activation"] == pytest.approx((1 * .2 + .5 * .8) / 1.5)
    assert sum(row["contribution"] for row in target["contributions"].values()) == pytest.approx(.4)


def test_many_origins_cannot_saturate_identical_support():
    names = [str(i) for i in range(100)]
    store = graph(names, ["x"], [("a" + key, key, "x", .2) for key in names])
    result = spread_activation_dag(store, {"concept:" + key: 1 for key in names}, damping=1)
    assert node(result, "episode:x")["activation"] == pytest.approx(.2)


def test_strongest_long_path_replaces_weaker_direct_edge_without_path_enumeration():
    store = graph(["root", "bridge"], ["middle", "goal"],
                  [("direct", "root", "goal", .5), ("first", "root", "middle", .8),
                   ("second", "bridge", "middle", .8), ("third", "bridge", "goal", .8)])
    result = spread_activation_dag(store, {"concept:root": 1}, damping=1, normalize_degree=False)
    assert node(result, "episode:goal")["activation"] == pytest.approx(.8 ** 3)
    assert result["parents"]["concept:root"]["episode:goal"]["association_id"] == "third"
    assert result["parents"]["concept:root"]["episode:goal"]["hop"] == 3
    assert result["expansions"] == 3 and len(result["trace"]) == 3


def test_concept_degree_downweights_hubs_without_penalizing_episode_length():
    episodes = ["wide" + str(i) for i in range(10)]
    store = graph(["hub", "small", "detail"], [*episodes, "precise"],
                  [("wide" + str(i), "hub", episode, 1) for i, episode in enumerate(episodes)]
                  + [("precise", "small", "precise", 1), ("detail", "detail", "precise", 1)])
    result = spread_activation_dag(store, {"concept:hub": 1, "concept:small": 1}, damping=1)
    assert node(result, "episode:wide0")["activation"] == pytest.approx(.05)
    assert node(result, "episode:precise")["activation"] == pytest.approx(.5)
    assert node(result, "concept:detail")["activation"] == pytest.approx(.5)
    assert result["settings"]["degree_normalization"] == "concept_outdegree"
    unnormalized = spread_activation_dag(store, {"concept:hub": 1, "concept:small": 1},
                                          damping=1, normalize_degree=False)
    assert node(unnormalized, "episode:wide0")["activation"] == pytest.approx(.5)


def test_parallel_edges_use_maximum_positive_conductance_and_one_neighbor():
    base = graph(["a"], ["x", "y"], [("ax", "a", "x", .8, .5), ("ay", "a", "y", .5)])
    parallel = graph(["a"], ["x", "y"], [("ax", "a", "x", .8, .5), ("ay", "a", "y", .5),
                                            ("z_duplicate", "a", "x", .4), ("weak", "a", "x", .1),
                                            ("zero", "a", "x", 0)])
    left = spread_activation_dag(base, {"concept:a": 1}, damping=1)
    right = spread_activation_dag(parallel, {"concept:a": 1}, damping=1)
    assert [(row["key"], row["activation"]) for row in left["nodes"]] == [
        (row["key"], row["activation"]) for row in right["nodes"]]
    assert node(right, "episode:x")["activation"] == pytest.approx(.2)
    assert right["parents"]["concept:a"]["episode:x"]["association_id"] == "ax"
    assert right["graph"]["positive_neighbor_pairs"] == 2


def test_query_exit_splits_positive_neighbors_by_tied_midrank_only_on_concept_exits():
    store = graph(["hub"], ["x", "y", "z", "zero"], [
        ("x-high", "hub", "x", 1), ("x-low", "hub", "x", .6),
        ("y", "hub", "y", .5), ("z", "hub", "z", 1), ("inert", "hub", "zero", 0)])
    relevance = {"x": -1., "y": 2., "z": 2., "zero": 9.}
    query = spread_activation_dag(store, {"concept:hub": 1}, damping=1, episode_relevance=relevance)
    native = spread_activation_dag(store, {"concept:hub": 1}, damping=1)
    assert query["settings"]["degree_normalization"] == "query_exit"
    assert {r["key"] for r in query["nodes"]} == {r["key"] for r in native["nodes"]}
    # Positive exits have ranks 1.5, 1.5, 3. The inert fourth neighbor has no share.
    tied_share = 1/6 + .5 * (2/3) / (5/3)
    lower_share = 1/6 + .5 * (1/3) / (5/3)
    assert node(query, "episode:y")["activation"] == pytest.approx(.5 * tied_share)
    assert node(query, "episode:z")["activation"] == pytest.approx(tied_share)
    assert node(query, "episode:x")["activation"] == pytest.approx(lower_share)
    reverse = spread_activation_dag(store, {"episode:y": 1}, damping=1, episode_relevance=relevance)
    assert node(reverse, "concept:hub")["activation"] == pytest.approx(.5)
    assert query["parents"]["concept:hub"]["episode:x"]["association_id"] == "x-high"


@pytest.mark.parametrize("relevance", [
    {}, {"x": 0, "extra": 0}, {"episode:x": 0}, {"x": False},
    {"x": "1"}, {"x": math.nan}, {"x": math.inf}, ["x"],
])
def test_query_exit_requires_complete_finite_raw_episode_scores(relevance):
    with pytest.raises(ValueError, match="episode_relevance"):
        spread_activation_dag(graph([], ["x"], []), {}, episode_relevance=relevance)


def test_query_exit_requires_degree_normalization():
    with pytest.raises(ValueError, match="requires normalize_degree=True"):
        spread_activation_dag(graph([], [], []), {}, normalize_degree=False, episode_relevance={})


def test_query_exit_cancellation_during_score_validation_leaves_graph_incomplete():
    class ObservedScores(dict):
        reads = 0

        def __getitem__(self, key):
            self.reads += 1
            return super().__getitem__(key)

    scores = ObservedScores({str(i): i for i in range(300)})
    result = spread_activation_dag(graph([], list(scores), []), {}, episode_relevance=scores,
                                   checkpoint=lambda: scores.reads < 1)
    assert 0 < scores.reads <= 128
    assert not result["graph_complete"] and result["interrupted_phase"] == "graph_build"
    assert result["remaining_frontier"] is None


def test_log_space_preserves_underflowed_nodes_and_ranking():
    result = spread_activation_dag(chain(600, .5), {"concept:c0000": 1}, damping=1,
                                   normalize_degree=False)
    tail = node(result, "concept:c0600")
    earlier = node(result, "episode:e0599")
    assert tail["activation"] == earlier["activation"] == 0.
    assert tail["reachable"] and tail["log_activation"] < earlier["log_activation"]
    assert result["nodes"].index(earlier) < result["nodes"].index(tail)
    assert result["underflowed_activation_nodes"] > 0
    assert len(result["nodes"]) == 1201
    json.dumps(result, allow_nan=False)


def test_positive_edge_factors_that_underflow_when_multiplied_still_propagate():
    store = graph(["a", "b"], ["x"],
                  [("ax", "a", "x", 1e-250, 1e-250), ("bx", "b", "x", 1e-250, 1e-250)])
    result = spread_activation_dag(store, {"concept:a": 1e-300}, damping=1e-200)
    assert len(result["nodes"]) == 3 and result["status"] == "complete"
    assert node(result, "concept:b")["log_activation"] == pytest.approx(2 * (-700 * math.log(10)))
    assert node(result, "episode:x")["activation"] == 0.
    assert result["graph"]["zero_conductance_associations"] == 0


def test_zero_seed_conductance_damping_and_empty_origins():
    store = graph(["a", "b"], ["x"], [("ax", "a", "x", 0), ("bx", "b", "x", 1)])
    zero = spread_activation_dag(store, {"concept:a": 0})
    assert zero["nodes"] == [] and zero["status"] == "complete"
    assert spread_activation_dag(store, {"concept:a": 1})["expansions"] == 0
    disabled = spread_activation_dag(store, {"concept:b": 1}, damping=0)
    assert [row["key"] for row in disabled["nodes"]] == ["concept:b"]
    empty = spread_activation_dag(store, {}, seed_groups={"empty": group(1, [])})
    assert empty["nodes"] == [] and empty["score_denominator"] == 0
    mixed = spread_activation_dag(store, {"concept:b": 1}, damping=0,
                                  seed_groups={"empty": group(1, []), "full": group(1, ["concept:b"])})
    assert mixed["score_denominator"] == 1
    assert node(mixed, "concept:b")["activation"] == 1


@pytest.mark.parametrize("groups", [
    [], {"": group(1, ["concept:a"])}, {"g": {"score": 1, "targets": ["concept:a"]}},
    {"g": {"score": 1, "targets": ["concept:a"], "full_target_count": 2}},
    {"g": {"score": 1, "targets": ["concept:a"], "full_target_count": True}},
    {"g": {"score": 1, "targets": "concept:a", "full_target_count": 1}},
    {"g": group(.5, ["concept:a"])}, {"g": group(True, ["concept:a"])},
    {"g": group(float("nan"), ["concept:a"])}, {"g": group(1, ["concept:b"])},
])
def test_invalid_seed_groups_fail_closed(groups):
    with pytest.raises(ValueError):
        spread_activation_dag(graph(["a"], [], []), {"concept:a": 1}, seed_groups=groups)


@pytest.mark.parametrize("seeds", [[], {"bad": 1}, {"concept:": 1}, {"concept:missing": 1},
                                    {"episode:a": 1}, {"concept:a": True}, {"concept:a": float("inf")}])
def test_invalid_seeds_fail_closed(seeds):
    with pytest.raises(ValueError):
        spread_activation_dag(graph(["a"], [], []), seeds)


def test_graph_validation_including_cached_graph_and_duplicates():
    store = graph(["a"], ["x"], [("edge", "a", "x", 1)])
    invalid = replace(store.associations()[0], concept_id="missing")
    with pytest.raises(ValueError, match="missing Concept"):
        spread_activation_dag(SimpleNamespace(concepts=store.concepts, episodes=store.episodes,
                                             associations=lambda: [invalid]), {})
    duplicate = SimpleNamespace(concepts=lambda: store.concepts() * 2, episodes=store.episodes,
                                associations=store.associations)
    with pytest.raises(ValueError, match="distinct stable IDs"):
        spread_activation_dag(duplicate, {})
    malformed = SimpleNamespace(**vars(store.associations()[0]))
    malformed.weight = float("nan")
    cached = SimpleNamespace(diffusion_graph=SimpleNamespace(concepts={"concept:a": store.concepts()[0]},
                           episodes={"episode:x": store.episodes()[0]}, associations={"edge": malformed}))
    with pytest.raises(ValueError, match="association weight"):
        spread_activation_dag(cached, {})


def test_cached_and_live_store_agree_and_are_readonly():
    with MemoryStore(":memory:") as store:
        store.put_concept(Concept("a:1", "A"))
        store.put_episode(Episode("x:1", "X", source="source:X"))
        store.put_association(Association("edge:1", "a:1", "x:1", weight=.8, confidence=.5,
                                          relation="belief", status="belief", source="source:edge"))
        before = store.export_document()
        result = spread_activation_dag(store, {"concept:a:1": 1})
        cached = CachedStore(store, build_graph(store))
        assert spread_activation_dag(cached, {"concept:a:1": 1}) == result
        query = spread_activation_dag(store, {"concept:a:1": 1}, episode_relevance={"x:1": -.1})
        assert spread_activation_dag(cached, {"concept:a:1": 1}, episode_relevance={"x:1": -.1}) == query
        assert query["nodes"] == result["nodes"]  # A singleton exit has its full share.
        assert store.export_document() == before
        assert result["trace"][0]["association_source"] == "source:edge"
        assert result["episodes"][0]["summary"] == "X"
        assert result["episodes"][0]["source"] == "source:X"


def test_checkpoint_cancels_during_graph_build_with_unknown_frontier():
    calls = 0
    def checkpoint():
        nonlocal calls
        calls += 1
        return calls < 2
    result = spread_activation_dag(chain(600), {"concept:c0000": 1}, checkpoint=checkpoint)
    assert result["status"] == "interrupted" and not result["complete"]
    assert result["stop_reason"] == "checkpoint_cancelled"
    assert result["interrupted_phase"] == "graph_build"
    assert not result["graph_complete"] and result["remaining_frontier"] is None
    assert result["nodes"] == []


def test_checkpoint_cancels_propagation_and_never_claims_completion():
    # Graph has 1201 nodes +1200 associations; callback at step128 multiples
    # and phase boundaries. Allow graph loading, then interrupt traversal.
    calls = 0
    def checkpoint():
        nonlocal calls
        calls += 1
        return calls < 24
    result = spread_activation_dag(chain(600), {"concept:c0000": 1}, checkpoint=checkpoint)
    assert result["graph_complete"]
    assert result["interrupted_phase"] == "propagation"
    assert result["status"] == "interrupted" and result["remaining_origins"] == 1
    assert 0 < result["settled_states"] < 1201


def test_checkpoint_cancels_output_materialization_and_exceptions_propagate():
    # Damping zero makes all 400 distinct origin targets settle without edges.
    # A callback observing the stack would couple to implementation; instead
    # first measure a deterministic completed call, then cancel final callback.
    store = graph([str(i) for i in range(400)], [], [])
    seeds = {"concept:" + str(i): 1 for i in range(400)}
    groups = {"all": group(1, list(seeds))}
    total = 0
    def count():
        nonlocal total
        total += 1
    spread_activation_dag(store, seeds, seed_groups=groups, damping=0, checkpoint=count)
    calls = 0
    def cancel_last():
        nonlocal calls
        calls += 1
        return calls < total - 1
    result = spread_activation_dag(store, seeds, seed_groups=groups, damping=0, checkpoint=cancel_last)
    assert result["status"] == "interrupted" and result["interrupted_phase"] == "finalization"
    def raises():
        raise ExecutionStopped("cancelled")
    with pytest.raises(ExecutionStopped, match="cancelled"):
        spread_activation_dag(store, seeds, checkpoint=raises)


@pytest.mark.parametrize("kwargs", [{"damping": -1}, {"damping": True}, {"normalize_degree": 1},
                                     {"normalize_injection": 0}, {"checkpoint": 3}])
def test_invalid_settings_fail_closed(kwargs):
    with pytest.raises(ValueError):
        spread_activation_dag(graph([], [], []), {}, **kwargs)
