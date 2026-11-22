"""Create source-bound two-layer memory through an explicit model adapter.

This is Episode summarization and graph construction, not atomic extraction,
embedding, or factual verification. Model-produced links remain inferred.
"""

from __future__ import annotations

from dataclasses import asdict
import hashlib
import json
from typing import Any
from uuid import NAMESPACE_URL, uuid5

from .store import MemoryStore
from .types import (
    Association, Concept, Episode, ExplorationEdge, HardLink, IndexNode,
    EXPLORATION_RELATIONS, INDEX_KINDS, STRUCTURED_INDEX_KINDS, _STRUCTURE_PREFIX,
)


_RECORD_TYPES = {
    "index_nodes": IndexNode,
    "exploration_edges": ExplorationEdge,
    "concepts": Concept,
    "episodes": Episode,
    "associations": Association,
    "hardlinks": HardLink,
}
_CLOSING_QUOTES = frozenset('"\'”’」』）)]}》〉')
_TERMINATORS = frozenset("。！？!?.")


def _empty_document() -> dict[str, Any]:
    return {"format_version": 1, **{name: [] for name in _RECORD_TYPES}}


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def split_episode_sources(text: str, *, sentences_per_episode: int = 10) -> list[dict[str, Any]]:
    """Group heuristic sentences into contiguous, exact original text slices.

    Chinese stops, question/exclamation marks, English sentence-final periods,
    and newlines delimit sentences. Decimal periods are retained. Punctuation
    runs and closing quotes stay with their sentence, as does following white
    space. This deliberately simple heuristic does not resolve abbreviations.
    The final chunk may contain fewer than five sentences; no text is padded
    or paraphrased to satisfy the usual 5--20 sentence Episode range.
    """
    if not isinstance(text, str):
        raise ValueError("text must be a string")
    if isinstance(sentences_per_episode, bool) or not isinstance(sentences_per_episode, int) or not 5 <= sentences_per_episode <= 20:
        raise ValueError("sentences_per_episode must be an integer from 5 to 20")
    spans: list[tuple[int, int]] = []
    start, cursor = 0, 0
    while cursor < len(text):
        character = text[cursor]
        boundary = character in "。！？!?\r\n"
        if character == ".":
            # A period inside a decimal or word is not sentence-final. Treat
            # ellipses as a single boundary, then consume their punctuation run.
            following = text[cursor + 1] if cursor + 1 < len(text) else ""
            boundary = not following or following.isspace() or following in _CLOSING_QUOTES or following == "."
        if not boundary:
            cursor += 1
            continue
        end = cursor + 1
        if character not in "\r\n":
            while end < len(text) and text[end] in _TERMINATORS:
                end += 1
            while end < len(text) and text[end] in _CLOSING_QUOTES:
                end += 1
        while end < len(text) and text[end].isspace():
            end += 1
        if text[start:end].strip():
            spans.append((start, end))
            start = end
        cursor = end
    if text[start:].strip():
        spans.append((start, len(text)))
    elif spans and spans[-1][1] < len(text):
        spans[-1] = (spans[-1][0], len(text))
    chunks = []
    for offset in range(0, len(spans), sentences_per_episode):
        group = spans[offset:offset + sentences_per_episode]
        first, last = group[0][0], group[-1][1]
        chunks.append({"source_text": text[first:last], "sentence_count": len(group), "start": first, "end": last})
    return chunks


def _namespace_document(
    response: Any, *, source: str, text_hash: str, chunk_index: int, chunk: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, dict[str, str]]]:
    expected = {"format_version", *_RECORD_TYPES}
    if not isinstance(response, dict) or set(response) != expected:
        raise ValueError("Model must return exactly format_version and the six two-layer memory arrays")
    if type(response["format_version"]) is not int or response["format_version"] != 1:
        raise ValueError("Model memory format_version must be 1")
    parsed = _empty_document()
    mappings: dict[str, dict[str, str]] = {}
    chunk_hash = _digest(chunk["source_text"])
    for table, record_type in _RECORD_TYPES.items():
        rows = response[table]
        if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
            raise ValueError(f"Model {table} must be an array of objects")
        records, mappings[table] = [], {}
        for row in rows:
            values = dict(row)
            if table != "hardlinks":
                values["source"] = source
            if table == "episodes":
                values.update(source_text=chunk["source_text"], sentence_count=chunk["sentence_count"])
            if table in {"exploration_edges", "associations"}:
                if "confidence" not in row:
                    raise ValueError(f"Model-generated {table} require explicit confidence")
                values["status"] = "inferred"
            try:
                record = record_type(**values)
            except TypeError as error:
                raise ValueError(f"Malformed model {table} record: {error}") from error
            if record.id in mappings[table]:
                raise ValueError(f"Duplicate model IDs in {table}: {record.id}")
            identity = json.dumps(["sennmem-ingestion-v1", source, text_hash, chunk_index, chunk_hash, table, record.id],
                                  ensure_ascii=False, separators=(",", ":"))
            mappings[table][record.id] = str(uuid5(NAMESPACE_URL, identity))
            records.append(asdict(record))
        parsed[table] = records
    if not parsed["episodes"]:
        raise ValueError("Every source chunk must produce at least one Episode")

    def reference(table: str, identifier: str) -> str:
        if identifier not in mappings[table]:
            raise ValueError(f"Model reference must name a local {table} ID: {identifier}")
        return mappings[table][identifier]

    for table in _RECORD_TYPES:
        for row in parsed[table]:
            row["id"] = mappings[table][row["id"]]
            if table == "index_nodes":
                structure = IndexNode(**row).structure
                if structure is not None:
                    node = IndexNode.structured(
                        row["id"], row["label"], row["kind"],
                        participants=[{"node_id": reference("index_nodes", item["node_id"]), "role": item["role"]}
                                      for item in structure["participants"]],
                        direction=structure["direction"], description=structure["description"],
                        scope=row["scope"], source=row["source"])
                    row["description"] = node.description
            elif table == "exploration_edges":
                row["source_id"] = reference("index_nodes", row["source_id"])
                row["target_id"] = reference("index_nodes", row["target_id"])
            elif table == "associations":
                row["concept_id"] = reference("concepts", row["concept_id"])
                row["episode_id"] = reference("episodes", row["episode_id"])
            elif table == "hardlinks":
                row["abstract_id"] = reference("index_nodes", row["abstract_id"])
                target_table = "concepts" if row["target_kind"] == "concept" else "episodes"
                row["target_id"] = reference(target_table, row["target_id"])
    return parsed, mappings


