"""Unbounded, read-only strongest-path activation on a finite L2 graph.

Each origin owns a multi-source shortest-path tree. Its settled parent pointers
are acyclic even when the stored membership graph, or the union of trees, has
cycles. Parallel memberships cannot add activation. Scores stay in log space
through propagation and ranking; a floating-point zero is not a reachability
cutoff. The resulting score is a navigation heuristic, not evidence confidence.
"""

from __future__ import annotations

import heapq
import math
from collections import Counter
from collections.abc import Mapping
from numbers import Real
from typing import Any, Callable


ALGORITHM = "origin-strongest-path-dag-v1"
_CHECKPOINT_INTERVAL = 128


def _unit(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, Real):
        raise ValueError(f"{name} must be a finite number in [0, 1]")
    value = float(value)
    if not math.isfinite(value) or not 0 <= value <= 1:
        raise ValueError(f"{name} must be a finite number in [0, 1]")
    return value


def _key(kind: str, identifier: Any) -> str:
    if not isinstance(identifier, str) or not identifier:
        raise ValueError("Memory IDs must be nonempty strings")
    return f"{kind}:{identifier}"


def _typed_key(key: Any) -> str:
    if not isinstance(key, str) or ":" not in key:
        raise ValueError("Seed keys must be concept:<id> or episode:<id>")
    kind, identifier = key.split(":", 1)
    if kind not in {"concept", "episode"} or not identifier:
        raise ValueError("Seed keys must be concept:<id> or episode:<id>")
    return key


def _logadd(left: float, right: float) -> float:
    if left == -math.inf:
        return right
    high, low = max(left, right), min(left, right)
    return high + math.log1p(math.exp(low - high))


class _Cancelled(Exception):
    pass


class _Checkpoints:
    def __init__(self, callback: Callable[[], Any] | None):
        self.callback = callback
        self.steps = 0

    def tick(self, *, force: bool = False) -> None:
        self.steps += 1
        if self.callback is not None and (force or self.steps % _CHECKPOINT_INTERVAL == 0):
            if self.callback() is False:
                raise _Cancelled


def _query_exit_costs(concepts, episodes, adjacency, episode_relevance, guard):
    """One request-local exit penalty per positive Concept → Episode neighbor."""
    if len(episode_relevance) != len(episodes):
        raise ValueError("episode_relevance must cover exactly the raw Episode IDs")
    scores = {}
    for key, episode in episodes.items():
        guard.tick()
        if episode.id not in episode_relevance:
            raise ValueError("episode_relevance must cover exactly the raw Episode IDs")
        value = episode_relevance[episode.id]
        if isinstance(value, bool) or not isinstance(value, Real):
            raise ValueError("episode_relevance scores must be finite numbers")
        try:
            score = float(value)
        except OverflowError as exc:
            raise ValueError("episode_relevance scores must be finite numbers") from exc
        if not math.isfinite(score):
            raise ValueError("episode_relevance scores must be finite numbers")
        scores[key] = score

    costs = {}
    for concept in concepts:
        guard.tick()
        neighbors = adjacency[concept]
        degree = len(neighbors)
        if degree < 2:
            continue  # Uniform and query-aware exits are identical here.
        counts = Counter()
        for target in neighbors:
            guard.tick()
            counts[scores[target]] += 1
        midranks = {}
        previous = 0
        for score in sorted(counts, reverse=True):
            guard.tick()
            midranks[score] = previous + (counts[score] + 1) / 2
            previous += counts[score]
        normalizer = math.fsum(1. / midranks[scores[target]] for target in neighbors)
        exits = {}
        for target in neighbors:
            guard.tick()
            share = .5 / degree + .5 / (midranks[scores[target]] * normalizer)
            exits[target] = -math.log(share)
        costs[concept] = exits
    return costs


