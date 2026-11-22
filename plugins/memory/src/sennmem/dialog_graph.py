"""Bounded, audience-local native graph projection for conversational recall.

The durable source is DialogMemory. Project only authorized, still-present turns
into a transient native store so an erasure cannot leave an orphan graph copy.
Explicit date/actor constraints and exact originals take precedence over expansion.
"""
from __future__ import annotations

from hashlib import sha256
import json
import re

from .dialog_recall import _DATE, rank_events
from .exploration import MemoryEngine
from .store import MemoryStore
from .types import Association, Concept, Episode, ExplorationEdge, HardLink, IndexNode


_EXPLORE = re.compile(r"相關|相关|關聯|关联|回顧|回顾|還有|还有|還記得|还记得|再多說|"
                      r"\b(?:related|connections?|anything else|what else|tell me more|recap)\b", re.I)
_REPORTED = re.compile(r"[「『“\"]|轉述|转述|[她他][說说]|假[設设如]|如果|我(?:朋友|同事|[爸媽妈哥姐弟妹])|"
                       r"\b(?:said|says|quoted?|according to|imagine|suppose|if)\b", re.I)
_SELF_REPORT = re.compile(r"^(?:(?:昨天|今天|上[周週])?我(?![的們们])|(?:yesterday[, ]+|today[, ]+)?I\b)", re.I)


def _attribution(event):
    if _REPORTED.search(event.text):
        return None
    if event.subject:
        return event.subject
    return event.speaker if _SELF_REPORT.search(event.text.strip()) else None


def dialog_controller(command=None):
    """Optional model to follow exploration edges after PQ16 selects L1 entries."""
    if command is None:
        return None
    from .controller import build_controller
    from .policies import JSONCommandModel

    argv = json.loads(command) if isinstance(command, str) else command
    if not isinstance(argv, list) or not argv or not all(isinstance(a, str) and a for a in argv):
        raise ValueError("Expected a nonempty JSON argv for dialog exploration")

    return build_controller(JSONCommandModel(argv, timeout=30), concurrency=1)


def _id(*parts):
    return sha256(json.dumps(parts, ensure_ascii=False).encode()).hexdigest()


def _project(store, rows):
    """Index speaker attribution, declared topic, and calendar day as navigation cues."""
    nodes = set()
    for row in rows:
        store.put_episode(Episode(row.source_id, row.text, source=row.source_id, source_text=row.text))
        labels = [("person", row.speaker, "reported_by"), ("thing", row.topic, "topic")]
        if row.event_on:
            labels.append(("thing", str(row.event_on), "event_date"))
        cue_ids = {}
        for kind, label, relation in labels:
            if not label:
                continue
            concept = _id(relation, label)
            node = "index-" + concept
            cue_ids[relation] = node
            if node not in nodes:
                store.put_concept(Concept(concept, label, source="dialog-source"))
                store.put_index_node(IndexNode(node, label, kind, description=relation, source="dialog-source"))
                store.put_hardlink(HardLink("link-" + concept, node, "concept", concept))
                nodes.add(node)
            store.put_association(Association(_id(row.source_id, concept), concept, row.source_id,
                                              relation=relation, source=row.source_id))
        topic = cue_ids.get("topic")
        if topic:
            for relation, neighbor in (("Who", "reported_by"), ("When", "event_date")):
                target = cue_ids.get(neighbor)
                if target:
                    store.put_exploration_edge(ExplorationEdge(_id(topic, target, relation), topic, target,
                                                               relation, source="dialog-index"))


def dialog_graph_sources(question, reports, *, controller=None):
    """Resolve source IDs through L1 cues, hardlinks and L2 Concept–Episode associations.

    Reports are already scoped to one authenticated audience, speaker and time.
    PQ16 ranks the projected speaker, topic and date entries. Temporal, revision
    and quotation rules narrow the resulting graph evidence
    afterwards. Rebuilding within the read snapshot makes erasure immediately visible.
    """
    if not reports:
        return [], {}, {"l1_entries": 0, "hardlinks": 0, "l2_episodes": 0, "first_seed": None}
    with MemoryStore(":memory:") as graph:
        _project(graph, reports)
        options = dict(top_k=len(reports), max_branches=12, max_expansions=12)
        if controller is None:
            trace = MemoryEngine(graph).retrieve(question, **options)
        else:
            trace = controller.retrieve(graph, question, **options)
    scores = {item["id"]: item["activation"] for item in trace["episodes"]}
    # Revision and calendar processing expect the original event chronology.
    rows = [event for event in reports if event.source_id in scores]
    return rows, scores, {"l1_entries": len(trace["seeds"]), "hardlinks": len(trace["hardlinks"]),
                          "first_seed": next(iter(trace["seeds"]), None), "l2_episodes": len(scores)}


def recall_dialog_events(question, events, *, source_scores, reference_date=None, limit=8):
    """Rank graph-visible user episodes that satisfy the source and date constraints."""
    dated = bool(_DATE.search(question))
    direct = rank_events(question, events, reference_date=reference_date, limit=len(events),
                         source_roles=("user",))
    if not dated:
        # Stable sorting preserves the lexical/evidence order for equal diffusion scores.
        direct.sort(key=lambda event: -source_scores[event.source_id])
    if dated or not direct or len(direct) >= limit or not _EXPLORE.search(question):
        return direct[:limit]
    # Related originals must share both the attributed actor and the specific topic.
    pairs = {(row.speaker, actor, row.topic) for row in direct if row.topic and (actor := _attribution(row))}
    known = {row.source_id for row in direct}
    related = [row for row in events if row.source_id not in known
               and (row.speaker, _attribution(row), row.topic) in pairs]
    related.sort(key=lambda event: -source_scores[event.source_id])
    return (direct + related)[:limit]
