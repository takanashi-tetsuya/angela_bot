"""Replay three character wakes with the installed local model against a disposable journal."""
import argparse
import asyncio
import json
from pathlib import Path
import tempfile
from time import perf_counter

from services.mind.runtime import MindRuntime


async def feature_trial():
    from services.core.chatbot.character_life import CharacterLife

    with tempfile.TemporaryDirectory(prefix="angela-feature-") as folder:
        runtime = MindRuntime(folder, timeout=120)
        try:
            await runtime.start(background=False)
            runtime.store.append_event("desktop.dialogue", "trial", "dialogue.delivered",
                                       "カードを入れ替えると、同じ色でも印象が変わったよ。", foreground=True)
            # Let this copy of Angela form its own first impression before the user asks.
            if not await runtime.step():
                raise RuntimeError("Initial local deliberation failed")
            before = runtime.store.board().version
            life = CharacterLife(runtime)
            runtime.enter_foreground("synthetic-user")
            reply, _ = await life.local_feature_reply("如果只能增加一個功能，妳會選哪個？")
            note = runtime.store.feature_preference(extension_only=True)
            assert before == runtime.store.board().version
            print(json.dumps({"outcome": runtime.last_outcome, "reply": reply,
                              "choice": note.feature_preference.model_dump() if note else None}, ensure_ascii=False))
            if note is None:
                if runtime.last_outcome != "undecided":
                    raise RuntimeError("Feature consideration failed")
                return
            assert note.links and note.feature_preference.capability in runtime.self_capabilities()
            assert note.feature_preference.extension
        finally:
            await runtime.close()
        resumed = MindRuntime(folder)
        try:
            await resumed.start(background=False)
            assert resumed.store.feature_preference().id == note.id
            again, _ = await CharacterLife(resumed).local_feature_reply("妳想要什麼功能？")
            assert note.feature_preference.extension in again
        finally:
            await resumed.close()


async def main(counterevidence=False):
    with tempfile.TemporaryDirectory(prefix="angela-mind-benchmark-") as folder:
        now = [1700000000.]
        runtime = MindRuntime(Path(folder), clock=lambda: now[0],
                              timeout=120., min_interval=0.)
        try:
            await runtime.start(background=False)
            runtime.budget.set_settings(runtime.owner, daily_llm_budget=4)
            if counterevidence:
                runtime.store.append_event("desktop.dialogue", "trial-one", "dialogue.delivered",
                                           "最初の試行では、色の近いカード同士を目で追っていたよ。")
            for index in range(3):
                if index == 1:
                    runtime.enter_foreground("synthetic-user")
                    assert not await runtime.step()
                    evidence = ("カードの位置を入れ替えてもう一度試したら、違う色でも私は左から順に見ていたよ。"
                                "色が近いから目で追ったという最初の説明は合わなかった。"
                                if counterevidence else "私はこの作品で色より余白に目が向いたよ。")
                    runtime.store.append_event("desktop.dialogue", "trial-two", "dialogue.delivered",
                                               evidence, foreground=True)
                    runtime.leave_foreground("synthetic-user")
                start = perf_counter()
                accepted = await runtime.step()
                state = runtime.store.snapshot()
                latest = next((n for n in state.notes if n.id == state.focus), None)
                sources = {ref.id: ref.kind for ref in [*state.notes, *state.events]}
                print(json.dumps(dict(wake=index + 1, accepted=accepted, outcome=runtime.last_outcome,
                                      seconds=round(perf_counter() - start, 3), notes=len(state.notes),
                                      focus=latest.text if latest else None,
                                      linked_to=[sources.get(i) for i in latest.links] if latest else [],
                                      board_version=state.board.version,
                                      simulated_revisit_seconds=max(0., state.next_wake-now[0]),
                                      calls_this_utc_day=runtime.budget.decision_calls_today(runtime.owner)),
                                 ensure_ascii=False), flush=True)
                if not accepted:
                    raise RuntimeError("Local proposal did not pass")
                now[0] = max(now[0] + 1., state.next_wake)
        finally:
            await runtime.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    options = parser.add_mutually_exclusive_group()
    options.add_argument("--counterevidence", action="store_true",
                        help="Use two conflicting synthetic card-viewing observations")
    options.add_argument("--feature", action="store_true", help="Ask for a new capability and restart with the same journal")
    args = parser.parse_args()
    asyncio.run(feature_trial() if args.feature else main(args.counterevidence))
