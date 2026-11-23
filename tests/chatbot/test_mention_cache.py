import asyncio
from unittest.mock import AsyncMock

from services.core.chatbot import public_lookup
from packages.protocol.contracts.identity import PlatformIdentity
from .test_auto_web_runtime import make_runtime, page


def test_only_successful_public_hits_are_reused_in_the_same_room_and_user(monkeypatch):
    async def run():
        rt, _, _, alice = make_runtime("OK")
        bob = PlatformIdentity("telegram", "second-person")
        search = AsyncMock(side_effect=[[], [page("Godot", 1)], [page("Godot", 2)],
                                         [page("Godot", 3)], [page("Godot", 4)]])
        monkeypatch.setattr(public_lookup, "search_public_term", search)
        async def lookup(person, room):
            return await rt._look_up_mentions(person, "Godot", terms=("Godot",), conversation_key=room)
        assert await lookup(alice, "one") is None
        first = await lookup(alice, "one")
        assert await lookup(alice, "one") == first
        assert await lookup(alice, "two") != first
        assert await lookup(bob, "one") != first
        await rt.command_reply(alice, "/clear", conversation_key="one")
        assert await lookup(alice, "one") != first
        assert search.await_count == 5
    asyncio.run(run())


def test_refresh_after_expiry_and_clear_while_search_in_flight(monkeypatch):
    async def run():
        rt, _, _, alice = make_runtime("OK")
        started = asyncio.Event()
        finish = asyncio.Event()
        async def blocked(term):
            started.set()
            await finish.wait()
            return [page(term)]
        search = AsyncMock(side_effect=blocked)
        monkeypatch.setattr(public_lookup, "search_public_term", search)
        def lookup():
            return rt._look_up_mentions(alice, "Godot", terms=("Godot",))
        pending = asyncio.create_task(lookup())
        await started.wait()
        await rt.command_reply(alice, "/clear")
        finish.set()
        await pending
        monkeypatch.setattr(public_lookup, "_MENTION_CACHE_SECONDS", 0)
        await lookup()
        await lookup()
        assert search.await_count == 3
    asyncio.run(run())
