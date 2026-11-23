"""Select starting nodes from the authorized L1 view by embedding distance."""
from dataclasses import dataclass
import fcntl
import hashlib
import json
import os
from pathlib import Path
import tempfile
import zipfile

import numpy as np

from packages.protocol.contracts.paths import application_home

from .pq16_encoder import encoder
from .product_quantizer import PARTS, ProductIndex


@dataclass(frozen=True)
class NodeMatch:
    node_id: str
    squared_distance: float


def _definition(node, aliases):
    return "\n".join(filter(None, (node.label, node.description, " / ".join(sorted(set(aliases))))))


def _definitions(store, ordered_nodes):
    aliases = store.index_aliases() if hasattr(store, "index_aliases") else {}
    return [(node.id, _definition(node, aliases.get(node.id, ()))) for node in ordered_nodes]


def _build(texts, embedder):
    # Identical descriptions share encoding work but retain distinct graph identities.
    vocabulary = list(dict.fromkeys(texts))
    positions = {text: i for i, text in enumerate(vocabulary)}
    vectors = embedder.encode(vocabulary)
    rows = np.fromiter((positions[text] for text in texts), dtype=np.intp, count=len(texts))
    return ProductIndex.fit(vectors[rows])


def _published_index(store, records, embedder, model_version):
    texts = [text for _, text in records]
    if not getattr(store, "cache_published_nodes", False):
        return _build(texts, embedder)
    # Bind both embeddings and row order to the exact visible definitions. Never cache dialog graphs on disk.
    digest = hashlib.sha256(("pq16-adc-v1/" + model_version).encode())
    for record in records:
        digest.update(json.dumps(record, ensure_ascii=False, separators=(",", ":")).encode() + b"\n")
    cache = application_home() / os.environ.get("SENNMEM_PQ16_CACHE", "data/sennmem/pq16")
    cache.mkdir(parents=True, mode=0o700, exist_ok=True)
    target = cache / (digest.hexdigest() + ".npz")
    with target.with_suffix(".lock").open("a+b") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if target.exists():
            try:
                with np.load(target, allow_pickle=False) as data:
                    centers, codes = data["centers"], data["codes"]
                if (centers.ndim == 3 and centers.shape[:2] == (PARTS, min(256, len(texts)))
                        and centers.shape[2] and centers.dtype == np.float32 and np.isfinite(centers).all()
                        and codes.dtype == np.uint8 and codes.shape == (len(texts), PARTS)
                        and int(codes.max()) < centers.shape[1]):
                    return ProductIndex(centers, codes)
            except (OSError, ValueError, KeyError, EOFError, zipfile.BadZipFile):
                pass  # A derived index can be rebuilt from the published graph.
        index = _build(texts, embedder)
        with tempfile.NamedTemporaryFile(dir=cache, delete=False) as stream:
            temporary = Path(stream.name)
            try:
                np.savez(stream, centers=index.centers, codes=index.codes)
                stream.flush()
                os.fsync(stream.fileno())
                os.replace(temporary, target)
            finally:
                temporary.unlink(missing_ok=True)
        return index


def _overlay_index(base, records, embedder, model_version):
    """Reuse exact published rows, then quantize new or edited definitions in memory."""
    original = _definitions(base, sorted(base.index_nodes(), key=lambda node: node.id))
    if not original:
        return _build([text for _, text in records], embedder)
    index = _published_index(base, original, embedder, model_version)
    positions = {record: i for i, record in enumerate(original)}
    codes = np.empty((len(records), PARTS), dtype=np.uint8)
    changed = {}
    for i, record in enumerate(records):
        position = positions.get(record)
        if position is None:
            changed.setdefault(record[1], []).append(i)
        else:
            codes[i] = index.codes[position]
    centers = index.centers
    if changed:
        additions = index.quantize_additions(embedder.encode(list(changed)))
        centers = additions.centers
        for new_code, rows in zip(additions.codes, changed.values()):
            codes[rows] = new_code
    return ProductIndex(centers, codes)


def ranked_nodes(store, question, *, limit=4, scope=None, allowed_scopes=None, exclude_ids=()):
    """Return nearest eligible nodes. Read exclusively from the caller's graph view."""
    if type(limit) is not int or limit < 0:
        raise ValueError("The seed limit must be a nonnegative integer")
    if not question.strip() or not limit:
        return []
    nodes = sorted(store.index_nodes(), key=lambda node: node.id)
    allowed = None if allowed_scopes is None else set(allowed_scopes)
    nodes = [node for node in nodes if (scope is None or node.scope == scope)
             and (allowed is None or node.scope in allowed)]
    excluded = set(exclude_ids)
    eligible = np.asarray([i for i, node in enumerate(nodes) if node.id not in excluded], dtype=np.intp)
    if not eligible.size:
        return []
    records = _definitions(store, nodes)
    embedder, version = encoder()
    if scope is not None or allowed is not None:
        index = _build([text for _, text in records], embedder)
    elif (base := getattr(store, "published_pq16_base", None)) is not None:
        index = _overlay_index(base, records, embedder, version)
    else:
        index = _published_index(store, records, embedder, version)
    distances = index.distances(embedder.encode([question])[0])
    nearest = eligible[np.argsort(distances[eligible], kind="stable")[:limit]]
    return [NodeMatch(nodes[i].id, float(distances[i])) for i in nearest]


def select_seeds(store, question, **options):
    """Relative activation preserves the strongest seed at 1.0 for L1 traversal."""
    matches = ranked_nodes(store, question, **options)
    if not matches:
        return {}
    best = matches[0].squared_distance
    return {row.node_id: 1.0 / (1.0 + max(0.0, row.squared_distance - best)) for row in matches}


def prepare_release(release):
    """Verify an immutable release and warm the same unrestricted alias view used by recall."""
    from contextlib import closing
    from .aliases import AliasView
    from .application import MemoryApplication

    with closing(MemoryApplication(release)) as app:
        if app.manifest is None:
            raise ValueError("prepare-pq16 requires a published release directory with a manifest")
        view = AliasView(app._store, app._catalog, source_version=app.snapshot_version,
                         cache_published_nodes=True)
        records = _definitions(view, sorted(view.index_nodes(), key=lambda node: node.id))
        if records:
            embedder, version = encoder()
            _published_index(view, records, embedder, version)
        return {"nodes": len(records), "model": "BAAI/bge-m3", "dimensions": 1024,
                "code_bytes": PARTS, "snapshot": app.snapshot_version}
