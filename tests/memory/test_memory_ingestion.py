"""Exact source slices, inferred graph construction, and atomic ingestion."""

from copy import deepcopy
import json
from uuid import UUID

import pytest

from packages.plugins.memory.src.sennmem.ingestion import ingest_text, split_episode_sources
from packages.plugins.memory.src.sennmem.store import MemoryStore
from packages.plugins.memory.src.sennmem.types import Episode


def document():
    return {
        "format_version": 1,
        "index_nodes": [{"id": "same", "label": "拜訪", "kind": "action", "source": "invented"},
                        {"id": "person", "label": "甲", "kind": "person"}],
        "exploration_edges": [{"id": "edge", "source_id": "same", "target_id": "person", "relation": "Who",
                               "confidence": .6, "source": "invented", "status": "asserted"}],
        "concepts": [{"id": "same", "name": "甲", "source": "invented"}],
        "episodes": [{"id": "same", "summary": "模型提出的摘要，不代表已驗證。", "source": "invented",
                      "source_text": "invented evidence", "sentence_count": 999}],
        "associations": [{"id": "edge", "concept_id": "same", "episode_id": "same", "confidence": .7,
                          "relation": "involves", "source": "invented", "status": "asserted"}],
        "hardlinks": [{"id": "link", "abstract_id": "same", "target_kind": "concept", "target_id": "same"},
                      {"id": "episode_link", "abstract_id": "person", "target_kind": "episode", "target_id": "same"}],
    }


class FakeModel:
    def __init__(self, responses=None):
        self.responses = responses
        self.calls = []

    def request(self, payload):
        self.calls.append(deepcopy(payload))
        if self.responses is None:
            return document()
        response = self.responses[len(self.calls) - 1]
        if isinstance(response, Exception):
            raise response
        return deepcopy(response)


def test_sentence_slices_preserve_every_original_character_and_offsets():
    text = ' \n「第一句。」 第二句？！\nThird sentence has 3.14 units. "Fourth!"\r\n第五句。  第六句沒有標點  '
    chunks = split_episode_sources(text, sentences_per_episode=5)
    assert [chunk["sentence_count"] for chunk in chunks] == [5, 1]
    assert chunks[0]["start"] == 0 and chunks[-1]["end"] == len(text)
    assert chunks[0]["end"] == chunks[1]["start"]
    assert "3.14" in chunks[0]["source_text"]
    assert "".join(chunk["source_text"] for chunk in chunks) == text
    for chunk in chunks:
        assert chunk["source_text"] == text[chunk["start"]:chunk["end"]]


def test_newlines_and_punctuation_runs_do_not_create_empty_sentences():
    assert split_episode_sources(" \r\n\n ") == []
    chunks = split_episode_sources("one\n\n two?!\nthree...\n四。\n五\n六", sentences_per_episode=5)
    assert [chunk["sentence_count"] for chunk in chunks] == [5, 1]
    assert split_episode_sources("One.", sentences_per_episode=20)[0]["sentence_count"] == 1


@pytest.mark.parametrize("size", [0, 4, 21, 5.5, True])
def test_chunk_size_must_be_between_five_and_twenty(size):
    with pytest.raises(ValueError, match="5 to 20"):
        split_episode_sources("one", sentences_per_episode=size)


def test_ingestion_namespaces_chunks_and_record_kinds_and_binds_provenance():
    text, source = "甲。" * 10, "synthetic:source#v1"
    model = FakeModel()
    with MemoryStore(":memory:") as store:
        report = ingest_text(store, text, model, source=source, sentences_per_episode=5)
        assert report["chunk_count"] == 2 and report["sentence_count"] == 10
        assert len(model.calls) == 2
        assert model.calls[0]["task"] == "build_two_layer_memory"
        assert model.calls[0]["allowed_index_kinds"] == ["action", "person", "thing", "relation", "meta_relation", "explanation_pattern"]
        assert model.calls[0]["allowed_exploration_relations"] == ["equivalent", "opposite", "Who", "When", "Why", "Where"]
        assert model.calls[0]["output_contract"] == {"format_version": 1, **{key: [] for key in document() if key != "format_version"}}
        assert model.calls[0]["source_text"] == model.calls[1]["source_text"] == "甲。" * 5
        first, second = report["chunks"]
        assert first["id_map"]["episodes"]["same"] != second["id_map"]["episodes"]["same"]
        assert len({first["id_map"][table]["same"] for table in ["index_nodes", "concepts", "episodes"]}) == 3
        assert all(UUID(episode.id).version == 5 for episode in store.episodes())
        assert len(store.episodes()) == 2 and len(store.concepts()) == 2
        assert len(store.index_nodes()) == 4 and len(store.hardlinks()) == 4
        for episode in store.episodes():
            assert episode.source == source
            assert episode.source_text == "甲。" * 5
            assert episode.sentence_count == 5
        for rows in [store.index_nodes(), store.exploration_edges(), store.concepts(), store.associations()]:
            assert all(row.source == source for row in rows)
        assert all(row.status == "inferred" for row in store.associations() + store.exploration_edges())
        assert all(row.confidence == .7 for row in store.associations())
        assert all(row.confidence == .6 for row in store.exploration_edges())
        assert report["model_outputs_verified"] is False
        assert report["generated_link_status"] == "inferred"
        for chunk in report["chunks"]:
            mapping = chunk["id_map"]
            edge = next(edge for edge in store.exploration_edges() if edge.id == mapping["exploration_edges"]["edge"])
            assert edge.source_id == mapping["index_nodes"]["same"]
            assert edge.target_id == mapping["index_nodes"]["person"]
            association = next(edge for edge in store.associations() if edge.id == mapping["associations"]["edge"])
            assert association.concept_id == mapping["concepts"]["same"]
            assert association.episode_id == mapping["episodes"]["same"]
        json.dumps(report, allow_nan=False)


