"""The explicit records of the two-layer memory described in the local ODTs.

The first layer holds an abstract exploration index. The second holds concrete
concepts and episode summaries, joined by weighted associations. Source text
is optional provenance on an episode, not a separately searchable third layer.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import math
from numbers import Real


EXPLORATION_RELATIONS = ("equivalent", "opposite", "Who", "When", "Why", "Where")
INDEX_KINDS = ("action", "person", "thing", "relation", "meta_relation", "explanation_pattern")
STRUCTURED_INDEX_KINDS = ("relation", "meta_relation")
RECORD_STATUSES = ("asserted", "belief", "inferred")
_STRUCTURE_PREFIX = "sennmem:index-structure:v1\n"


def _index_structure(description):
    """Decode the optional structure without changing the native v1 columns."""
    if not description.startswith(_STRUCTURE_PREFIX):
        return None
    try:
        value = json.loads(description[len(_STRUCTURE_PREFIX):])
    except (ValueError, TypeError) as error:
        raise ValueError("Malformed abstract-node structure") from error
    if (not isinstance(value, dict)
            or set(value) != {"version", "direction", "participants", "description"}
            or type(value["version"]) is not int or value["version"] != 1):
        raise ValueError("Abstract-node structure needs its version-1 fields")
    if value["direction"] not in ("directed", "undirected"):
        raise ValueError("Abstract-node structure direction must be directed or undirected")
    _text(value["description"], "abstract structure description", required=False)
    participants = value["participants"]
    if not isinstance(participants, list) or len(participants) < 2:
        raise ValueError("Abstract-node structure requires at least two participants")
    identities = []
    for item in participants:
        if not isinstance(item, dict) or set(item) != {"node_id", "role"}:
            raise ValueError("Every abstract participant needs exactly node_id and role")
        _text(item["node_id"], "abstract participant node_id")
        _text(item["role"], "abstract participant role")
        identities.append((item["node_id"], item["role"]))
    if len(identities) != len(set(identities)):
        raise ValueError("Abstract-node structure repeats a participant and role")
    return value


def _text(value: str, field: str, *, required: bool = True) -> None:
    if not isinstance(value, str) or (required and not value.strip()):
        suffix = "nonempty text" if required else "text"
        raise ValueError(f"{field} must be {suffix}")


def _unit(value: float, field: str) -> None:
    if isinstance(value, bool) or not isinstance(value, Real) or not math.isfinite(value) or not 0 <= value <= 1:
        raise ValueError(f"{field} must be finite and between 0 and 1")


@dataclass(frozen=True)
class IndexNode:
    id: str
    label: str
    kind: str
    description: str = ""
    scope: str = ""
    source: str = "manual"

    def __post_init__(self) -> None:
        _text(self.id, "IndexNode.id")
        _text(self.label, "IndexNode.label")
        if self.kind not in INDEX_KINDS:
            raise ValueError(f"IndexNode.kind must be one of {INDEX_KINDS}")
        _text(self.description, "IndexNode.description", required=False)
        _text(self.scope, "IndexNode.scope", required=False)
        _text(self.source, "IndexNode.source")
        structure = self.structure
        if self.kind in STRUCTURED_INDEX_KINDS and structure is None:
            raise ValueError("Relation and meta_relation nodes require explicit structure")
        if structure is not None and self.kind not in STRUCTURED_INDEX_KINDS:
            raise ValueError("Only relation and meta_relation nodes may carry abstract structure")

    @property
    def structure(self):
        """A fresh decoded structure, or None for ordinary abstract nodes.

        Participants retain their given order and explicit roles. Directed
        structures distinguish that ordering; undirected structures do not.
        Their meaning is the node's label and the participant roles, never an
        inferred concrete fact. Encoding in description preserves the six
        native columns and old version-1 snapshots unchanged.
        """
        return _index_structure(self.description)

    @classmethod
    def structured(cls, id, label, kind, *, participants, direction="directed",
                   description="", scope="", source="manual"):
        value = {"version": 1, "direction": direction, "participants": participants,
                 "description": description}
        try:
            encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
        except (TypeError, ValueError) as error:
            raise ValueError("Abstract-node structure must be serializable finite JSON") from error
        return cls(id, label, kind, _STRUCTURE_PREFIX + encoded, scope, source)


@dataclass(frozen=True)
class ExplorationEdge:
    id: str
    source_id: str
    target_id: str
    relation: str
    weight: float = 1.0
    confidence: float = 1.0
    source: str = "manual"
    status: str = "asserted"

    def __post_init__(self) -> None:
        for field in ("id", "source_id", "target_id", "source"):
            _text(getattr(self, field), f"ExplorationEdge.{field}")
        if self.relation not in EXPLORATION_RELATIONS:
            raise ValueError(f"ExplorationEdge.relation must be one of {EXPLORATION_RELATIONS}")
        _unit(self.weight, "ExplorationEdge.weight")
        _unit(self.confidence, "ExplorationEdge.confidence")
        if self.status not in RECORD_STATUSES:
            raise ValueError(f"ExplorationEdge.status must be one of {RECORD_STATUSES}")


@dataclass(frozen=True)
class Concept:
    id: str
    name: str
    description: str = ""
    source: str = "manual"

    def __post_init__(self) -> None:
        _text(self.id, "Concept.id")
        _text(self.name, "Concept.name")
        _text(self.description, "Concept.description", required=False)
        _text(self.source, "Concept.source")


@dataclass(frozen=True)
class Episode:
    id: str
    summary: str
    source: str = "manual"
    source_text: str = ""
    sentence_count: int = 0

    def __post_init__(self) -> None:
        _text(self.id, "Episode.id")
        _text(self.summary, "Episode.summary")
        _text(self.source, "Episode.source")
        _text(self.source_text, "Episode.source_text", required=False)
        if isinstance(self.sentence_count, bool) or not isinstance(self.sentence_count, int) or self.sentence_count < 0:
            raise ValueError("Episode.sentence_count must be a nonnegative integer")


@dataclass(frozen=True)
class Association:
    id: str
    concept_id: str
    episode_id: str
    weight: float = 1.0
    confidence: float = 1.0
    relation: str = "involves"
    source: str = "manual"
    status: str = "asserted"

    def __post_init__(self) -> None:
        for field in ("id", "concept_id", "episode_id", "relation", "source"):
            _text(getattr(self, field), f"Association.{field}")
        _unit(self.weight, "Association.weight")
        _unit(self.confidence, "Association.confidence")
        if self.status not in RECORD_STATUSES:
            raise ValueError(f"Association.status must be one of {RECORD_STATUSES}")


@dataclass(frozen=True)
class HardLink:
    id: str
    abstract_id: str
    target_kind: str
    target_id: str

    def __post_init__(self) -> None:
        for field in ("id", "abstract_id", "target_id"):
            _text(getattr(self, field), f"HardLink.{field}")
        if self.target_kind not in ("concept", "episode"):
            raise ValueError("HardLink.target_kind must be concept or episode")
