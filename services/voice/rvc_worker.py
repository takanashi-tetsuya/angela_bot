"""Entry point for the isolated, offline RVC Python environment."""

import os
from pathlib import Path
import sys


def conversation(model: Path, workspace: Path, index_rate: float, rms_mix: float) -> int:
    """Use upstream's converter on fixed, private session paths until the owner disconnects."""
    # RVC and some native libraries print to stdout. Reserve the original pipe
    # for framed protocol replies before importing them.
    replies = os.fdopen(os.dup(1), "wb", buffering=0)
    os.dup2(2, 1)
    import numpy as np
    import soundfile as sf
    import torch
    from infer.cli import create_config
    from infer.vc.modules import VC

    os.environ["weight_root"] = str(model)
    vc = VC(create_config())
    vc.get_vc("luna.pth")
    index = str(model / "luna.index")

    def render(source):
        torch.manual_seed(int(os.environ["ANGELA_RVC_SEED"]))
        _, result = vc.vc_single(0, str(source), 0, "rmvpe", index, index_rate, 0, rms_mix, .33)
        if result is None or result[0] != 40000 or result[1] is None:
            raise RuntimeError("Luna did not produce 40 kHz audio")
        return result[1]

    # Exercise upstream's lazy HuBERT, RMVPE and feature dispatch on synthetic
    # audio. The first real phrase then uses the same kernels as later phrases.
    tone = workspace / "warmup.wav"
    try:
        t = np.arange(8000) / 16000
        sf.write(tone, .04 * np.sin(2 * np.pi * 190 * t), 16000, subtype="PCM_16")
        render(tone)
    finally:
        tone.unlink(missing_ok=True)
    replies.write(b"ready\n")
    for command in sys.stdin.buffer:
        if command != b"C\n":
            return 2
        audio = render(workspace / "qwen.wav")
        sf.write(workspace / "luna.wav", audio, 40000, subtype="PCM_16")
        del audio
        replies.write(b"done\n")
    return 0


def main() -> int:
    # The controller selects the installed upstream checkout as this process's cwd.
    sys.path.insert(0, str(Path.cwd()))
    if sys.argv[1:2] == ["--conversation"]:
        return conversation(Path(sys.argv[2]), Path(sys.argv[3]), float(sys.argv[4]), float(sys.argv[5]))
    import torch
    from infer.cli import main as upstream_main

    torch.manual_seed(int(os.environ["ANGELA_RVC_SEED"]))
    return upstream_main()


if __name__ == "__main__":
    raise SystemExit(main())
