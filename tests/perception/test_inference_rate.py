"""Run the production capture loop against bursts, inactivity and compositor revocation."""
import asyncio
from unittest.mock import AsyncMock, patch

import numpy as np

from scripts.benchmark_screen_awareness import ReplayLoop
from services.perception.exploration import Exploration
from services.perception.session import ScreenAwareness
from services.perception.vision import SensitiveScene
from services.perception.world import Detection, FULL

SCOPE = {'operation':'start','source':'monitor','region':[0.,0.,1.,1.],'excluded_apps':[]}


async def drive(frames, until, *, lock_at=None, outcomes=(), inspect=None, installed=lambda _:True,
                geometry_revisions=None, defer_model=None):
    loop = asyncio.get_running_loop()
    calls = []

    class Vision:
        @property
        def installed(self):
            return installed(loop.elapsed)

        async def detect(self, pixels, *, privacy_context):
            assert privacy_context.shape == (90,160,3)
            assert np.shares_memory(pixels, privacy_context)
            calls.append((loop.time(), pixels.copy()))
            if len(calls) <= len(outcomes):
                value = outcomes[len(calls)-1]
                if isinstance(value, Exception):
                    raise value
                if callable(value):
                    return await value()
                return value
            return []

        async def close(self):
            pass

    class Portal:
        region, display = FULL, 'SIM'

        def __init__(self, on_revoke):
            self.on_revoke = on_revoke

        async def open(self, **_):
            self.state = 'active'

        async def frame(self):
            if loop.elapsed not in frames:
                raise TimeoutError('the compositor has no new buffer')
            if geometry_revisions is not None:
                self.geometry_revision = geometry_revisions[loop.elapsed]
            return frames[loop.elapsed].copy()

        async def close(self):
            self.state = 'off'

    plan = Exploration(loop.time, AsyncMock(), lambda *_:None)
    grant = ScreenAwareness(plan, AsyncMock(), lambda:None, provider_factory=Portal, vision_factory=Vision)
    if defer_model:
        grant.defer_model = lambda: defer_model(loop.elapsed)
    await grant.configure(SCOPE)
    try:
        for t in range(until+1):
            loop.elapsed = t
            if t == lock_at:
                assert grant._batch.pixels is not None
                grant.portal.on_revoke('locked')
                assert grant._batch.pixels is None and grant._batch.dirty is None
            for _ in range(6):
                await asyncio.sleep(0)
            if inspect:
                inspect(t,grant)
        if lock_at is not None:
            assert grant.state == 'locked'
        return calls
    finally:
        await grant.stop()
        assert not grant._sensitive and grant._batch.pixels is None
        assert grant.portal is None and grant.vision is None


def partial_frames():
    first = np.zeros((90,160,3),np.uint8)
    a = first.copy()
    a[10:24,13:34] = 70
    b = a.copy()
    b[60:72,115:132] = 140
    return {0:first, 1:a, 2:b}


def test_small_changes_merge_and_flush_last_buffer_without_new_frames():
    with asyncio.Runner(loop_factory=ReplayLoop) as runner:
        calls = runner.run(drive(partial_frames(), 30))
    assert [when for when, _ in calls] == [0,5]
    crop = calls[-1][1]
    assert crop.shape[0] < 90 and crop.shape[1] < 160
    assert np.any(crop == 70) and np.any(crop == 140)


def test_voice_turn_defers_vision_and_resumes_from_latest_authorized_frame():
    frames = partial_frames()
    with asyncio.Runner(loop_factory=ReplayLoop) as runner:
        calls = runner.run(drive(frames, 18, defer_model=lambda t: t < 7))
    assert [t for t, _ in calls] == [7]
    assert np.array_equal(calls[0][1], frames[2])


