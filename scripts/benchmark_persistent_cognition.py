"""Deterministic offline synthetic benchmark for independent-time memory.

Run with python -m scripts.benchmark_persistent_cognition --episodes 200.
No model downloads, network, personal records, or external actions.
"""
from __future__ import annotations

import argparse
import json
import numpy as np

from services.mind.lab.memory import AssociationLab, CueEncoder


def evaluate(seed, episodes, width=16):
    rng = np.random.default_rng(seed)
    # Training observes a fixed representation transform, never episode associations.
    transform, _ = np.linalg.qr(rng.normal(size=(width, width)))
    y = rng.normal(size=(512, width))
    x = y @ transform + 0.03 * rng.normal(size=y.shape)
    encoders = {"learned": CueEncoder.fit(x, y),
                "identity": CueEncoder(np.eye(width)),
                "random": CueEncoder(rng.normal(size=(width, width)))}
    scores = {name: dict(complete=0, first=0, second=0, cases=0, all_eight=0)
              for name in encoders}
    for _ in range(episodes):
        keys, _ = np.linalg.qr(rng.normal(size=(width, width)))
        keys = keys[:4]
        cues = keys @ transform + 0.03 * rng.normal(size=keys.shape)
        terminals = rng.choice(2**20, size=2, replace=False)
        # Eight conditions change starting cue, intermediate binding, terminal binding.
        # Long-term rows have fresh keys and terminal values in every episode.
        correct = {name: True for name in encoders}
        for start in (0, 1):
            for link_flip in (0, 1):
                for val_flip in (0, 1):
                    for name, encoder in encoders.items():
                        core = AssociationLab(encoder, capacity=4)
                        for i in (0, 1):
                            core.write(str(i), keys[i], next_cue=cues[2 + (i ^ link_flip)])
                        for j in (0, 1):
                            core.write(str(j + 2), keys[j + 2], value=int(terminals[j ^ val_flip]))
                        core.start(cues[start])
                        core.tick()  # select the first association
                        # Serialize and restore mid-query: independent state, no input replay.
                        core = AssociationLab.restore(json.loads(json.dumps(core.snapshot())))
                        core.tick()
                        expected = int(terminals[start ^ link_flip ^ val_flip])
                        score = scores[name]
                        score["cases"] += 1
                        score["first"] += core.trace[:1] == [str(start)]
                        score["second"] += core.trace[1:] == [str(2 + (start ^ link_flip))]
                        passed = (core.answer == expected and core.trace == [str(start), str(2 + (start ^ link_flip))])
                        score["complete"] += passed
                        correct[name] &= passed
        for name in encoders:
            scores[name]["all_eight"] += correct[name]
    return {"seed": seed, "episodes": episodes, "conditions_per_episode": 8,
            "scores": scores}


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--episodes", type=int, default=200)
    p.add_argument("--seeds", type=int, nargs="+", default=[855211, 855239, 855251])
    args = p.parse_args()
    if not 1 <= args.episodes <= 10000 or not 1 <= len(args.seeds) <= 16:
        p.error("episodes or seed count outside supported limits")
    print(json.dumps([evaluate(s, args.episodes) for s in args.seeds], indent=2))


if __name__ == "__main__":
    main()
