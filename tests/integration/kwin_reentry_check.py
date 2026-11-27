"""Exercise recovery using only the private bridge of the nested test compositor."""
import asyncio
import json
from math import dist

from services.desktop_bridge.motion import Rect, STEP


async def check_reentry(work, bridges):
    pet, other = bridges
    before = len(pet.frames)
    other_frames = list(other.frames)
    observed = pet.last_observation
    frame = Rect.parse(observed['frame'])
    area = Rect.parse(observed['area'])
    screen = Rect.parse(observed['output']['geometry'])
    entry_x, entry_y = area.entry_point(frame)
    assert not area.contains(frame) and abs(frame.x-entry_x) > 24

    async def wait_status(ticket, status):
        async with asyncio.timeout(13):
            while pet._status != f'{ticket} {status}':
                if pet._status.startswith(f'{ticket} ') and pet._status.split()[1] in {'interrupted','unavailable'}:
                    raise AssertionError(pet._status)
                await asyncio.sleep(.03)

    # Each negative case is delivered through KWin's actual D-Bus polling loop.
    await asyncio.sleep(max(0,pet._walk.last_request + 5.1 - asyncio.get_running_loop().time()))
    (pet.directory/'walk').write_text('walk 901')
    await wait_status(901,'unavailable')
    dx = entry_x - frame.x
    target_x = entry_x + frame.w + 34 if dx > 0 else entry_x - 34
    target = {'ticket':902,'display':'unmapped','x':(target_x-screen.x)/screen.w,
              'y':(entry_y+frame.h*.43-screen.y)/screen.h}
    (pet.directory/'approach').write_text(json.dumps(target))
    await wait_status(902,'unavailable')
    assert len(pet.frames) == before
    target.update(ticket=903, display=observed['output']['name'])
    (pet.directory/'approach').write_text(json.dumps(target))
    await wait_status(903,'completed')
    assert other.frames == other_frames
    points = [Rect.parse(row) for row in pet.frames[before-1:]]
    assert points[0] == frame and area.contains(points[-1])
    assert pet.observed_surface()['display'] == target['display'] and not pet.observed_surface()['masks']
    recovery = 0
    max_step = 0.
    for prev, new in zip(points,points[1:]):
        distance = dist((prev.x,prev.y),(new.x,new.y))
        max_step = max(max_step,distance)
        assert 0 < distance <= STEP + 1e-5
        if area.contains(prev):
            assert area.contains(new)
        else:
            # The seam crosses X only. Y cannot change before the pet fits fully on this output.
            recovery += 1
            assert new.y == prev.y
            assert abs(new.x-entry_x) < abs(prev.x-entry_x)
    assert recovery >= 3
    (work/'reentry.json').write_text(json.dumps({'display':target['display'], 'inward_steps':recovery,
            'initial_x':frame.x, 'entry_x':entry_x, 'final_x':points[-1].x, 'max_step':max_step}))