def spread_activation_dag(
    store,
    seeds: dict[str, float],
    *,
    damping: float = .85,
    seed_groups: dict[str, dict[str, Any]] | None = None,
    normalize_degree: bool = True,
    normalize_injection: bool = True,
    checkpoint: Callable[[], Any] | None = None,
    episode_relevance: Mapping[str, float] | None = None,
) -> dict[str, Any]:
    """Exhaust every positively reachable node, once per positive origin.

    ``seed_groups`` maps owner IDs to exactly ``score``, ``targets`` and
    ``full_target_count``. Targets are typed L2 keys. Duplicate target entries
    are harmless; the declared count must equal the distinct target count.
    Reconstructing max owner score per target must exactly reproduce ``seeds``.
    Without groups, each seed is a separate origin.
    Empty groups inject nothing and are excluded from the score denominator.

    Group score is divided among its distinct targets. The strongest resulting
    support per origin is retained, then summed across origins and divided by
    the sum of positive origin scores. Thus score is used once, not squared;
    an origin's multiple targets cannot amplify it through convergent paths.
    Absolute common score scale cancels in this weighted average. Setting
    ``normalize_injection=False`` disables only the target-count divisor.

    Positive parallel associations collapse to maximum weight * confidence.
    Concept outgoing conductance is divided by its distinct positive Episode
    neighbor count when ``normalize_degree`` is true. Episode outgoing edges
    are not divided by episode length. No hop, activation or expansion cutoff
    exists. Damping zero disables traversal but retains positive seed targets.

    Optional `episode_relevance` maps every raw Episode ID to a finite score.
    With degree normalization enabled, each Concept allocates half of its exit
    share uniformly and half by normalized reciprocal relevance rank among its
    own distinct positive Episode neighbors. Equal scores receive their mean
    rank. Episode → Concept traversal and stored associations stay unchanged.

    Checkpoint callbacks run at bounded work intervals including graph loading.
    False returns an explicitly incomplete result; exceptions propagate (e.g.
    RequestExecution's ExecutionStopped). Interrupted scores are lower bounds
    from settled origins only and must not be reported as complete retrieval.
    """
    damping = _unit(damping, "damping")
    if type(normalize_degree) is not bool or type(normalize_injection) is not bool:
        raise ValueError("normalization switches must be booleans")
    if episode_relevance is not None:
        if not normalize_degree:
            raise ValueError("episode_relevance requires normalize_degree=True")
        if not isinstance(episode_relevance, Mapping):
            raise ValueError("episode_relevance must map raw Episode IDs to finite scores")
    if checkpoint is not None and not callable(checkpoint):
        raise ValueError("checkpoint must be callable or None")
    if not isinstance(seeds, dict):
        raise ValueError("seeds must map typed node keys to activation values")
    clean_seeds = {_typed_key(key): _unit(score, "seed activation") for key, score in seeds.items()}
    groups = {}
    if seed_groups is None:
        groups = {key: {"score": score, "targets": [key], "full_target_count": 1}
                  for key, score in clean_seeds.items()}
    else:
        if not isinstance(seed_groups, dict):
            raise ValueError("seed_groups must map owner IDs to group records")
        reconstructed = {}
        for owner, group in seed_groups.items():
            if not isinstance(owner, str) or not owner:
                raise ValueError("seed group owner must be a nonempty string")
            if not isinstance(group, dict) or set(group) != {"score", "targets", "full_target_count"}:
                raise ValueError("seed group requires score, targets and full_target_count")
            score = _unit(group["score"], "seed group score")
            if not isinstance(group["targets"], list):
                raise ValueError("seed group targets must be a list")
            targets = sorted({_typed_key(key) for key in group["targets"]})
            count = group["full_target_count"]
            if type(count) is not int or count != len(targets) or count < 0:
                raise ValueError("full_target_count must equal the distinct target count")
            groups[owner] = {"score": score, "targets": targets, "full_target_count": count}
            for key in targets:
                reconstructed[key] = max(reconstructed.get(key, 0.), score)
        if reconstructed != clean_seeds:
            raise ValueError("seed groups must reconstruct seeds by max score per target")

    settings = {
        "damping": damping, "normalize_degree": normalize_degree,
        "degree_normalization": "concept_outdegree" if normalize_degree else "none",
        "degree_definition": "distinct positive Episode neighbors; parallel maximum conductance",
        "normalize_injection": normalize_injection,
        "injection": "group_score / distinct_targets" if normalize_injection else "group_score",
        "aggregation": "sum(strongest_group_support) / sum(positive_group_scores)",
        "empty_group_policy": "no injection; excluded from positive score denominator",
        "path_combination": "maximum per origin; weighted average across origins",
        "cycle_policy": "settle once per origin; parent settle order strictly increases",
        "dag_scope": "per_origin (union may contain cycles)",
        "max_hops": None, "max_expansions": None, "min_activation": None,
        "ranking": "descending log_activation, then typed key",
        "checkpoint_interval_work_units": _CHECKPOINT_INTERVAL,
    }
    if episode_relevance is not None:
        settings["degree_normalization"] = "query_exit"
        settings["concept_exit_policy"] = "half_uniform_half_reciprocal_tied_midrank_v1"
    guard = _Checkpoints(checkpoint)
    concepts, episodes, associations, adjacency = {}, {}, {}, {}
    parents, trace, support_logs = {}, [], {}
    expansions = settled_count = 0
    pending_origins = len([group for group in groups.values() if group["score"] > 0 and group["targets"]])
    frontier = []
    settled = {}
    phase = "graph_build"
    completed_graph = False
    interrupted = False
    positive_scores = [group["score"] for group in groups.values() if group["score"] > 0 and group["targets"]]
    # fsum can still underflow only when every score is zero (excluded above).
    denominator = math.fsum(positive_scores)
    log_denominator = math.log(denominator) if denominator else 0.
    graph_counts = {"nodes": 0, "associations": 0, "positive_neighbor_pairs": 0,
                    "zero_conductance_associations": 0, "parallel_associations": 0}
    source_guard = getattr(store, "assert_unchanged", None)
    if callable(source_guard):
        source_guard()
    try:
        guard.tick(force=True)
        cached = getattr(store, "diffusion_graph", None)
        for kind, target in (("concept", concepts), ("episode", episodes)):
            rows = (getattr(cached, kind + "s").values() if cached is not None
                    else getattr(store, kind + "s")())
            for row in rows:
                key = _key(kind, row.id)
                if key in target:
                    raise ValueError("Memory nodes require distinct stable IDs within each kind")
                target[key] = row
                adjacency[key] = {}
                graph_counts["nodes"] += 1
                guard.tick()
        for key in clean_seeds:
            if key not in adjacency:
                raise ValueError(f"Seed does not reference an existing typed memory node: {key}")
        rows = cached.associations.values() if cached is not None else store.associations()
        for row in rows:
            identifier = row.id
            if not isinstance(identifier, str) or not identifier or identifier in associations:
                raise ValueError("Associations require distinct nonempty stable IDs")
            concept, episode = _key("concept", row.concept_id), _key("episode", row.episode_id)
            if concept not in concepts or episode not in episodes:
                raise ValueError(f"Association {identifier} references a missing Concept or Episode")
            weight = _unit(row.weight, "association weight")
            confidence = _unit(row.confidence, "association confidence")
            associations[identifier] = row
            graph_counts["associations"] += 1
            if weight == 0 or confidence == 0:
                graph_counts["zero_conductance_associations"] += 1
            else:
                # Sum logs instead of multiplying: positive subnormal factors
                # must not become an artificial zero-conductance edge.
                log_weight = math.log(weight) + math.log(confidence)
                previous = adjacency[concept].get(episode)
                if previous is not None:
                    graph_counts["parallel_associations"] += 1
                else:
                    graph_counts["positive_neighbor_pairs"] += 1
                if previous is None or (-log_weight, identifier) < (-previous[0], previous[1]):
                    adjacency[concept][episode] = (log_weight, identifier)
                    adjacency[episode][concept] = (log_weight, identifier)
            guard.tick()
        exit_costs = (_query_exit_costs(concepts, episodes, adjacency, episode_relevance, guard)
                      if episode_relevance is not None else {})
        completed_graph = True
        phase = "propagation"
        guard.tick(force=True)
        log_damping = math.log(damping) if damping else None
        for owner, group in sorted(groups.items()):
            if group["score"] == 0 or not group["targets"]:
                continue
            injection_log = math.log(group["score"])
            if normalize_injection:
                injection_log -= math.log(group["full_target_count"])
            # Heap ties prefer fewer hops, then node, parent and Association ID.
            # No full paths are copied or compared.
            best = {key: (-injection_log, 0, "", "") for key in group["targets"]}
            frontier = [(cost, hop, key, parent, edge)
                        for key, (cost, hop, parent, edge) in best.items()]
            heapq.heapify(frontier)
            settled = {}
            parents[owner] = settled
            while frontier:
                guard.tick()
                cost, hop, key, parent, edge = heapq.heappop(frontier)
                if key in settled or best.get(key) != (cost, hop, parent, edge):
                    continue
                order = len(settled)
                log_support = -cost
                settled[key] = {"parent": parent or None, "association_id": edge or None,
                                "settle_order": order, "hop": hop, "log_support": log_support}
                support_logs.setdefault(key, {})[owner] = log_support
                settled_count += 1
                if parent:
                    expansions += 1
                    row = associations[edge]
                    trace.append({"origin": owner, "from": parent, "to": key,
                                  "association_id": edge, "settle_order": order, "hop": hop,
                                  "log_support": log_support,
                                  "relation": row.relation, "association_source": row.source,
                                  "association_status": row.status,
                                  "navigation": "concept_episode_membership"})
                if log_damping is None:
                    continue
                degree_log = (math.log(len(adjacency[key]))
                              if normalize_degree and key in concepts and adjacency[key] else 0.)
                query_costs = exit_costs.get(key)
                for target, (log_weight, identifier) in sorted(adjacency[key].items()):
                    guard.tick()
                    if target in settled:
                        continue
                    penalty = query_costs[target] if query_costs is not None else degree_log
                    candidate = (cost - log_damping - log_weight + penalty,
                                 hop + 1, key, identifier)
                    if target not in best or candidate < best[target]:
                        best[target] = candidate
                        heapq.heappush(frontier, (candidate[0], candidate[1], target,
                                                  candidate[2], candidate[3]))
            pending_origins -= 1
            guard.tick(force=True)
    except _Cancelled:
        interrupted = True

    # A cancelled propagation may still have many settled states. Materialize
    # only until the callback next says stop; never continue expensive output
    # work after cancellation. Raised callback exceptions remain transparent.
    result_nodes = []
    underflow_count = 0
    try:
        if not interrupted:
            phase = "finalization"
            guard.tick(force=True)
        for key, per_origin in support_logs.items():
            combined = -math.inf
            contributions = {}
            for owner, log_support in sorted(per_origin.items()):
                combined = _logadd(combined, log_support)
                contributions[owner] = {"log_support": log_support,
                                        "log_contribution": log_support - log_denominator,
                                        "contribution": math.exp(log_support - log_denominator)}
                guard.tick()
            log_activation = min(0., combined - log_denominator)
            activation = math.exp(log_activation)
            underflow_count += activation == 0.
            kind, identifier = key.split(":", 1)
            result_nodes.append({"key": key, "kind": kind, "id": identifier,
                                 "activation": activation, "log_activation": log_activation,
                                 "reachable": True, "contributions": contributions})
            guard.tick()
    except _Cancelled:
        interrupted = True
    result_nodes.sort(key=lambda node: (-node["log_activation"], node["key"]))
    result_episodes = []
    try:
        for node in result_nodes:
            if node["kind"] == "episode":
                result_episodes.append({**node, "summary": episodes[node["key"]].summary,
                                        "source": episodes[node["key"]].source})
            guard.tick()
    except _Cancelled:
        interrupted = True
    if callable(source_guard):
        source_guard()
    # Graph cancellation cannot establish how large the frontier would be.
    remaining = (sum(key not in settled and best.get(key) == (cost, hop, parent, edge)
                     for cost, hop, key, parent, edge in frontier)
                 if interrupted and completed_graph and frontier else 0)
    return {
        "algorithm": ALGORITHM, "nodes": result_nodes, "episodes": result_episodes,
        "seeds": dict(sorted(clean_seeds.items())), "seed_groups": dict(sorted(groups.items())),
        "parents": parents, "trace": trace, "expansions": expansions,
        "settled_states": settled_count, "status": "interrupted" if interrupted else "complete",
        "complete": not interrupted, "stop_reason": "checkpoint_cancelled" if interrupted else None,
        "remaining_frontier": remaining if completed_graph else None,
        "remaining_frontier_definition": "queued unsettled states only; excludes unscanned edges and unstarted origins",
        "remaining_origins": pending_origins, "interrupted_phase": phase if interrupted else None,
        "graph_complete": completed_graph, "graph": graph_counts, "settings": settings,
        "underflowed_activation_nodes": underflow_count,
        "score_denominator": denominator,
        "interpretation": "Request-local strongest membership paths; activation is not a factual relation or evidence confidence. Incomplete scores are lower bounds.",
    }
