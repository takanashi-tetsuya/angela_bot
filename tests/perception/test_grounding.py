import asyncio
from unittest.mock import AsyncMock

import numpy as np

from services.perception.attention import SKILLS, examination
from services.perception.exploration import Exploration
from services.perception.grounding import corroborate
from services.perception.world import Detection, DesktopWorld, overlap


def test_reordered_resized_windows_with_different_background():
    rgb = np.full((180, 260, 3), [91,65,89], np.uint8)
    rgb[12:72, 16:96] = [215, 215, 215]
    rgb[23:69:7, 22:90] = [43, 72, 40]
    rgb[69:165, 133:244] = [28, 25, 32]
    rgb[78:158:8, 143:227] = [105, 139, 113]
    guesses = [Detection("chart", (.04,.10,.42,.55),.90), Detection("code_editor", (.49,.36,.91,.99),.90)]
    fixed = corroborate(rgb, guesses)
    for d, expected in zip(fixed, [(16/260,12/180,96/260,72/180), (133/260,69/180,244/260,165/180)]):
        assert d.localized and overlap(d.bounds, expected) > .99


def test_nested_or_unbounded_regions_allow_observation_only():
    rgb = np.full((100,160,3), 180, np.uint8)
    rgb[15:90,25:131] = 72
    rgb[53:88,60:128] = 246
    rgb[57:85:5,64:125] = 81
    guesses = [Detection("document", (.12,.1,.85,.95),.9), Detection("chart", (.34,.47,.84,.88),.91)]
    uncertain = corroborate(rgb, guesses)
    assert not any(d.localized for d in uncertain)
    world = DesktopWorld()
    world.update(uncertain, 100, display="SIM")
    for obj in world.objects.values():
        assert examination(obj, SKILLS, world.display) == ["observe", "return_to_idle"]
    noise = np.random.default_rng(712).integers(0,256,rgb.shape,dtype=np.uint8)
    assert all(not d.localized for d in corroborate(noise, guesses))


def test_lost_localization_with_same_center_cancels_an_in_progress_approach():
    async def run():
        send = AsyncMock()
        plan = Exploration(lambda:100,send,lambda *_:None)
        plan.skills = {"approach","observe","return_to_idle"}
        d = Detection("chart", (.7,.5,.9,.8),.92)
        plan.world.update([d],100,display="SIM")
        obj, = plan.world.objects.values()
        assert await plan.drive(obj)
        for status in ("started","completed"):
            assert plan.receipt(dict(id=plan.active["id"],status=status))
        assert await plan.drive(obj) and plan.active["skill"] == "approach"
        plan.world.update([Detection(d.kind,d.bounds,d.confidence,localized=False)],100,display="SIM")
        assert not await plan.drive(obj) and not plan.active
        assert send.await_args.args == ("autonomy.cancel",)
    asyncio.run(run())
