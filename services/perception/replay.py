"""Generate an offline Playground trace using the same attention and embodied planner as the desktop."""
import argparse
import asyncio
import json
from pathlib import Path
from random import Random

from .attention import SKILLS
from .exploration import Exploration
from .world import Detection


async def scenario(seed=4):
    rng = Random(seed)
    now, frames = 0., []
    def emit(kind, data):
        frames.append({"at":round(now, 3), "kind":kind, "data":data})
    async def publish(kind, **data):
        emit(kind.removeprefix("autonomy."), data)
    plan = Exploration(lambda:now, publish, lambda *_:None, id_factory=lambda:f"{rng.getrandbits(128):032x}")
    plan.skills = set(SKILLS)
    def scene(detections):
        plan.world.update(detections, now, display="SIM-1")
        emit("objects", {"display":"SIM-1","objects":[{"id":o.id,"kind":o.kind,"box":o.bounds,"confidence":o.confidence}
                                                        for o in plan.world.objects.values()]})
    scene([])
    now = 1.
    scene([Detection("chart",(.55,.50,.91,.82),.93), Detection("document",(.04,.05,.46,.90),.75)])
    startled = False
    for _ in range(25):
        target = plan.candidate("curious", "survey", False)
        if not await plan.drive(target):
            break
        msg = plan.active
        plan.receipt({"id":msg["id"],"status":"started"})
        now += min(msg["duration"],2.)
        if msg["skill"] == "crouch_and_examine" and not startled:
            emit("touch",{"kind":"tap","reaction":"startled","focused":True})
            await plan.interrupt("touch")
            startled = True
            now += 3.
            continue
        plan.receipt({"id":msg["id"],"status":"completed"})
        proposal = plan.initiative() if plan.target is None else None
        if proposal:
            emit("speech", {"intent":proposal.intent})
            plan.delivered(proposal)
            break
        now += .1
    return {"version":1, "frames":frames}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--seed", type=int, default=4)
    args = parser.parse_args()
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(asyncio.run(scenario(args.seed)),ensure_ascii=False,indent=2)+"\n")
