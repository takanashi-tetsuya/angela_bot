#!/usr/bin/env python3
"""Measure local Qwen4 background deliberation latency and foreground preemption priority.

Runs reproducible benchmarks against the local OpenAI-compatible llama.cpp server
(default ``http://127.0.0.1:8080/v1``):
  1. Idle foreground generation latency (TTFT + total).
  2. Background deliberation latency (bounded JSON call).
  3. Foreground generation while an in-flight background ``MindRuntime`` step is
     preempted via ``enter_foreground()``.
"""
from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path
import statistics
import sys
import tempfile
from time import monotonic

import httpx

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from services.mind.runtime import MindRuntime
from services.mind.scheduled_work import WorkResult


async def _detect_model(client: httpx.AsyncClient, base_url: str) -> str:
    resp = await client.get(f"{base_url.rstrip('/')}/models")
    resp.raise_for_status()
    data = resp.json()
    models = data.get("models") or data.get("data") or []
    if not models:
        raise RuntimeError("No model reported by local server")
    first = models[0]
    return str(first.get("id") or first.get("model") or first.get("name") or "local")


async def _foreground_stream(client: httpx.AsyncClient, base_url: str, model: str) -> tuple[float, float, int]:
    t0 = monotonic()
    ttft: float | None = None
    chunks = 0
    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": "Reply concisely in Japanese in one short sentence."},
            {"role": "user", "content": "今の気分をひとことで教えて。"},
        ],
        "temperature": 0.2,
        "max_tokens": 96,
        "stream": True,
        "chat_template_kwargs": {"enable_thinking": False},
    }
    async with client.stream("POST", f"{base_url.rstrip('/')}/chat/completions", json=payload) as resp:
        resp.raise_for_status()
        async for line in resp.aiter_lines():
            if not line.startswith("data: "):
                continue
            body = line[6:].strip()
            if body == "[DONE]":
                break
            try:
                parsed = json.loads(body)
            except json.JSONDecodeError:
                continue
            delta = (parsed.get("choices") or [{}])[0].get("delta", {})
            if delta.get("content"):
                if ttft is None:
                    ttft = (monotonic() - t0) * 1000.0
                chunks += 1
    total = (monotonic() - t0) * 1000.0
    return (ttft if ttft is not None else total), total, chunks


async def _background_deliberation(client: httpx.AsyncClient, base_url: str, model: str) -> tuple[float, int]:
    t0 = monotonic()
    payload = {
        "model": model,
        "messages": [
            {
                "role": "system",
                "content": (
                    "Perform one short background reflection step and return JSON with keys "
                    "checkpoint (string, <=200 chars) and disposition ('continue' or 'review')."
                ),
            },
            {
                "role": "user",
                "content": json.dumps(
                    {
                        "goal": "Summarize next small step for organizing workspace notes.",
                        "checkpoint": "",
                        "completed_steps": 0,
                    },
                    ensure_ascii=False,
                ),
            },
        ],
        "temperature": 0.1,
        "max_tokens": 180,
        "stream": False,
        "chat_template_kwargs": {"enable_thinking": False},
    }
    resp = await client.post(f"{base_url.rstrip('/')}/chat/completions", json=payload)
    resp.raise_for_status()
    data = resp.json()
    tokens = int((data.get("usage") or {}).get("completion_tokens", 0))
    return (monotonic() - t0) * 1000.0, tokens


async def run_benchmark(base_url: str, trials: int) -> dict[str, object]:
    async with httpx.AsyncClient(trust_env=False, timeout=45.0) as client:
        model = await _detect_model(client, base_url)
        # Warm-up call
        await _foreground_stream(client, base_url, model)

        fg_ttfts: list[float] = []
        fg_totals: list[float] = []
        for _ in range(trials):
            ttft, total, _ = await _foreground_stream(client, base_url, model)
            fg_ttfts.append(ttft)
            fg_totals.append(total)

        bg_totals: list[float] = []
        bg_tokens: list[int] = []
        for _ in range(trials):
            elapsed, toks = await _background_deliberation(client, base_url, model)
            bg_totals.append(elapsed)
            bg_tokens.append(toks)

        # Measure real MindRuntime foreground preemption against live local server.
        with tempfile.TemporaryDirectory(prefix="angela-bench-mind-") as tmp:
            started = asyncio.Event()

            async def _live_provider(_req):
                started.set()
                await _background_deliberation(client, base_url, model)
                return {"action": "quiet", "next_wake_seconds": 300}

            async def _live_work_provider(_work):
                started.set()
                await _background_deliberation(client, base_url, model)
                return WorkResult(checkpoint="draft", disposition="continue")

            runtime = MindRuntime(
                Path(tmp),
                mode="active",
                min_interval=0.0,
                timeout=30.0,
                provider=_live_provider,
                work_provider=_live_work_provider,
            )
            await runtime.start(background=False)
            try:
                runtime.work.add("Benchmark background preemption", 300)
                bg_task = asyncio.create_task(runtime.step())
                await asyncio.wait_for(started.wait(), timeout=5.0)
                await asyncio.sleep(0.10)

                t_preempt = monotonic()
                runtime.enter_foreground("bench-fg")
                await asyncio.wait_for(bg_task, timeout=5.0)
                cancel_ms = (monotonic() - t_preempt) * 1000.0

                preempted_ttft, preempted_total, _ = await _foreground_stream(client, base_url, model)
                preempted_outcome = runtime.last_outcome
                runtime.leave_foreground("bench-fg")
            finally:
                await runtime.close()

    fg_median_ms = statistics.median(fg_totals)
    bg_median_ms = statistics.median(bg_totals)
    bg_duty_cycle_at_300s = (bg_median_ms / 1000.0) / 300.0
    bg_total_gpu_sec_at_60_budget = (bg_median_ms / 1000.0) * 60.0

    return {
        "base_url": base_url,
        "model": model,
        "trials": trials,
        "foreground_idle_ttft_ms_median": round(statistics.median(fg_ttfts), 1),
        "foreground_idle_total_ms_median": round(fg_median_ms, 1),
        "background_deliberation_ms_median": round(bg_median_ms, 1),
        "background_completion_tokens_median": round(statistics.median(bg_tokens), 1),
        "preemption_cancel_ms": round(cancel_ms, 1),
        "preemption_background_outcome": preempted_outcome,
        "foreground_after_preempt_ttft_ms": round(preempted_ttft, 1),
        "foreground_after_preempt_total_ms": round(preempted_total, 1),
        "duty_cycle_at_min_interval_300s_pct": round(bg_duty_cycle_at_300s * 100.0, 2),
        "daily_gpu_seconds_at_budget_60": round(bg_total_gpu_sec_at_60_budget, 1),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default="http://127.0.0.1:8080/v1")
    parser.add_argument("--trials", type=int, default=3)
    args = parser.parse_args()
    report = asyncio.run(run_benchmark(args.base_url, max(1, args.trials)))
    print(json.dumps(report, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