def test_identical_rerun_is_idempotent_but_source_and_chunking_changes_do_not_collide():
    text = "甲。" * 6
    with MemoryStore(":memory:") as store:
        first = ingest_text(store, text, FakeModel(), source="source:one", sentences_per_episode=5)
        before = store.export_document()
        again = ingest_text(store, text, FakeModel(), source="source:one", sentences_per_episode=5)
        assert first == again and store.export_document() == before
        other = ingest_text(store, text, FakeModel(), source="source:two", sentences_per_episode=5)
        assert first["chunks"][0]["episode_ids"] != other["chunks"][0]["episode_ids"]
        rechunk = ingest_text(store, text, FakeModel(), source="source:one", sentences_per_episode=6)
        assert first["chunks"][0]["episode_ids"] != rechunk["chunks"][0]["episode_ids"]
        assert len(store.episodes()) == 5


def test_all_chunks_are_imported_in_one_call_after_every_response_is_parsed(monkeypatch):
    with MemoryStore(":memory:") as store:
        original = store.import_document
        calls = []
        model = FakeModel()
        def capture(value):
            assert len(model.calls) == 2
            assert store.statistics()["episodes"] == 0
            calls.append(deepcopy(value))
            original(value)
        monkeypatch.setattr(store, "import_document", capture)
        ingest_text(store, "甲。" * 6, model, sentences_per_episode=5)
        assert len(calls) == 1 and len(calls[0]["episodes"]) == 2


@pytest.mark.parametrize("mutation,match", [
    (lambda value: value.update(atoms=[]), "six two-layer"),
    (lambda value: value.update(format_version=True), "format_version"),
    (lambda value: value.update(episodes=[]), "at least one Episode"),
    (lambda value: value["associations"][0].pop("confidence"), "explicit confidence"),
    (lambda value: value["exploration_edges"][0].pop("confidence"), "explicit confidence"),
    (lambda value: value["index_nodes"][0].update(kind="atomic"), "kind"),
    (lambda value: value["episodes"][0].update(embedding=[0, 1]), "Malformed model"),
    (lambda value: value["exploration_edges"][0].update(relation="invented relation"), "relation"),
    (lambda value: value["associations"][0].update(concept_id="outside"), "local concepts ID"),
    (lambda value: value["hardlinks"][0].update(target_id="outside"), "local concepts ID"),
    (lambda value: value["episodes"].append(deepcopy(value["episodes"][0])), "Duplicate model IDs"),
])
def test_bad_second_response_keeps_existing_store_exactly_unchanged(mutation, match):
    bad = document()
    mutation(bad)
    with MemoryStore(":memory:") as store:
        store.put_episode(Episode("existing", "Existing manual memory", source="manual"))
        before = store.export_document()
        with pytest.raises(ValueError, match=match):
            ingest_text(store, "甲。" * 6, FakeModel([document(), bad]), sentences_per_episode=5)
        assert store.export_document() == before


def test_model_failure_does_not_import_preceding_chunk_or_mutate_responses():
    response = document()
    original = deepcopy(response)
    with MemoryStore(":memory:") as store:
        with pytest.raises(RuntimeError, match="model failed"):
            ingest_text(store, "甲。" * 6, FakeModel([response, RuntimeError("model failed")]), sentences_per_episode=5)
        assert store.statistics()["episodes"] == 0
        assert response == original


def test_empty_source_or_invalid_model_is_rejected_before_request():
    with MemoryStore(":memory:") as store:
        model = FakeModel()
        with pytest.raises(ValueError, match="empty or whitespace"):
            ingest_text(store, " \n ", model)
        with pytest.raises(ValueError, match="source must"):
            ingest_text(store, "text", model, source=" ")
        with pytest.raises(ValueError, match="request"):
            ingest_text(store, "text", object())
        assert model.calls == []
