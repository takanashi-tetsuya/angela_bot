from types import SimpleNamespace

import numpy as np
import pytest

from packages.plugins.memory.src.sennmem import pq16
from packages.plugins.memory.src.sennmem.product_quantizer import ProductIndex


def test_large_index_uses_sixteen_bytes_and_asymmetric_distances():
    vectors = np.random.default_rng(102).normal(size=(310, 32)).astype(np.float32)
    index = ProductIndex.fit(vectors)
    assert index.codes.nbytes == 16 * len(vectors)
    assert index.centers.shape == (16, 256, 2)
    decoded = index.centers[np.arange(16), index.codes].reshape(vectors.shape)
    exact = np.square(decoded - vectors[12]).sum(axis=1)
    np.testing.assert_allclose(index.distances(vectors[12]), exact, rtol=1e-5, atol=1e-6)
    assert index.distances(vectors[12]).argmin() == 12
    additions = index.quantize_additions(vectors[[12, 220]])
    assert additions.centers is index.centers
    np.testing.assert_array_equal(additions.codes, index.codes[[12, 220]])


def test_small_domains_ties_and_scope_are_deterministic(monkeypatch):
    vectors = {"river": np.eye(16)[1], "water": np.eye(16)[1], "science": np.eye(16)[2]}
    class Encoder:
        def encode(self, texts, *, query=False):
            return np.array([vectors[s] for s in texts], dtype=np.float32)
    monkeypatch.setattr(pq16, "encoder", lambda: (Encoder(), "fixture"))
    rows = [SimpleNamespace(id=i, label=text, description="", scope=scope) for i, text, scope in
            [("z", "river", "public"), ("a", "river", "private"), ("x", "science", "public")]]
    store = SimpleNamespace(index_nodes=lambda: rows)
    assert list(pq16.select_seeds(store, "water", limit=2)) == ["a", "z"]
    assert pq16.select_seeds(store, "water", scope="public", limit=1) == {"z": 1.0}
    assert pq16.select_seeds(store, "water", allowed_scopes=set()) == {}
    assert list(pq16.select_seeds(store, "water", exclude_ids=["z", "a"])) == ["x"]


@pytest.mark.parametrize("vectors", [np.zeros((1, 7)), np.zeros((0, 16)), np.full((1, 16), np.nan)])
def test_invalid_embeddings_fail_before_indexing(vectors):
    with pytest.raises(ValueError):
        ProductIndex.fit(vectors)


def test_published_cache_reuse_and_content_invalidation(tmp_path, monkeypatch):
    model_calls = []

    class Encoder:
        def encode(self, texts):
            model_calls.append(tuple(texts))
            return np.ones((len(texts), 16), dtype=np.float32) / 4

    monkeypatch.setenv("SENNMEM_PQ16_CACHE", str(tmp_path))
    monkeypatch.setattr(pq16, "encoder", lambda: (Encoder(), "fixture"))
    node = SimpleNamespace(id="1", label="first", description="", scope="public")
    release = SimpleNamespace(index_nodes=lambda: [node], cache_published_nodes=True)
    pq16.select_seeds(release, "q")
    pq16.select_seeds(release, "q")
    assert model_calls.count(("first",)) == 1
    node.description = "updated"
    pq16.select_seeds(release, "q")
    assert ("first\nupdated",) in model_calls
    assert len(list(tmp_path.glob("*.npz"))) == 2


def test_private_nodes_are_filtered_before_embedding_and_stay_off_disk(tmp_path, monkeypatch):
    model_calls = []

    class Encoder:
        def encode(self, texts):
            model_calls.extend(texts)
            return np.ones((len(texts), 16), dtype=np.float32) / 4

    monkeypatch.setattr(pq16, "encoder", lambda: (Encoder(), "fixture"))
    monkeypatch.setenv("SENNMEM_PQ16_CACHE", str(tmp_path))
    nodes = [SimpleNamespace(id=word, label=word, description="", scope=word) for word in ("visible", "hidden")]
    store = SimpleNamespace(index_nodes=lambda: nodes)
    assert pq16.select_seeds(store, "question", allowed_scopes={"visible"}) == {"visible": 1.0}
    assert model_calls == ["visible", "question"]
    assert list(tmp_path.iterdir()) == []


def test_overlay_compares_aliases_and_ids_and_omits_deleted_rows(tmp_path, monkeypatch):
    calls = []
    vocabulary = ["old", "same", "removed", "old\nnew alias", "new"]

    class Encoder:
        def encode(self, texts):
            calls.append(list(texts))
            return np.eye(16, dtype=np.float32)[[vocabulary.index(text) for text in texts]]

    monkeypatch.setattr(pq16, "encoder", lambda: (Encoder(), "fixture"))
    monkeypatch.setenv("SENNMEM_PQ16_CACHE", str(tmp_path))
    def node(identifier, label):
        return SimpleNamespace(id=identifier, label=label, description="", scope="")
    base = SimpleNamespace(cache_published_nodes=True, index_nodes=lambda: [
        node("r", "removed"), node("f", "same"), node("a", "old")])
    pq16.select_seeds(base, "old")
    files = {p.name: p.stat().st_mtime_ns for p in tmp_path.iterdir()}
    overlay = SimpleNamespace(published_pq16_base=base, index_aliases=lambda: {"a": ["new alias"]},
        index_nodes=lambda: [node("f", "same"), node("e", "new"), node("a", "old")])
    calls.clear()
    matches = pq16.ranked_nodes(overlay, "old\nnew alias")
    assert matches[0].node_id == "a" and matches[0].squared_distance == 0
    assert {row.node_id for row in matches} == {"f", "e", "a"}
    assert calls == [["old\nnew alias", "new"], ["old\nnew alias"]]
    assert {p.name: p.stat().st_mtime_ns for p in tmp_path.iterdir()} == files
