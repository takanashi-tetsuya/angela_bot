"""Stellar inference, run by the voice pack's own Python (never imported by Angela).

Usage: python -I -B stellar_worker.py PACK_DIR OUTPUT.wav < style-and-text.json
Writes mono 16-bit PCM WAV at the model's rate.
"""
import json
import sys
from pathlib import Path

import numpy as np
import soundfile as sf
import torch
from qwen_tts import Qwen3TTSModel
from safetensors.torch import load_file
from torch import nn
from torch.nn import functional as F


class LowRank(nn.Module):
    def __init__(self, base, a, b, strength):
        super().__init__()
        self.base = base
        self.register_buffer("a", a.to(base.weight.device))
        self.register_buffer("b", b.to(base.weight.device))
        self.scale = 2 * strength

    def forward(self, x):
        return self.base(x) + F.linear(F.linear(x, self.a.to(x.dtype)), self.b.to(x.dtype)) * self.scale


def main(root: Path, request: dict, output: Path) -> None:
    torch.set_num_threads(4)
    cuda = torch.cuda.is_available()
    model = Qwen3TTSModel.from_pretrained(str(root / "base"), device_map="cuda:0" if cuda else "cpu",
                                          local_files_only=True, attn_implementation="sdpa",
                                          dtype=torch.bfloat16 if cuda else torch.float32)
    model.model.requires_grad_(False)
    model.model.eval()
    prompt = model.create_voice_clone_prompt(ref_audio=str(root / request["reference"]),
                                             ref_text=request["transcript"], x_vector_only_mode=False)
    if "adapter" in request:
        weights = load_file(str(root / request["adapter"]))
        layers = model.model.talker.model.layers
        for i in range(len(layers) - 6, len(layers)):
            attention = layers[i].self_attn
            for name in ("q_proj", "v_proj"):
                key = f"layers.{i}.{name}"
                setattr(attention, name, LowRank(getattr(attention, name), weights.pop(key + ".a"),
                                                 weights.pop(key + ".b"), float(request["strength"])))
        if weights:
            raise ValueError("unexpected adapter tensors")
    torch.manual_seed(int(request["seed"]))
    text = request["text"]
    samples, rate = model.generate_voice_clone(text=text, language="Japanese", voice_clone_prompt=prompt,
                                               non_streaming_mode=True, temperature=0.6,
                                               max_new_tokens=max(150, min(2048, len(text) * 8)))
    audio = np.asarray(samples[0], dtype=np.float32)
    peak = float(np.max(np.abs(audio))) if audio.size else 0.0
    if not peak or not np.isfinite(audio).all():
        raise ValueError("Stellar produced silent or invalid audio")
    # Keep relative levels; only scale down a clip that would clip in 16 bits.
    pcm = np.rint(audio / max(1.0, peak) * 32767).clip(-32768, 32767).astype("<i2")
    sf.write(output, pcm, rate, format="WAV", subtype="PCM_16")


if __name__ == "__main__":
    main(Path(sys.argv[1]), json.load(sys.stdin), Path(sys.argv[2]))
