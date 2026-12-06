"""Local Mem0 indexing of already authorized source text."""
from hashlib import blake2b
from math import sqrt
import os
from pathlib import Path
import re
from threading import Lock
import unicodedata


_INITIALIZE = Lock()
DIMENSIONS = {"lexical": 512, "bge-m3": 1024}


class SourceEmbedding:
    def __init__(self, config):
        self.model = config.model

    def embed(self, text, memory_action=None):
        if self.model == "bge-m3":
            from .src.sennmem.pq16_encoder import encoder

            return encoder()[0].encode([text])[0].tolist()
        text = unicodedata.normalize("NFKC", text).casefold()
        words = re.findall(r"\w+", text)
        features = words + [word[i:i + size] for word in words for size in (2, 3) for i in range(len(word) - size + 1)]
        vector = [0.0] * DIMENSIONS["lexical"]
        for feature in features or [text]:
            digest = blake2b(feature.encode(), digest_size=8).digest()
            vector[int.from_bytes(digest[:4], "little") % len(vector)] += 1.0 if digest[4] & 1 else -1.0
        norm = sqrt(sum(value * value for value in vector))
        return [value / norm for value in vector] if norm else vector

    def embed_batch(self, texts, memory_action=None):
        return [self.embed(text, memory_action) for text in texts]


class SourceOnlyModel:
    def __init__(self, config):
        pass

    def generate_response(self, *args, **kwargs):
        raise RuntimeError("Mem0 must index attributed sources with infer=False")


class Mem0Index:
    def __init__(self, root: Path, embedding: str):
        if embedding not in DIMENSIONS:
            raise ValueError("memory.embedding must be lexical or bge-m3")
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        marker = root / "embedding"
        try:
            with marker.open("x", encoding="ascii") as file:
                file.write(embedding + "-v1\n")
        except FileExistsError:
            if marker.read_text(encoding="ascii").strip() != embedding + "-v1":
                raise ValueError("Mem0 embedding changed; rebuild the index from its source ledger before switching")
        with _INITIALIZE:
            os.environ["MEM0_TELEMETRY"] = "false"
            os.environ.setdefault("MEM0_DIR", str(root))
            from mem0 import Memory
            from mem0.configs.base import MemoryConfig
            from mem0.embeddings.configs import EmbedderConfig
            from mem0.llms.configs import LlmConfig
            from mem0.memory.telemetry import MEM0_TELEMETRY
            from mem0.utils.factory import EmbedderFactory, LlmFactory

            if MEM0_TELEMETRY:
                raise RuntimeError("Mem0 was loaded before disabling telemetry")
            module = type(self).__module__
            EmbedderFactory.provider_to_class["angela_sources"] = f"{module}.SourceEmbedding"
            LlmFactory.register_provider("angela_sources", f"{module}.SourceOnlyModel")
            config = MemoryConfig(
                embedder=EmbedderConfig.model_construct(provider="angela_sources", config={"model": embedding}),
                llm=LlmConfig.model_construct(provider="angela_sources", config={}),
                vector_store={"provider": "qdrant", "config": {
                    "path": str(root / "qdrant"), "collection_name": "source_records",
                    "embedding_model_dims": DIMENSIONS[embedding], "on_disk": True,
                }},
                history_db_path=str(root / "history.sqlite"),
            )
            self.memory = Memory(config)
            # Optional fastembed would otherwise try to fetch a second model for BM25.
            self.memory.vector_store._bm25_encoder = False
            self.memory.db.connection.execute("PRAGMA secure_delete=ON")

    def close(self):
        try:
            self.memory.db.close()
        finally:
            self.memory.vector_store.client.close()

    @staticmethod
    def _scoped(response, scope):
        rows = response["results"]
        if any(row.get("user_id") != scope for row in rows):
            raise RuntimeError("Mem0 returned a record outside the requested audience")
        return rows

    def _records(self, scope, source_id):
        return self._scoped(self.memory.get_all(filters={"user_id": scope, "source_id": source_id}, top_k=16), scope)

    def sync_source(self, scope, source_id, text):
        existing = self._records(scope, source_id)
        if existing and any(record["memory"] != text for record in existing):
            raise ValueError("Mem0 source identifier was reused with different content")
        if not existing:
            self.memory.add([{"role": "user", "content": text}], user_id=scope,
                            metadata={"source_id": source_id}, infer=False)

    def sync_sources(self, scope, sources):
        if not sources:
            return
        limit = len(sources) + 32
        rows = self._scoped(self.memory.get_all(filters={"user_id": scope}, top_k=limit), scope)
        indexed = {row["metadata"]["source_id"]: row["memory"] for row in rows}
        for key, text in sources.items():
            if key in indexed and indexed[key] != text:
                raise ValueError("Mem0 source identifier was reused with different content")
            if key not in indexed:
                if len(rows) == limit:
                    self.sync_source(scope, key, text)
                else:
                    self.memory.add([{"role": "user", "content": text}], user_id=scope,
                                    metadata={"source_id": key}, infer=False)

    def forget(self, scope, source_id):
        for record in self._records(scope, source_id):
            # Mem0's public delete records the deleted text in history. Erase both
            # copies for a user-requested withdrawal, including the original ADD.
            with self.memory.db.connection as db:
                db.execute("DELETE FROM history WHERE memory_id=?", (record["id"],))
            self.memory.vector_store.delete(record["id"])

    def search(self, scope, question, *, limit=16):
        rows = self._scoped(self.memory.search(question, filters={"user_id": scope}, top_k=limit), scope)
        return {row["metadata"]["source_id"]: row["score"] for row in rows}