def test_raw_geometry_change_cancels_old_step_and_rebuilds_identical_scene():
    image = np.zeros((90,160,3), np.uint8)
    chart = Detection("chart", (.2,.3,.8,.9), .95)
    old = []

    def inspect(t, grant):
        plan = grant.exploration
        if t == 0:
            grant.on_drop = AsyncMock()
            old.append(next(iter(plan.world.objects)))
            plan.target = old[0]
            plan.active = {"id":"a"*32, "skill":"observe"}
        elif t == 1:
            assert not plan.world.objects and plan.target is None and plan.active is None
            plan.publish.assert_any_await("autonomy.cancel", id="a"*32)
            assert not plan.receipt({"id":"a"*32, "status":"completed"})
            grant.on_drop.assert_awaited_once()
        elif t == 5:
            assert old[0] not in plan.world.objects
            assert [obj.kind for obj in plan.world.objects.values()] == ["chart"]

    with asyncio.Runner(loop_factory=ReplayLoop) as runner:
        calls = runner.run(drive({0:image,1:image}, 6, outcomes=[[chart],[chart]],
                                 geometry_revisions={0:0,1:1}, inspect=inspect))
    assert [t for t,_ in calls] == [0,5]
    assert np.array_equal(calls[0][1], calls[1][1])


def test_noisy_screen_has_lower_rate_and_finishes_with_latest_frame():
    frames = {t: np.full((90,160,3), 20+40*(t%5), np.uint8) for t in range(30)}
    with asyncio.Runner(loop_factory=ReplayLoop) as runner:
        calls = runner.run(drive(frames, 75))
    assert [when for when, _ in calls] == [0,12,24,36]
    assert np.array_equal(calls[-1][1],frames[29])


def test_revoke_drops_pending_pixels_before_the_throttle_deadline():
    with asyncio.Runner(loop_factory=ReplayLoop) as runner:
        calls = runner.run(drive(partial_frames(),30,lock_at=3))
    assert [when for when, _ in calls] == [0]


def test_bounded_model_retry_can_use_the_last_active_buffer():
    frames = {0:partial_frames()[0]}
    with asyncio.Runner(loop_factory=ReplayLoop) as runner:
        calls = runner.run(drive(frames, 60, outcomes=[OSError()]))
    assert [when for when, _ in calls] == [0,20]
    assert np.array_equal(calls[-1][1], frames[0])


def test_flagged_scene_rejects_layout_until_successful_full_recheck():
    frames = partial_frames()
    frames[6] = frames[2].copy()
    frames[6][62:78,123:149] = 216
    frames[31] = frames[6].copy()
    frames[31][55:68,85:98] = 180
    chart = Detection('chart', (.02,.05,.25,.3), .95)

    def inspect(t, grant):
        if 0 <= t < 25:
            assert grant._sensitive and not grant.exploration.world.objects
            assert grant.detail == '敏感畫面已略過'
        elif t == 25:
            assert not grant._sensitive
            assert [obj.kind for obj in grant.exploration.world.objects.values()] == ['chart']

    with patch('services.perception.session.layout_regions') as layout, asyncio.Runner(loop_factory=ReplayLoop) as runner:
        calls = runner.run(drive(frames,31, outcomes=[SensitiveScene(),OSError(),[chart]],inspect=inspect))
        layout.assert_not_called()
    assert [t for t,_ in calls] == [0,5,25,31]
    # A minor edit, a failed full recheck, then the latest full crop on recovery.
    assert all(pixels.shape == (90,160,3) for _,pixels in calls[:3])
    assert np.array_equal(calls[2][1],frames[6])
    # After clearance the model can localize a partial update again. Its privacy
    # input remains the *full authorized frame*, as checked by the stub in drive().
    assert calls[3][1].shape[0] < 90 and calls[3][1].shape[1] < 160


def test_flagged_scene_stays_private_if_model_disappears_then_grant_is_revoked():
    def inspect(t,grant):
        if t < 15:
            assert grant._sensitive and not grant.exploration.world.objects
        else:
            assert not grant._sensitive and grant._batch.pixels is None
    with patch('services.perception.session.layout_regions') as layout, asyncio.Runner(loop_factory=ReplayLoop) as runner:
        calls = runner.run(drive(partial_frames(),30, lock_at=15, outcomes=[SensitiveScene()],
                                 installed=lambda t:t < 1, inspect=inspect))
        layout.assert_not_called()
    assert [t for t,_ in calls] == [0]


def test_slow_sensitive_recheck_backs_off_from_failure_time():
    async def slow_failure():
        await asyncio.sleep(30)
        raise TimeoutError
    with patch('services.perception.session.layout_regions') as layout, asyncio.Runner(loop_factory=ReplayLoop) as runner:
        calls = runner.run(drive(partial_frames(),60,outcomes=[SensitiveScene(),slow_failure,[]]))
        layout.assert_not_called()
    assert [t for t,_ in calls] == [0,5,55]
