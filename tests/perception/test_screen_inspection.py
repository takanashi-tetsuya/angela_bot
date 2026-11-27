import asyncio
from contextlib import asynccontextmanager
from dataclasses import asdict
from unittest.mock import AsyncMock, Mock

import numpy as np
import pytest

from services.perception.exploration import Exploration
from services.perception.session import ScreenAwareness
from services.perception.vision import SensitiveScene
from services.perception.world import Detection, FULL


SCOPE = dict(operation="start", source="window", region=FULL, excluded_apps=[])
FRAME = np.full((80, 140, 3), 79, np.uint8)
CHART = Detection("chart", (.1,.2,.6,.8), .94, "bars")
EDITOR = Detection("code_editor", (.1,.2,.8,.9), .93, "syntax")


@asynccontextmanager
async def source(detect):
    frames, active = asyncio.Queue(), asyncio.Event()

    class Portal:
        region, display = FULL, "SIM"

        def __init__(self, on_revoke):
            self.revoke = on_revoke

        async def open(self, **_):
            self.state = "active"

        async def frame(self):
            return await frames.get()

        async def close(self):
            self.state = "off"

    class Vision:
        installed = True
        async def close(self):
            pass

    model = Vision()
    model.detect = AsyncMock(side_effect=detect)
    planner = Exploration(asyncio.get_running_loop().time, AsyncMock(), Mock())
    async def notify(kind, **payload):
        if payload.get("state") == "active":
            active.set()
    screen = ScreenAwareness(planner, notify, lambda:None, provider_factory=Portal, vision_factory=lambda:model)
    screen.MODEL_INTERVAL = screen.FRAME_INTERVAL = .002
    screen.on_observation = Mock()
    assert (await screen.inspect_now()).state == "not_shared"
    await screen.configure(SCOPE)
    try:
        await asyncio.wait_for(active.wait(), 1.)
        yield screen, frames, model
    finally:
        await screen.stop()


def test_explicit_look_reclassifies_static_frame_and_joins_concurrent_requests():
    async def run():
        async with source([[CHART], [EDITOR]]) as (screen, frames, vision):
            await frames.put(FRAME.copy())
            while screen.on_observation.call_count == 0:
                await asyncio.sleep(.002)
            assert [obj.kind for obj in screen.exploration.world.objects.values()] == ["chart"]
            # Background VLM yields to this turn. The user's explicit visual
            # question still gets a new full-source result from the single reader.
            screen.defer_model = lambda: True
            first = asyncio.create_task(screen.inspect_now(1.))
            second = asyncio.create_task(screen.inspect_now(1.))
            await asyncio.sleep(0)
            await frames.put(FRAME.copy())
            a, b = await asyncio.gather(first, second)
            assert a == b and a.state == "confirmed" and vision.detect.await_count == 2
            assert [asdict(row) for row in a.objects] == [{"kind":"code_editor", "appearance":"syntax",
                                                           "confidence":.93}]
            assert screen.on_observation.call_count == 2 and not screen.inspection_pending
            for call in vision.detect.await_args_list:
                assert call.args[0].shape == call.kwargs["privacy_context"].shape == FRAME.shape
    asyncio.run(asyncio.wait_for(run(), 3.))


@pytest.mark.parametrize(("result", "state"), [
    (SensitiveScene("account_login"), "sensitive"),
    (SensitiveScene("uncertain"), "unconfirmed"),
    (ValueError("invalid structured response"), "unconfirmed"),
    (OSError("model is down"), "unavailable"),
    ([Detection("image", FULL, .55)], "unconfirmed"),
])
def test_no_private_or_low_confidence_evidence_in_explicit_answer(result, state):
    async def run():
        async with source([result]) as (screen, frames, _):
            task = asyncio.create_task(screen.inspect_now(1.))
            await asyncio.sleep(0)
            await frames.put(FRAME.copy())
            answer = await task
            assert answer.state == state and not answer.objects
            if isinstance(result, Exception):
                screen.on_observation.assert_not_called()
    asyncio.run(run())


def test_one_targeted_look_keeps_the_full_privacy_context():
    async def run():
        panel = Detection("panel", (.2,.25,.8,.75), .81, "controls")
        async with source([[panel], [CHART]]) as (screen, frames, vision):
            task = asyncio.create_task(screen.inspect_now(1.))
            await asyncio.sleep(0)
            await frames.put(FRAME.copy())
            answer = await task
            assert answer.state == "confirmed" and any(o.kind == "chart" for o in answer.objects)
            first, second = vision.detect.await_args_list
            assert second.kwargs["privacy_context"] is first.kwargs["privacy_context"]
            assert second.args[0].shape == (40,84,3)
            assert np.shares_memory(second.args[0], first.args[0])
    asyncio.run(run())


def test_revoke_during_inspection_rejects_late_inference_and_pending_waiters():
    async def run():
        started = asyncio.Event()
        async def slow(*_, **kw):
            started.set()
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                return [EDITOR]
        async with source(slow) as (screen, frames, _):
            task = asyncio.create_task(screen.inspect_now(1.))
            await asyncio.sleep(0)
            await frames.put(FRAME.copy())
            await asyncio.wait_for(started.wait(), 1.)
            screen.portal.revoke("locked")
            answer = await task
            assert answer.state == "not_shared" and not answer.objects
            assert not screen.inspection_pending
            screen.on_observation.assert_not_called()
    asyncio.run(run())


def test_no_frame_or_model_returns_unavailable_and_releases_request():
    async def run():
        async with source([]) as (screen, _, vision):
            assert (await screen.inspect_now(.01)).state == "unavailable"
            vision.installed = False
            assert (await screen.inspect_now(1)).state == "unavailable"
            assert not screen.inspection_pending
            vision.detect.assert_not_called()
    asyncio.run(run())


def test_cancelling_only_caller_stops_explicit_model_request_and_preserves_grant():
    async def run():
        entered, cancelled = asyncio.Event(), asyncio.Event()
        async def delayed(*_, **kw):
            entered.set()
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                cancelled.set()
                return [EDITOR]  # A late classification must not enter memory.
        async with source(delayed) as (screen, frames, vision):
            task = asyncio.create_task(screen.inspect_now(2.))
            await asyncio.sleep(0)
            await frames.put(FRAME.copy())
            await asyncio.wait_for(entered.wait(), 1.)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            await asyncio.wait_for(cancelled.wait(), 1.)
            assert not screen.inspection_pending and screen.state == "active"
            assert not screen.exploration.world.objects
            screen.on_observation.assert_not_called()
            vision.detect.side_effect = None
            vision.detect.return_value = [CHART]
            retry = asyncio.create_task(screen.inspect_now(1.))
            await asyncio.sleep(0)
            await frames.put(FRAME.copy())
            assert (await retry).objects[0].kind == "chart"
    asyncio.run(run())
