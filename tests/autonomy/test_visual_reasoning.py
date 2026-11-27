import asyncio
from unittest.mock import AsyncMock

import pytest

from services.autonomy.runtime import OWNER
from services.perception.inspection import InspectionResult, ObservedRegion
from services.perception.world import Detection
from tests.autonomy.test_runtime import prepare


@pytest.mark.parametrize("intent", ["inspect", "look_again", "ask", "give_space"])
def test_spontaneous_observation_drives_local_model_and_renderer_intention(tmp_path, intent):
    async def run():
        runtime, _, clock, _ = prepare(tmp_path / "state.sqlite")
        await runtime.start(["idle", "observe"], background=False)
        await runtime.visual_capabilities(["observe"])
        await runtime.control("autonomy.presence", {"busy":False, "audio_allowed":False})
        screen = runtime.screen
        screen.state = "active"
        screen.vision = AsyncMock()
        screen.vision.choose_focus.return_value = dict(intention=intent, subject=1, hold_seconds=35)
        screen.inspect_now = AsyncMock(return_value=InspectionResult("confirmed", (ObservedRegion("document", "text_lines", .93),)))
        world = runtime.exploration.world
        world.update([Detection("chart", (.7,.4,.9,.8), .96, "bars"),
                      Detection("document", (.3,.4,.5,.8), .93, "text_lines")], clock(), display="SIM")
        screen.on_observation()
        screen.on_observation()
        clock.now += .5
        await runtime.tick()
        await runtime.thinking
        assert runtime.visual_reasoning.current() == ("inspect" if intent == "look_again" else intent)
        if intent == "look_again":
            assert runtime.visual_reasoning.review_outcome == "corroborated"
        proposal = screen.vision.choose_focus.await_args.args[0]
        assert [o["kind"] for o in proposal["options"]] == ["chart", "document"]
        assert "previous_observation" not in proposal
        assert runtime.cognition.provider.await_count == 0
        assert screen.inspect_now.await_count == int(intent == "look_again")
        # Complete the first short look, then let attention re-evaluate under the model's preference.
        first = runtime.exploration.active
        if first:
            for state in ("started", "completed"):
                await runtime.control("autonomy.result", {"id":first["id"], "status":state})
        clock.now += 7
        await runtime.tick()
        if intent == "give_space":
            assert not runtime.exploration.target
        else:
            assert world.objects[runtime.exploration.target].kind == "document"
        world.update([], clock(), display="SIM")
        assert runtime.visual_reasoning.current() is None
        assert not runtime.store.recent_screen_activity(OWNER)
        await runtime.close()

    asyncio.run(run())


def test_grant_ending_during_local_reasoning_invalidates_the_answer(tmp_path):
    async def run():
        runtime, _, clock, _ = prepare(tmp_path / "state.sqlite")
        screen = runtime.screen
        entered, finish = asyncio.Event(), asyncio.Event()
        async def choose(_):
            entered.set()
            await finish.wait()
            return dict(intention="ask", subject=0, hold_seconds=25)
        screen.state, screen.vision = "active", AsyncMock()
        screen.vision.choose_focus.side_effect = choose
        runtime.exploration.world.update([Detection("chart", (.1,.1,.4,.4), .91)], clock(), display="SIM")
        screen.on_observation()
        job = asyncio.create_task(runtime.cognition.decide(["observe"], visual_reasoning=runtime.visual_reasoning))
        await asyncio.wait_for(entered.wait(), 2)
        await screen.stop("revoked")
        finish.set()
        await job
        assert runtime.visual_reasoning.current() is None
        assert await runtime.cognition.decide(["observe"], visual_reasoning=runtime.visual_reasoning) is None
        await runtime.close()
    asyncio.run(run())
