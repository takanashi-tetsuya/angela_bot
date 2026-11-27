"""Compare synthetic Japanese samples with their Luna RVC teacher, offline on CPU.

Needs Praat-Parselmouth, SpeechBrain 1.0, Torch and the pinned public ECAPA weights.
The report contains acoustic measurements only. No microphone or playback is used.
"""
import argparse
import hashlib
import json
from math import gcd
from pathlib import Path

import numpy as np
import parselmouth
import soundfile as sf
import torch
from scipy.signal import resample_poly
from speechbrain.lobes.features import Fbank
from speechbrain.lobes.models.ECAPA_TDNN import ECAPA_TDNN
from speechbrain.processing.features import InputNormalization


WEIGHTS_SHA256 = "0575cb64845e6b9a10db9bcb74d5ac32b326b8dc90352671d345e2ee3d0126a2"


@torch.inference_mode()
def evaluate(directory: Path, weights: Path, references: Path):
    with weights.open("rb") as file:
        if hashlib.file_digest(file, "sha256").hexdigest() != WEIGHTS_SHA256:
            raise ValueError("Unexpected ECAPA checkpoint")
    torch.set_num_threads(2)
    # Configuration from speechbrain/spkrec-ecapa-voxceleb, revision 0f99f2d.
    bank = Fbank(n_mels=80)
    normalizer = InputNormalization(norm_type="sentence", std_norm=False)
    encoder = ECAPA_TDNN(input_size=80, channels=[1024, 1024, 1024, 1024, 3072],
                         kernel_sizes=[5, 3, 3, 3, 1], dilations=[1, 2, 3, 4, 1],
                         attention_channels=128, lin_neurons=192).eval()
    encoder.load_state_dict(torch.load(weights, weights_only=True, map_location="cpu"))

    def measure(path):
        signal, rate = sf.read(path, dtype="float32")
        if signal.ndim != 1 or not np.isfinite(signal).all():
            raise ValueError(f"Invalid mono waveform: {path.name}")
        pitch = parselmouth.Sound(signal, sampling_frequency=rate).to_pitch(
            time_step=0.01, pitch_floor=75, pitch_ceiling=650).selected_array["frequency"]
        voiced = pitch[pitch > 0]
        if not len(voiced):
            raise ValueError(f"No voiced frames: {path.name}")
        divisor = gcd(rate, 16000)
        audio = resample_poly(signal, 16000 // divisor, rate // divisor)
        feats = normalizer(bank(torch.from_numpy(audio)[None]), torch.ones(1))
        vector = torch.nn.functional.normalize(encoder(feats).flatten(), dim=0)
        return float(np.median(voiced)), vector

    report = json.loads((directory / "results.json").read_text())
    exemplars = []
    for line in references.read_text().splitlines():
        item = json.loads(line)
        if item["split"] == "train" and item["emotion"] == "neutral" and item["text"] != report["text"]:
            _, vector = measure(references.parent / item["audio"])
            exemplars.append(vector)
    if not exemplars:
        raise ValueError("Need neutral Luna examples with different text")
    reference = torch.nn.functional.normalize(torch.stack(exemplars).mean(0), dim=0)
    groups = {}
    for row in report["samples"]:
        if row["repeat"] != 1 or row["mode"] == "warm-rvc":
            continue
        modes = groups.setdefault(row["emotion"], {})
        modes[row["mode"]] = row["file"]
        if "source_file" in row:
            modes["preset"] = row["source_file"]
    results = {}
    for emotion, files in groups.items():
        measurements = {mode: measure(directory / name) for mode, name in files.items()}
        if set(measurements) != {"preset", "cold-rvc", "direct"}:
            raise ValueError(f"Missing comparison for {emotion}")
        teacher = measurements["cold-rvc"][1]
        results[emotion] = {
            mode: {"file": files[mode], "voiced_f0_median_hz": round(pitch, 1),
                   "cosine_to_same_text_teacher": round(float(teacher @ vector), 4),
                   "cosine_to_other_text_luna_centroid": round(float(reference @ vector), 4)}
            for mode, (pitch, vector) in measurements.items()
        }
    return {"text": report["text"], "reference_examples": len(exemplars),
            "comparison": "SpeechBrain ECAPA cosine on synthetic speech; higher means closer in this model.",
            "weights_sha256": WEIGHTS_SHA256, "results": results}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("benchmark", type=Path)
    parser.add_argument("--weights", type=Path, required=True)
    parser.add_argument("--references", type=Path, required=True)
    args = parser.parse_args()
    print(json.dumps(evaluate(args.benchmark, args.weights, args.references), ensure_ascii=False, indent=2))