def ingest_text(
    store: MemoryStore, text: str, model: Any, *, source: str = "manual", sentences_per_episode: int = 10,
) -> dict[str, Any]:
    """Build and atomically import unverified, source-bound two-layer memory.

    All model responses are parsed and their chunk-local IDs namespaced before
    one transaction imports anything. References cannot escape their response.
    UUID5 identities are stable for the same source, text, chunking, and local
    model IDs. Different chunks and record kinds never merge by display name.
    The model's summaries and proposed links are not verified against the text.
    """
    if not isinstance(source, str) or not source.strip():
        raise ValueError("source must be nonempty text")
    if not callable(getattr(model, "request", None)):
        raise ValueError("model must expose request(payload) -> memory document")
    chunks = split_episode_sources(text, sentences_per_episode=sentences_per_episode)
    if not chunks:
        raise ValueError("Cannot ingest empty or whitespace-only source text")
    text_hash = _digest(text)
    combined, reports = _empty_document(), []
    for index, chunk in enumerate(chunks):
        response = model.request({
            "task": "build_two_layer_memory", "source": source, "source_text": chunk["source_text"],
            "allowed_index_kinds": list(INDEX_KINDS),
            "allowed_exploration_relations": list(EXPLORATION_RELATIONS),
            "abstract_structure_contract": {
                "required_kinds": list(STRUCTURED_INDEX_KINDS),
                "field": "description", "prefix": _STRUCTURE_PREFIX,
                "payload_schema": {
                    "type": "object", "additionalProperties": False,
                    "required": ["version", "direction", "participants", "description"],
                    "properties": {
                        "version": {"const": 1},
                        "direction": {"enum": ["directed", "undirected"]},
                        "description": {"type": "string"},
                        "participants": {"type": "array", "minItems": 2, "items": {
                            "type": "object", "additionalProperties": False,
                            "required": ["node_id", "role"], "properties": {
                                "node_id": {"type": "string", "minLength": 1},
                                "role": {"type": "string", "minLength": 1}}}},
                    },
                },
                "participant_ids": "Only index_nodes IDs declared in this response",
                "meta_relation_participants": "Only relation or meta_relation nodes",
                "cyclic_structural_references": False,
            },
            "output_contract": _empty_document(),
            "record_fields": {
                "index_nodes": ["id", "label", "kind", "description (optional)", "scope (optional)"],
                "exploration_edges": ["id", "source_id (index node)", "target_id (index node)", "relation", "confidence", "weight (optional)"],
                "concepts": ["id", "name", "description (optional)"],
                "episodes": ["id", "summary"],
                "associations": ["id", "concept_id", "episode_id", "confidence", "relation (optional)", "weight (optional)"],
                "hardlinks": ["id", "abstract_id (index node)", "target_kind (concept or episode)", "target_id"],
            },
            "instruction": "Summarize this source chunk as at least one Episode and construct only the two declared memory layers. "
                           "L1 action labels omit their subject; person labels name people; thing labels name objects or concepts. "
                           "For relation and meta_relation nodes, description must be the exact abstract_structure_contract prefix followed by a JSON object matching its payload_schema. "
                           "Preserve participant roles and ordering, declare direction, and keep structural references acyclic; meta_relation participants must themselves be relations. "
                           "explanation_pattern nodes describe reusable abstract explanatory attributes. "
                           "L1 is a compact abstract index; L2 Concepts are concrete and Associations connect Concepts to Episodes. "
                           "All references must name IDs declared in this same response. Use response-local stable IDs and explicit confidence for every exploration edge and Association. "
                           "Do not add atoms, embeddings, vector stores, extra layers, or unsupported facts. "
                           "Generated summaries and links remain unverified model outputs; the program binds provenance.",
        })
        try:
            document, mapping = _namespace_document(response, source=source, text_hash=text_hash, chunk_index=index, chunk=chunk)
        except ValueError as error:
            raise ValueError(f"Source chunk {index}: {error}") from error
        for table in _RECORD_TYPES:
            combined[table].extend(document[table])
        reports.append({"chunk_index": index, "start": chunk["start"], "end": chunk["end"],
                        "sentence_count": chunk["sentence_count"], "source_text_sha256": _digest(chunk["source_text"]),
                        "episode_ids": [row["id"] for row in document["episodes"]], "id_map": mapping})
    store.import_document(combined)
    return {"status": "imported", "format_version": 1, "source": source, "source_text_sha256": text_hash,
            "sentence_count": sum(chunk["sentence_count"] for chunk in chunks), "chunk_count": len(chunks),
            "records_imported": {table: len(combined[table]) for table in _RECORD_TYPES}, "chunks": reports,
            "model_outputs_verified": False, "generated_link_status": "inferred"}
