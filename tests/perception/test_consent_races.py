"""UI errors and stale consent callbacks must never keep capture or speech alive."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import numpy as np
import pytest

from services.core.agent import DesktopSession
from services.core.event_bus import EventBus
from services.perception.exploration import Exploration
from services.perception.session import ScreenAwareness
from services.perception.vision import SensitiveScene
from services.perception.world import FULL, Detection

SCOPE = {'operation':'start','source':'monitor','region':[0.,0.,1.,1.],'excluded_apps':[]}


def test_unreachable_renderer_still_releases_model_reader_and_voice():
    async def run():
        plan = Exploration(lambda:10., AsyncMock(side_effect=ConnectionError('peer left')), lambda *_:None)
        access = ScreenAwareness(plan, AsyncMock(), lambda:None)
        model, reader = AsyncMock(), AsyncMock()
        access.vision, access.portal, access.state = model, reader, 'active'
        plan.active = {'skill':'observe','id':'a'*32}
        try:
            await access.stop()
        except ConnectionError:
            pass  # Propagation to the session owner is separate from resource release.
        reader.close.assert_awaited_once()
        model.close.assert_awaited_once()

        session = DesktopSession(Mock(), Mock(), EventBus())
        session.autonomy = SimpleNamespace(close=AsyncMock(side_effect=ConnectionError('peer left')))
        session.voice.close = AsyncMock()
        session.tasks.close = AsyncMock()
        session._renderer_lease = Mock()
        session.turn = asyncio.create_task(asyncio.sleep(60))
        session._tool_worker = asyncio.create_task(asyncio.sleep(60))
        with pytest.raises(ConnectionError):
            await session.close()
        session._renderer_lease.close.assert_called_once()
        session.voice.close.assert_awaited_once()
        session.tasks.close.assert_awaited_once()
        assert session.turn.cancelled() and session._tool_worker.cancelled()
        session.gateway.close.assert_called_once()
    asyncio.run(run())


def test_old_lock_completion_cannot_override_a_new_share():
    async def run():
        panel = Mock()
        barrier, release, reopened = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def slow_close():
            barrier.set()
            await release.wait()

        class NewPortal:
            def __init__(self, on_revoke):
                self.region, self.display = FULL, 'BENCH'

            async def open(self, **_):
                self.state = 'active'

            async def frame(self):
                await asyncio.Future()

            async def close(self):
                self.state = 'off'

        async def notify(kind, **data):
            panel(data['state'])
            if data['state'] == 'active':
                reopened.set()

        plan = Exploration(lambda:10., AsyncMock(), lambda *_:None)
        access = ScreenAwareness(plan, notify, lambda:None, provider_factory=NewPortal,
                                 vision_factory=lambda:SimpleNamespace(installed=False,close=AsyncMock()))
        access.state, access.portal = 'active', AsyncMock()
        access.vision = SimpleNamespace(close=slow_close)
        old = asyncio.create_task(access._finish_revocation(access.generation,'locked'))
        await asyncio.wait_for(barrier.wait(),1)
        fresh = asyncio.create_task(access.configure(SCOPE))
        # Permit an implementation that serializes complete cleanup, as well as one using epochs.
        for _ in range(6):
            await asyncio.sleep(0)
        release.set()
        await asyncio.wait_for(asyncio.gather(fresh,old),1)
        await asyncio.wait_for(reopened.wait(),1)
        try:
            assert access.state == 'active' and panel.call_args.args == ('active',)
        finally:
            await access.stop()
    asyncio.run(run())


def test_sensitive_observation_aborts_outstanding_visual_question():
    async def run():
        plan = Exploration(lambda:10., AsyncMock(), lambda:None)
        drop = AsyncMock()
        access = ScreenAwareness(plan, AsyncMock(), lambda:None, on_drop=drop)
        plan.world.update([Detection('chart',FULL,.9)],9.,display='BENCH')
        access.state = 'active'
        portal = SimpleNamespace(state='active',region=FULL,display='BENCH')
        vision = SimpleNamespace(installed=True,detect=AsyncMock(side_effect=SensitiveScene()))
        await access._analyse(access.generation,portal,vision,np.zeros((16,16,3),np.uint8),FULL,10.,0.)
        assert not plan.world.objects
        drop.assert_awaited_once()
    asyncio.run(run())


def test_lock_between_buffer_delivery_and_inference_never_sends_pixels():
    async def run():
        locked = asyncio.Event()
        model = SimpleNamespace(installed=True,detect=AsyncMock(return_value=[]),close=AsyncMock())

        class Portal:
            region, display = FULL, 'BENCH'

            def __init__(self, on_revoke):
                self.on_revoke = on_revoke

            async def open(self, **_):
                self.state = 'active'

            async def frame(self):
                # A frame was available when the compositor signalled the lock.
                self.on_revoke('locked')
                return np.zeros((8,8,3),np.uint8)

            async def close(self):
                self.state = 'off'

        async def notify(_kind, **data):
            if data['state'] == 'locked':
                locked.set()

        plan = Exploration(lambda:10., AsyncMock(), lambda *_:None)
        access = ScreenAwareness(plan,notify,lambda:None,provider_factory=Portal,vision_factory=lambda:model)
        await access.configure(SCOPE)
        await asyncio.wait_for(locked.wait(),1)
        model.detect.assert_not_awaited()
        model.close.assert_awaited_once()
        assert not plan.world.objects
    asyncio.run(run())
