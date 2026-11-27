"""Two synthetic desktop windows for the opt-in real Qwen / KWin integration test."""
from dataclasses import asdict
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock

import numpy as np

from services.perception.pipewire_reader import project
from services.perception.session import ScreenAwareness
from services.perception.vision import LocalQwenVision, Scene
from services.perception.world import Detection, FULL, overlap, within


async def ground_chart(planner, output, work, model_dir, binary):
    # The private CPU worker never occupies the interactive desktop's GPU.
    launcher = work / "cpu-vision"
    launcher.write_text(f"#!{sys.executable}\nimport os, sys\n"
                        f"os.execv({binary!r}, [{binary!r}, *sys.argv[1:], '--device', 'none', "
                        "'--n-gpu-layers', '0', '--no-mmproj-offload'])\n")
    launcher.chmod(0o700)
    raw = []
    class TraceVision(LocalQwenVision):
        async def _observe(self, image, prompt, schema, max_tokens):
            data = await super()._observe(image, prompt, schema, max_tokens)
            if schema is Scene:
                raw.extend((d.kind, tuple(v/1000 for v in d.bbox)) for d in Scene.model_validate(data).objects)
            return data
    vision = TraceVision(directory=model_dir, binary=launcher)
    assert vision.installed
    scene = np.full((400, 680, 3), (117, 136, 144), np.uint8)
    windows = {"code_editor":(12, 17), "chart":(346, 203)}
    truth = {}
    with np.load(Path(__file__).parent/"fixtures/synthetic_screens.npz", allow_pickle=False) as inputs:
        for kind, (x, y) in windows.items():
            h, w = inputs[kind].shape[:2]
            scene[y:y+h, x:x+w] = inputs[kind]
            truth[kind] = (x / 680, y / 400, (x+w)/680, (y+h)/400)

    image, (w, h, x, y, cw, ch) = project(scene, (0., .02, 1., .96), [])
    portal = SimpleNamespace(state="active", display=output, region=(x/w, y/h, cw/w, ch/h))
    session = ScreenAwareness(planner, AsyncMock(), lambda: None)
    session.state = "active"
    try:
        # CPU inference has a dedicated test deadline. Grounding, including the
        # full-source privacy pass, uses the installed model and production code.
        await vision._start()
        vision.client.timeout = 180.
        await session._analyse(session.generation, portal, vision, image, FULL, planner.clock(), 0.)
    finally:
        await vision.close()
    assert session.measurements["model_results"] == 1 and session.measurements["fallbacks"] == 0, session.measurements
    found = [asdict(Detection(obj.kind, obj.bounds, obj.confidence, obj.appearance, obj.localized))
             for obj in planner.world.objects.values()]
    matches = {kind:max((overlap(o["bounds"], region) for o in found if o["kind"] == kind), default=0.)
               for kind, region in truth.items()}
    assert all(iou >= .50 for iou in matches.values()) and all(o["localized"] for o in found), (found, truth, matches)
    outer = (x/w,y/h,(x+cw)/w,(y+ch)/h)
    before = {kind:max((overlap(within(outer,bounds),region) for label,bounds in raw if label == kind),default=0.)
              for kind,region in truth.items()}
    return dict(truth=truth, found=found, raw_iou=before, iou=matches, inference_ms=session.measurements["last_model_ms"])
