"""The Mem0 runtime retains authorized sources and openable legacy dialogue ledgers."""
import asyncio
from pathlib import Path
import sqlite3

import pytest

from packages.plugins.memory.dialog_backend import DialogBackend
from packages.plugins.memory.mem0_backend import Mem0Backend
from packages.protocol.contracts.delivery import exchange_turn_id
from packages.protocol.contracts.identity import PlatformIdentity
from packages.protocol.contracts.memory import MemoryRoute
from scripts.migrate_config import document_lines
from services.core.chatbot.deployment import KnowledgeLibrary


def test_mem0_indexes_old_dialogue_and_preserves_isolation_and_erasure(tmp_path, monkeypatch):
    async def on_loop(fn, /, *args, **kwargs):
        return fn(*args, **kwargs)

    monkeypatch.setattr(asyncio, "to_thread", on_loop)
    monkeypatch.setenv("MEM0_DIR", str(tmp_path))
    owner = PlatformIdentity("telegram", "42")
    other = PlatformIdentity("qq", "42")
    delivery = "3" * 32
    source_id = exchange_turn_id(delivery, "user")
    text = "我喜歡喝烏龍茶。"

    async def scenario():
        legacy = DialogBackend(tmp_path)
        legacy.initialize_source_ledger()
        store_id = legacy.storage_identity
        await legacy.commit_delivered_exchange(owner, text, "這是助理講的話。", delivery_id=delivery,
                                               session_id="direct", recorded_at="2026-12-06T00:00:00+00:00")
        await legacy.close()

        def make_mem0():
            return Mem0Backend(tmp_path)

        memory = make_mem0()
        await memory.initialize()
        try:
            assert memory.storage_identity == store_id
            result = await memory.recall(owner, "烏龍茶", session_id="direct")
            assert result.raw_result["backend"] == "mem0"
            assert result.raw_result["retrieval"] == {"engine": "mem0", "matching_sources": 1}
            assert [row["id"] for row in result.raw_result["events"]] == [source_id]
            assert "助理講的話" not in result.context
            assert not (await memory.recall(owner, "烏龍茶", session_id="group")).context
            assert not (await memory.recall(other, "烏龍茶", session_id="direct")).context
        finally:
            await memory.close()

        reopened = make_mem0()
        await reopened.initialize()
        try:
            assert (await reopened.recall(owner, "烏龍茶", session_id="direct")).raw_result["events"]
            assert reopened.forget_source(owner, "direct", source_id)
            assert not (await reopened.recall(owner, "烏龍茶", session_id="direct")).context
            with sqlite3.connect(tmp_path / "mem0/history.sqlite") as db:
                assert db.execute("SELECT COUNT(*) FROM history").fetchone() == (0,)
        finally:
            await reopened.close()

    asyncio.run(scenario())


def test_mem0_document_export_and_acl(tmp_path, monkeypatch):
    async def on_loop(fn, /, *args, **kwargs):
        return fn(*args, **kwargs)

    monkeypatch.setattr(asyncio, "to_thread", on_loop)
    source = tmp_path / "legacy.sqlite"
    with sqlite3.connect(source) as db:
        db.execute("CREATE TABLE episodes(id, summary, source, source_text)")
        db.execute("INSERT INTO episodes VALUES('doc-1','摘要','chapter-1','預備的秘銀鑰匙位於西塔。')")
    library_path = tmp_path / "library.jsonl"
    library_path.write_text("".join(document_lines(source)))
    owner = PlatformIdentity("desktop", "local")

    async def scenario():
        memory = Mem0Backend(tmp_path / "mem", libraries=(KnowledgeLibrary("demo", library_path, (owner.key,)),))
        await memory.initialize()
        route = MemoryRoute(False, False, True, "test")
        try:
            result = await memory.recall(owner, "秘銀鑰匙", route)
            assert result.raw_result["knowledge"][0]["source"] == "chapter-1"
            assert "西塔" in result.context
            with pytest.raises(PermissionError):
                await memory.recall(PlatformIdentity("qq", "100"), "秘銀鑰匙", route, knowledge_bases=("demo",))
        finally:
            await memory.close()

    asyncio.run(scenario())
