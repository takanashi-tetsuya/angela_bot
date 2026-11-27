"""Measure the local autonomy decision and checkpoint path against fresh temporary state."""
import argparse
import asyncio
import json
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter

from services.autonomy.cognition import Cognition
from services.autonomy.store import AutonomyStore


async def benchmark(root, runs, live):
    store = AutonomyStore(root / "state.sqlite")
    measurements = {}
    def elapsed(key, start):
        measurements.setdefault(key, []).append((perf_counter() - start) * 1000)

    async def fixed(request):
        return {"action":"observe", "attention":"room", "goal":"survey", "reason":"Check the room",
                "priority":20, "duration":10.0, "interruptible":True, "speak":False, "next_evaluation":120.0}
    async def absent(request):
        await asyncio.Future()

    for i in range(runs):
        owner = "simulation:" + str(i)
        store.get_settings(owner)
        started = perf_counter()
        assert store.reserve(owner, 4, 60) is None
        elapsed("empty_signal_reservation", started)
        cog = Cognition(store, owner, fixed, min_interval=0)
        cog.offer("psychology_changed", {"emotion":"curious"})
        started = perf_counter()
        assert await cog.decide(["observe"])
        elapsed("validated_decision_with_in_process_fixture", started)
        cog = Cognition(store, owner, absent, timeout=0.020, min_interval=0)
        cog.offer("welcome_back")
        started = perf_counter()
        assert await cog.decide(["observe"]) is None
        elapsed("20ms_provider_deadline_and_durable_backoff", started)
        await cog.close()

        store.plan(owner, ["observe","walk","rest"])
        ident = store.start_action(owner, "observe", context={"attention":"room","goal":"survey"})
        started = perf_counter()
        assert store.finish_action(owner,ident,"completed",verified=True)
        elapsed("verified_receipt_to_sqlite_plan_checkpoint", started)
        assert store.snapshot(owner)["plan"]["next_action"] == "walk"
        started = perf_counter()
        assert store.flush_experiences(owner) == 1
        elapsed("initial_l2_l1_delivery_per_owner", started)
        started = perf_counter()
        assert store.flush_experiences(owner) == 0
        elapsed("already_delivered_outbox_check", started)

    if live:
        cog = Cognition(store, "test:isolated", timeout=30)
        cog.offer("psychology_changed", {"emotion":"curious", "revision":2})
        started = perf_counter()
        decision = await cog.decide(["observe", "idle"], context={"llm_budget":1,"idle_seconds":300})
        elapsed("real_provider_success" if decision else "real_provider_unavailable", started)
        await cog.close()

    return {k: {"n":len(values), "median_ms":round(median(values),3), "max_ms":round(max(values),3)}
            for k, values in measurements.items()}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runs", type=int, choices=range(1,101), default=8, metavar="1..100")
    parser.add_argument("--live", action="store_true", help="Also make one synthetic request to the configured model")
    options = parser.parse_args()
    with TemporaryDirectory(prefix="angela-cognition-benchmark-") as folder:
        print(json.dumps(asyncio.run(benchmark(Path(folder),options.runs,options.live)),indent=2))
