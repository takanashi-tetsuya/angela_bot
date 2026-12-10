"""Mem0 recall with the existing delivery, source, and withdrawal ledger."""
from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path
from threading import RLock
import tomllib

from packages.protocol.contracts.delivery import exchange_turn_id
from packages.protocol.contracts.memory import RetrievedMemory

from .dialog_backend import DialogBackend, _HISTORICAL
from .mem0_index import Mem0Index
from .src.sennmem.dialog_recall import _DATE, rank_events


class Mem0Backend(DialogBackend):
    backend_name = "mem0"

    def __init__(self, directory, timezone="Asia/Tokyo", *, profile=None, embedding="lexical", libraries=()):
        super().__init__(directory, timezone)
        self.embedding = embedding
        self._lock = RLock()
        self._index = None
        self._libraries = {library.name: (library.readers, library.path) for library in libraries}
        if profile is not None and "angela-2014" not in self._libraries:
            self._libraries["angela-2014"] = (("*",), profile)
        self.supports_documents = bool(self._libraries)
        self._documents = {}
        self._indexed_libraries = set()

    async def initialize(self):
        self.initialize_source_ledger()

    def _open_index(self):
        if self._index is None:
            self._index = Mem0Index(self.path.parent / "mem0", self.embedding)
        return self._index

    async def close(self):
        try:
            await asyncio.to_thread(self._close_index)
        finally:
            await super().close()

    def _close_index(self):
        with self._lock:
            if self._index is not None:
                self._index.close()
                self._index = None
                self._indexed_libraries.clear()

    async def commit_delivered_exchange(self, identity, user_text, reply_text, *, delivery_id, session_id,
                                        recorded_at, clarification_of=None):
        await super().commit_delivered_exchange(identity, user_text, reply_text, delivery_id=delivery_id,
                                                session_id=session_id, recorded_at=recorded_at,
                                                clarification_of=clarification_of)
        await asyncio.to_thread(self._index_delivered, identity, session_id, exchange_turn_id(delivery_id, "user"))

    def _index_delivered(self, identity, session_id, source_id):
        with self._lock, self._store(identity, session_id) as store:
            text = store.source_text(source_id, self._speaker(identity, session_id))
            if text is not None:
                self._open_index().sync_source(store.scope, source_id, text)

    def candidate_sources(self, scope, question, reports, raw):
        if not reports:
            return reports, {}
        index = self._open_index()
        index.sync_sources(scope, {event.source_id: event.text for event in reports})
        scores = index.search(scope, question, limit=48)
        raw["retrieval"] = {"engine": "mem0", "matching_sources": len(scores)}
        # Retain the authorized source set for date, preference and withdrawal
        # checks. Only the ranked subset enters ordinary conversational prompts.
        return reports, scores

    @staticmethod
    def _rank(question, events, *, source_scores, reference_date=None, limit=8):
        if _DATE.search(question):
            return rank_events(question, events, reference_date=reference_date, limit=limit, source_roles=("user",))
        matched = [event for event in events if event.source_id in source_scores]
        if _HISTORICAL.search(question):
            return sorted(matched, key=lambda event: -source_scores[event.source_id])[:limit]
        # Modest recency preference within already relevant candidates. Never
        # substitute a recent unrelated memory or penalize explicit past queries.
        now = reference_date or datetime.now(timezone.utc).date()
        def rank(event):
            age = max(0, (now - datetime.fromisoformat(event.recorded_at).date()).days)
            return float(source_scores[event.source_id]) + 0.05 / (1.0 + age / 30.0)
        return sorted(matched, key=rank, reverse=True)[:limit]

    def forget_source(self, identity, session_id, source_id):
        with self._lock, self._store(identity, session_id) as store:
            found = store.forget_source(source_id)
            if self._index is not None or (self.path.parent / "mem0").exists():
                self._open_index().forget(store.scope, source_id)
            return found

    def authorize_knowledge_bases(self, identity, knowledge_bases):
        granted = tuple(name for name, (readers, _) in self._libraries.items()
                        if "*" in readers or identity.key in readers)
        if knowledge_bases is None:
            return granted
        if any(name not in granted for name in knowledge_bases):
            raise PermissionError("Knowledge library is outside this audience")
        return tuple(knowledge_bases)

    def _library(self, name):
        _, path = self._libraries[name]
        stat = path.stat()
        stamp = (stat.st_mtime_ns, stat.st_size, stat.st_ino)
        previous = self._documents.get(name)
        if previous and previous[0] == stamp:
            return previous[1:]
        contents = path.read_bytes()
        namespace = "library:v1:" + name + ":" + sha256(contents).hexdigest()
        if path.suffix == ".toml":
            library = tomllib.loads(contents.decode("utf-8"))
            rows = [{"id": row["id"], "text": row["summary"], "source": library["sources"][row["source"]],
                     "terms": row.get("terms", [])} for row in library["episode"]]
        else:
            rows = [json.loads(line) for line in contents.splitlines() if line.strip()]
        sources = {}
        for row in rows:
            source_id = row["id"]
            if source_id in sources or not all(isinstance(row[k], str) and row[k].strip() for k in ("id", "text", "source")):
                raise ValueError(f"Invalid or duplicate document source in {name}")
            sources[source_id] = row
        # Keep each retrieved excerpt within the prompt and embedding budget.
        sources = {sha256(json.dumps([key, offset]).encode()).hexdigest():
                   {**row, "text": row["text"][offset:offset + 2400], "offset": offset}
                   for key, row in sources.items() for offset in range(0, len(row["text"]), 2400)}
        self._documents[name] = stamp, namespace, sources
        return namespace, sources

    def _recall_library(self, name, query):
        namespace, sources = self._library(name)
        index = self._open_index()
        if namespace not in self._indexed_libraries:
            index.sync_sources(namespace, {key: "\n".join([row["text"], *row.get("terms", [])])
                                           for key, row in sources.items()})
            self._indexed_libraries.add(namespace)
        return [{"id": sources[key]["id"], "offset": sources[key]["offset"], "library": name,
                 "original": sources[key]["text"], "source": sources[key]["source"]}
                for key in index.search(namespace, query, limit=5) if key in sources]

    def _recall_scoped(self, identity, session_id, question, original_question, route, libraries):
        raw = {"backend": self.backend_name, "events": [], "claims": [], "memories": [], "knowledge": []}
        with self._lock:
            result = (self._recall(identity, session_id, original_question or question, raw)
                      if route is None or route.user else RetrievedMemory("", raw))
            if route is not None and not route.knowledge:
                return result
            for name in libraries:
                for row in self._recall_library(name, question):
                    if len(json.dumps(raw["knowledge"] + [row], ensure_ascii=False)) <= 6000:
                        raw["knowledge"].append(row)
        if not raw["knowledge"]:
            return result
        documents = "KNOWLEDGE LIBRARY SOURCE EXCERPTS\n" + json.dumps(raw["knowledge"], ensure_ascii=False)
        return replace(result, context="\n\n".join(filter(None, (result.context, documents))),
                       domains=(*result.domains, "knowledge"))

    async def recall(self, identity, question, route=None, *, session_id=None, original_question=None,
                     allowed_scopes=None, knowledge_bases=None, **options):
        if allowed_scopes is not None:
            raise ValueError("Use authorized Mem0 library IDs instead of SENNMEM graph scopes")
        libraries = self.authorize_knowledge_bases(identity, knowledge_bases)
        return await asyncio.to_thread(self._recall_scoped, identity, session_id, question, original_question, route, libraries)

    async def stats(self, identity, *, session_id=None, knowledge_bases=None):
        result = await super().stats(identity, session_id=session_id)
        libraries = self.authorize_knowledge_bases(identity, knowledge_bases)
        result[self.backend_name]["document_libraries"] = await asyncio.to_thread(self._library_stats, libraries)
        return result

    def _library_stats(self, libraries):
        with self._lock:
            return [{"name": name, "exists": True,
                     "episodes": len({row["id"] for row in self._library(name)[1].values()}), "concepts": 0}
                    for name in libraries]
