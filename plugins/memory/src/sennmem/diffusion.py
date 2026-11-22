"""Read-only activation spreading over Concept--Episode memberships.

This module implements bounded search directly; it has no dependency on a
reference project's retrieval engine. Associations are traversable in either
direction as membership navigation. A traversal never asserts an inverse fact.
All activation, decay, and frontier state belongs to one request.
"""

from __future__ import annotations

from dataclasses import dataclass
import heapq
import math
from numbers import Real
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .store import MemoryStore


@dataclass(frozen=True)
class _Support:
    activation: float
    path: tuple[str, ...]


@dataclass(frozen=True)
class _Step:
    root: str
    source: str
    target: str
    association_id: str
    activation: float
    source_activation: float
    path: tuple[str, ...]
    visited: frozenset[str]


def _unit(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, Real):
        raise ValueError(f"{name} must be a finite number in [0, 1]")
    value = float(value)
    if not math.isfinite(value) or not 0 <= value <= 1:
        raise ValueError(f"{name} must be a finite number in [0, 1]")
    return value


def _count(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{name} must be a nonnegative integer")
    return value


def _key(kind: str, identifier: Any) -> str:
    if not isinstance(identifier, str) or not identifier:
        raise ValueError("Memory IDs must be nonempty strings")
    return f"{kind}:{identifier}"


def _combined(supports: dict[str, _Support]) -> float:
    values = [supports[root].activation for root in sorted(supports)]
    if any(value == 1 for value in values):
        return 1.0
    return -math.expm1(math.fsum(math.log1p(-value) for value in values))


def spread_activation(
    store: MemoryStore,
    seeds: dict[str, float],
    *,
    damping: float = .85,
    max_hops: int = 4,
    min_activation: float = .001,
    max_expansions: int = 1000,
) -> dict[str, Any]:
    """Retrieve a finite activation-ranked membership neighborhood.

    Seed keys are ``concept:<stable ID>`` or ``episode:<stable ID>``. IDs may
    themselves contain colons. Each seed contributes only its strongest simple
    path to a node; contributions of distinct seeds combine by noisy-OR. This
    activation is a scheduling heuristic, not factual confidence or proof of
    independent evidence. Zero-valued seeds are disabled.

    One expansion consumes one eligible, positive, above-threshold membership
    traversal from the shared priority frontier. Cycles are rejected before
    enqueueing. All simple-path states within ``max_hops`` remain eligible, so
    a weaker short path is not discarded merely because a stronger long path
    reached the same node. Search may stop incomplete at ``max_expansions``.
    Completion means only that the requested bounded frontier was exhausted.

    Store rows and durable weights are never modified. A store-like immutable
    view may supply request-specific association weights for learned routing.
    """
    damping = _unit(damping, "damping")
    min_activation = _unit(min_activation, "min_activation")
    max_hops = _count(max_hops, "max_hops")
    max_expansions = _count(max_expansions, "max_expansions")
    if not isinstance(seeds, dict):
        raise ValueError("seeds must map typed node keys to activation values")

    cached = getattr(store, 'diffusion_graph', None)
    concepts = cached.concepts if cached is not None else {_key("concept", concept.id): concept for concept in store.concepts()}
    episodes = cached.episodes if cached is not None else {_key("episode", episode.id): episode for episode in store.episodes()}
    nodes = {**concepts, **episodes}
    associations: dict[str, Any] = cached.associations if cached is not None else {}
    adjacency = cached.adjacency if cached is not None else {key: [] for key in nodes}
    for association in (() if cached is not None else store.associations()):
        identifier = association.id
        if not isinstance(identifier, str) or not identifier or identifier in associations:
            raise ValueError("Associations require distinct nonempty stable IDs")
        concept = _key("concept", association.concept_id)
        episode = _key("episode", association.episode_id)
        if concept not in concepts or episode not in episodes:
            raise ValueError(f"Association {identifier} references a missing Concept or Episode")
        _unit(association.weight, "association weight")
        _unit(association.confidence, "association confidence")
        associations[identifier] = association
        adjacency[concept].append((episode, identifier))
        adjacency[episode].append((concept, identifier))
    if cached is None:
        for neighbors in adjacency.values():
            neighbors.sort()

    clean_seeds: dict[str, float] = {}
    for key, value in seeds.items():
        if not isinstance(key, str) or ":" not in key:
            raise ValueError("Seed keys must be concept:<id> or episode:<id>")
        kind, identifier = key.split(":", 1)
        if kind not in {"concept", "episode"} or not identifier or key not in nodes:
            raise ValueError(f"Seed does not reference an existing typed memory node: {key}")
        clean_seeds[key] = _unit(value, "seed activation")

    supports: dict[str, dict[str, _Support]] = {}
    frontier: list[tuple[float, int, str, tuple[str, ...], int, _Step]] = []
    # The visited set is part of the state: paths with different legal future
    # extensions cannot overwrite each other. Equal-state inferior paths can.
    state_best: dict[tuple[str, str, frozenset[str]], _Support] = {}
    pruned = {"cycles": 0, "below_threshold": 0, "zero_conductance": 0, "dominated_state": 0}
    sequence = 0

    def enqueue(root: str, source: str, value: float, path: tuple[str, ...], visited: frozenset[str]) -> None:
        nonlocal sequence
        if len(path) >= max_hops or value < min_activation or value <= 0:
            return
        for target, association_id in adjacency[source]:
            if target in visited:
                pruned["cycles"] += 1
                continue
            association = associations[association_id]
            candidate = value * float(association.weight) * float(association.confidence) * damping
            if candidate <= 0:
                pruned["zero_conductance"] += 1
                continue
            if candidate < min_activation:
                pruned["below_threshold"] += 1
                continue
            new_path = (*path, association_id)
            new_visited = visited | {target}
            state = (root, target, new_visited)
            previous = state_best.get(state)
            if previous is not None and (previous.activation > candidate or (
                previous.activation == candidate and previous.path <= new_path
            )):
                pruned["dominated_state"] += 1
                continue
            state_best[state] = _Support(candidate, new_path)
            sequence += 1
            step = _Step(root, source, target, association_id, candidate, value, new_path, new_visited)
            heapq.heappush(frontier, (-candidate, len(new_path), root, new_path, sequence, step))

    for root, activation in sorted(clean_seeds.items()):
        if activation > 0:
            supports.setdefault(root, {})[root] = _Support(activation, ())
            enqueue(root, root, activation, (), frozenset({root}))

    trace = []
    expansions = 0
    while frontier and expansions < max_expansions:
        *_, step = heapq.heappop(frontier)
        state = (step.root, step.target, step.visited)
        if state_best[state] != _Support(step.activation, step.path):
            continue
        expansions += 1
        previous = supports.setdefault(step.target, {}).get(step.root)
        improved = previous is None or step.activation > previous.activation or (
            step.activation == previous.activation and (len(step.path), step.path) < (len(previous.path), previous.path)
        )
        if improved:
            supports[step.target][step.root] = _Support(step.activation, step.path)
        association = associations[step.association_id]
        trace.append({
            "root": step.root, "from": step.source, "to": step.target,
            "association_id": step.association_id, "relation": association.relation,
            "association_source": association.source, "association_status": association.status,
            "navigation": "concept_episode_membership",
            "source_activation": step.source_activation,
            "weight": float(association.weight), "confidence": float(association.confidence),
            "damping": damping, "activation": step.activation,
            "hop": len(step.path), "path": list(step.path), "improved_root_support": improved,
        })
        enqueue(step.root, step.target, step.activation, step.path, step.visited)

    # Discard stale queue entries when deciding whether the budget interrupted
    # any real work. They do not consume expansions or become memory results.
    remaining = sum(state_best[(step.root, step.target, step.visited)] == _Support(step.activation, step.path)
                    for *_, step in frontier)
    result_nodes = []
    for key, per_root in supports.items():
        kind, identifier = key.split(":", 1)
        result_nodes.append({
            "key": key, "kind": kind, "id": identifier,
            "activation": _combined(per_root),
            "contributions": {root: support.activation for root, support in sorted(per_root.items())},
            "paths": {root: list(support.path) for root, support in sorted(per_root.items())},
        })
    result_nodes.sort(key=lambda item: (-item["activation"], item["key"]))
    result_episodes = [{**node, "summary": episodes[node["key"]].summary,
                        "source": episodes[node["key"]].source}
                       for node in result_nodes if node["kind"] == "episode"]
    return {
        "nodes": result_nodes, "episodes": result_episodes, "expansions": expansions,
        "status": "budget_exhausted" if remaining else "complete",
        "remaining_frontier": remaining, "trace": trace, "pruned": pruned,
        "seeds": dict(sorted(clean_seeds.items())),
        "settings": {"damping": damping, "max_hops": max_hops,
                     "min_activation": min_activation, "max_expansions": max_expansions},
        "conductance_definition": "weight * confidence * damping",
        "interpretation": "Request-local membership navigation; activation is not a new factual relation, inverse fact, or evidence confidence.",
    }
