"""Private inference entry point, executed by the voice pack's isolated Python."""
import json
from pathlib import Path
import sys

import soundfile as sf
import torch
from qwen_tts import Qwen3TTSModel
from safetensors.torch import load_file
from torch import nn
from torch.nn import functional as F


class Projection(nn.Module):
    def __init__(self, base, a, b, strength):
        super().__init__()
        self.base = base
        self.register_buffer("a", a.to(base.weight.device))
        self.register_buffer("b", b.to(base.weight.device))
        self.scale = 8 / 4 * strength

    def forward(self, x):
        delta = F.linear(F.linear(x, self.a.to(x.dtype)), self.b.to(x.dtype))
        return self.base(x) + delta * self.scale


def synthesize(root, request, output):
    torch.set_num_threads(4)
    cuda = torch.cuda.is_available()
    model = Qwen3TTSModel.from_pretrained(
        str(root / "base"), device_map="cuda:0" if cuda else "cpu", local_files_only=True,
        attn_implementation="sdpa", dtype=torch.bfloat16 if cuda else torch.float32,
    )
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
                projection = Projection(getattr(attention, name), weights.pop(key + ".a"),
                                        weights.pop(key + ".b"), request["strength"])
                setattr(attention, name, projection)
        if weights:
            raise ValueError("Unexpected adapter tensors")
    torch.manual_seed(request["seed"])
    text = request["text"]
    samples, rate = model.generate_voice_clone(
        text=text, language="Japanese", voice_clone_prompt=prompt, non_streaming_mode=True,
        temperature=.6, max_new_tokens=max(150, min(2048, len(text) * 8)),
    )
    sf.write(output, samples[0], rate, format="WAV", subtype="FLOAT")


if __name__ == "__main__":
    synthesize(Path(sys.argv[1]), json.load(sys.stdin), sys.argv[2])
