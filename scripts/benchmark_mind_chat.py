"""Compare first desktop text reply latency on loopback using disposable homes and a fixed writer."""
import asyncio
import json
import logging
import os
from pathlib import Path
from statistics import median
import tempfile
from time import perf_counter
from types import SimpleNamespace
from unittest.mock import patch

from websockets.asyncio.client import connect

from services.core.agent import DesktopAgent
from services.core.chatbot import settings, startup
from services.core.chatbot.llm.engine import GenerationText
from services.core.event_bus import decode_message, encode_message
from services.mind.model import NoteDraft, ThoughtDraft

ROUNDS = 8
WARM_TURNS = 3
WRITER_DELAY_SECONDS = .080
QUESTION = "今日は何から始めようか？"
REPLY = "少しだけ、一緒に考えてみよう。"


async def generate(**kwargs):
    if kwargs.get("task_context") == "chat:route":
        return GenerationText('{"terms":[],"memory_scope":"none","social_plan":false}', finish_reason="stop")
    await asyncio.sleep(WRITER_DELAY_SECONDS)
    return GenerationText(REPLY, finish_reason="stop")


async def background(_):
    # If foreground chat interrupts this in-flight inference, it should never wait for it.
    await asyncio.sleep(1)
    return {"note": None, "intent": None, "revisit_after": 900.}


async def timed_turn(peer):
    started = perf_counter()
    await peer.send(encode_message({"type": "chat.send", "payload": {"text": QUESTION}}))
    first = None
    async with asyncio.timeout(8):
        while True:
            row = decode_message(await peer.recv())
            if row["type"] == "error":
                raise RuntimeError("Benchmark chat failed")
            if row["type"] == "chat.reply" and first is None:
                if row["payload"]["text"] != REPLY:
                    raise RuntimeError("Unexpected benchmark reply")
                first = 1000 * (perf_counter() - started)
            if row == {"type": "avatar.action", "payload": {"action": "idle"}}:
                if first is None:
                    raise RuntimeError("Missing benchmark reply")
                return first


async def measure(home, mode):
    engine = SimpleNamespace(generate_response=generate)
    env = {"ANGELA_HOME": str(home), "AEVNEMA_DIALOG_DIR": str(home / "dialog"),
           "AEVNEMA_SOCIAL_REASONING": "false", "SENNMEM_MEMORY_MODE": "baseline"}
    with (patch.dict(os.environ, env), patch.object(settings, "PROJECT_ROOT", home),
          patch.object(startup, "PROJECT_ROOT", home), patch.object(startup.EngineFactory, "create", return_value=engine)):
        agent = DesktopAgent("bench", mind_mode=mode, mind_provider=background,
                             gateway_factory=lambda: SimpleNamespace(close=lambda: None))
        try:
            port = await agent.start(0)
            if mode == "active":
                store = agent.mind.store
                state = store.snapshot()
                store.commit(state, ThoughtDraft(note=NoteDraft(text="カードの並べ方が気になる。",
                             links=[state.board.event_id], audience="shareable"), revisit_after=600.))
            async with connect(f"ws://127.0.0.1:{port}/", proxy=None) as peer:
                await peer.send(encode_message({"type": "session.hello", "payload": {"token": "bench"}}))
                if decode_message(await peer.recv())["type"] != "session.ready":
                    raise RuntimeError("Desktop authentication failed")
                return [await timed_turn(peer) for _ in range(WARM_TURNS + 1)]
        finally:
            await agent.close()


async def main():
    logging.disable(logging.INFO)
    samples = {key: {"cold": [], "warm": []} for key in ("legacy", "active")}
    with tempfile.TemporaryDirectory(prefix="angela-chat-benchmark-") as tmp:
        for round_id in range(ROUNDS):
            order = tuple(samples) if round_id % 2 == 0 else tuple(reversed(samples))
            for mode in order:
                values = await measure(Path(tmp) / str(round_id) / mode, mode)
                samples[mode]["cold"].append(values[0])
                samples[mode]["warm"].extend(values[1:])
    print(json.dumps({
        "writer_delay_ms": WRITER_DELAY_SECONDS * 1000,
        "unit": "chat.send to first chat.reply, ms",
        "cold": "first turn in a fresh desktop agent and SQLite directory in the same interpreter",
        "samples": {mode: {key: {"n": len(rows), "median": round(median(rows), 2),
                                 "min": round(min(rows), 2), "max": round(max(rows), 2)}
                           for key, rows in groups.items()} for mode, groups in samples.items()},
    }, ensure_ascii=False))


if __name__ == "__main__":
    asyncio.run(main())
