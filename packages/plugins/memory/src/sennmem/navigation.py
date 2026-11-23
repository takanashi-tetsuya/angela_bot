"""Read-only L1 walk candidates, separate from persisted semantic assertions.

A semantic edge keeps its original endpoints when walked in either direction.
A structural binding exposes an accepted relation's participant definition; it
is neither one of the six semantic edge types nor a new stored assertion.
"""

from dataclasses import asdict, dataclass
from hashlib import sha256
import json

from .types import ExplorationEdge


@dataclass(frozen=True)
class NavigationCandidate:
    # Semantic IDs retain the native ID for existing policy compatibility.
    # Binding IDs are query-independent opaque walk selectors, never DB IDs.
    id: str
    source_id: str
    target_id: str
    kind: str
    walk_direction: str
    edge: ExplorationEdge | None = None
    owner_id: str | None = None
    participant_id: str | None = None
    role: str | None = None
    structure_direction: str | None = None

    @property
    def relation(self):
        return self.edge.relation if self.edge is not None else None

    @property
    def weight(self):
        return self.edge.weight if self.edge is not None else 1.

    @property
    def confidence(self):
        return self.edge.confidence if self.edge is not None else 1.

    @property
    def edge_id(self):
        return self.edge.id if self.edge is not None else None

    def to_dict(self):
        """Describe both walk endpoints and unchanged semantic endpoints."""
        return {"id": self.id, "kind": self.kind,
                "source_id": self.source_id, "target_id": self.target_id,
                "walk_direction": self.walk_direction,
                "edge_id": self.edge_id, "relation": self.relation,
                "semantic_source_id": self.edge.source_id if self.edge is not None else None,
                "semantic_target_id": self.edge.target_id if self.edge is not None else None,
                "owner_id": self.owner_id, "participant_id": self.participant_id,
                "role": self.role, "structure_direction": self.structure_direction,
                "weight": self.weight, "confidence": self.confidence}

    def neighbor_record(self, nodes):
        return {"navigation": self.to_dict(),
                "edge": asdict(self.edge) if self.edge is not None else None,
                "node": asdict(nodes[self.target_id])}


def semantic_candidate(edge, current_id):
    """Adapt native edges for direct policy callers without swapping meaning."""
    if isinstance(edge, NavigationCandidate):
        if edge.source_id != current_id:
            raise ValueError("Navigation candidate does not start at the current node")
        return edge
    if not isinstance(edge, ExplorationEdge):
        raise ValueError("Navigation requires native exploration edges or walk candidates")
    if edge.source_id == current_id:
        target, direction = edge.target_id, "forward"
    elif edge.target_id == current_id:
        target, direction = edge.source_id, "reverse"
    else:
        raise ValueError("Exploration edge is not incident to the current node")
    return NavigationCandidate(edge.id, current_id, target, "semantic_edge", direction, edge=edge)


def build_navigation(nodes, edges):
    """Build complete incident semantic walks and bidirectional role bindings.

    Only L1 records are read. The supplied nodes are committed snapshot nodes,
    so drafts and unreviewed proposals cannot enter through this function.
    """
    nodes = dict(nodes) if isinstance(nodes, dict) else {node.id: node for node in nodes}
    edges = list(edges)
    outgoing = {identifier: [] for identifier in nodes}
    reserved = {edge.id for edge in edges}
    for edge in edges:
        if edge.source_id not in nodes or edge.target_id not in nodes:
            raise ValueError("Navigation edge has an absent L1 endpoint")
        if edge.weight * edge.confidence <= 0:
            continue
        outgoing[edge.source_id].append(semantic_candidate(edge, edge.source_id))
        if edge.target_id != edge.source_id:
            outgoing[edge.target_id].append(semantic_candidate(edge, edge.target_id))
    for owner in nodes.values():
        structure = owner.structure
        if structure is None:
            continue
        for participant in structure["participants"]:
            target, role = participant["node_id"], participant["role"]
            if target not in nodes:
                raise ValueError("Structural binding has an absent L1 participant")
            identity = json.dumps([owner.id, target, role], ensure_ascii=False, separators=(",", ":"))
            digest = sha256(identity.encode("utf-8")).hexdigest()
            for source, destination, direction in (
                    (owner.id, target, "owner_to_participant"),
                    (target, owner.id, "participant_to_owner")):
                identifier = f"navigation:binding:{digest}:{direction}"
                # A user's arbitrary native ID must never be mistaken for a
                # structural selector, even if it uses our reserved-looking prefix.
                while identifier in reserved:
                    identifier += ":binding"
                reserved.add(identifier)
                outgoing[source].append(NavigationCandidate(
                    identifier, source, destination, "structural_binding", direction,
                    owner_id=owner.id, participant_id=target, role=role,
                    structure_direction=structure["direction"]))
    return outgoing
