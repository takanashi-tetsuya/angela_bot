"""Combine audience-bound dialog and graph libraries behind the chatbot's plugin API."""
from __future__ import annotations

from dataclasses import replace

from packages.protocol.contracts.memory import RetrievedMemory
from .dialog_backend import DialogBackend
from packages.protocol.contracts.memory import route_memory_query
from .system import MemorySystem, MemorySystemConfig


class AssociativeMemory(DialogBackend):
    supports_documents = True

    def __init__(self, directory, timezone, *, graph, **options):
        super().__init__(directory, timezone, **options)
        self.graph = graph

    @classmethod
    def from_env(cls, root, *, graph=None):
        if graph is None:
            graph = MemorySystem(MemorySystemConfig.from_env(root))
        return super().from_env(root, graph=graph)

    async def initialize(self):
        await super().initialize()
        try:
            await self.graph.initialize()
        except BaseException:
            await self.close()
            raise

    async def close(self):
        try:
            await self.graph.close()
        finally:
            await super().close()

    def authorize_knowledge_bases(self, identity, knowledge_bases):
        return self.graph.authorize_knowledge_bases(identity, knowledge_bases)

    async def recall(self, identity, question, route=None, *, session_id=None, original_question=None,
                     allowed_scopes=None, knowledge_bases=None, **options):
        self.authorize_knowledge_bases(identity, knowledge_bases)
        route = route or route_memory_query(question)
        private = RetrievedMemory("", {"backend": self.backend_name, "events": [], "claims": []})
        # A source-restricted graph request conveys no grant for dialog originals.
        if route.user and allowed_scopes is None:
            private = await super().recall(identity, question, route, session_id=session_id,
                                          original_question=original_question, knowledge_bases=())
        if not (route.knowledge or route.public):
            return private
        shared = await self.graph.recall(
            identity, question, replace(route, user=False), session_id=session_id, original_question=original_question,
            allowed_scopes=allowed_scopes, knowledge_bases=knowledge_bases, **options)
        # Keep the graph's opaque answer capture handles intact for post-delivery growth.
        return replace(shared, context="\n\n".join(filter(None, (private.context, shared.context))),
                       raw_result={**private.raw_result, **shared.raw_result, "backend": self.backend_name},
                       domains=(*private.domains, *shared.domains),
                       error=";".join(filter(None, (private.error, shared.error))))

    async def stats(self, identity, *, session_id=None, knowledge_bases=None):
        self.authorize_knowledge_bases(identity, knowledge_bases)
        private = await super().stats(identity, session_id=session_id)
        domains = await self.graph.stats(identity, knowledge_bases=knowledge_bases)
        libraries = [{"name": row["memory_domain"]["name"], "episodes": row["episodes"],
                      "concepts": row["concepts"], "exists": row["exists"]}
                     for row in domains.values() if row["memory_domain"]["kind"] == "knowledge"]
        private[self.backend_name].update(document_libraries=libraries, domains=domains)
        return private

    def bind_delivered_answer(self, identity, retrieved, final_text):
        from .answer_delivery import bind_delivered_answer
        return bind_delivered_answer(self, identity, retrieved, final_text)

    async def record_answer(self, identity, memory, reply):
        return await self.graph.record_answer(identity, memory, reply)
