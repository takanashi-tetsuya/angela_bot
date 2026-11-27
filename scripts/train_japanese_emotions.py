"""Fit four Luna emotion endpoints in the native Qwen 0.6B speaker space.

Run as python -m scripts.train_japanese_emotions in the Qwen training environment.
The desktop only needs the resulting 1024-float vectors. Training reads matched
Japanese sentences rendered in each style and uses the existing Luna speaker as
the neutral anchor. No inference-time voice conversion is required.
"""
from __future__ import annotations

import argparse
import json
import math
from pathlib import Path
import random
from tempfile import TemporaryDirectory
from time import monotonic
import unicodedata

from scripts.train_japanese_speaker import digest, loss, prepare


DIRECTIONS = {"happy": "joy", "sad": "sad", "angry": "ang", "surprised": "surprise"}
SPLITS = ("train", "validation", "test")
RANK_WEIGHT = 0.5
RANK_MARGIN = 0.02
RANK_TEMPERATURE = 0.05


def ranked_selection(validation, baseline):
    """Require both held-out objectives to improve on the generic directions."""
    margin = validation["mismatched_minus_matched_ce"]
    if validation["mean"] > baseline["mean"] or margin <= baseline["mismatched_minus_matched_ce"]:
        return math.inf
    return validation["mean"] - RANK_WEIGHT * margin


def paired_examples(manifest):
    """Validate independent sentence splits, matched targets and file hashes."""
    groups = {split: {} for split in SPLITS}
    sentences = {}
    checksums = set()
    for line in manifest.read_text(encoding="utf-8").splitlines():
        row = json.loads(line)
        split, style, text = row["split"], row["emotion"], row["text"]
        if split not in groups or row["language"] != "ja" or style not in {*DIRECTIONS, "neutral"}:
            raise ValueError("Expected labeled Japanese sentences for the five corpus conditions")
        if style != "neutral" and row["intensity"] != 1.0:
            raise ValueError("Emotion endpoints must use teacher intensity 1.0")
        key = "".join(c for c in unicodedata.normalize("NFKC", text) if c.isalnum())
        if not key or sentences.setdefault(key, split) != split:
            raise ValueError("A sentence cannot cross train, validation or test boundaries")
        wav = (manifest.parent / row["audio"]).resolve()
        if not wav.is_relative_to(manifest.parent.resolve()) or not wav.is_file():
            raise ValueError("Expected a corpus-local waveform")
        checksum = digest(wav)
        if checksum != row["sha256"] or checksum in checksums:
            raise ValueError("Duplicate or changed waveform")
        checksums.add(checksum)
        targets = groups[split].setdefault(key, {})
        if style in targets:
            raise ValueError("Duplicate style for a sentence")
        targets[style] = (text, wav)
    for sentences in groups.values():
        if not sentences or any(set(targets) != {*DIRECTIONS, "neutral"} for targets in sentences.values()):
            raise ValueError("Each split needs complete matched five-style sentences")
    return groups


def train(args):
    import numpy as np
    import torch
    from qwen_tts.core.models import Qwen3TTSForConditionalGeneration
    from transformers import Qwen2Tokenizer

    start_time = monotonic()
    if args.output.exists():
        raise FileExistsError(f"Choose a new output directory: {args.output}")
    if args.epochs < 1 or not math.isfinite(args.lr) or args.lr <= 0:
        raise ValueError("Epochs and learning rate must be positive")
    groups = paired_examples(args.manifest)
    torch.manual_seed(args.seed)
    torch.set_num_threads(4)
    randomizer = random.Random(args.seed)
    dtype = torch.bfloat16 if args.device == "cuda" else torch.float32
    model = Qwen3TTSForConditionalGeneration.from_pretrained(
        str(args.model.resolve()), local_files_only=True, dtype=dtype,
        attn_implementation="sdpa", device_map=args.device,
    ).eval().requires_grad_(False)
    talker = model.talker
    if model.config.tts_model_type != "custom_voice" or talker.config.hidden_size != 1024:
        raise ValueError("Expected the 0.6B Qwen3-TTS CustomVoice checkpoint")
    tokenizer = Qwen2Tokenizer.from_pretrained(str(args.model.resolve()), local_files_only=True)

    def read_vector(path):
        raw = np.frombuffer(path.read_bytes(), dtype="<f4").copy()
        if raw.shape != (1024,) or not np.isfinite(raw).all() or not raw.any():
            raise ValueError(f"Invalid Qwen speaker vector: {path}")
        return torch.from_numpy(raw).to(talker.device)

    base = read_vector(args.speaker)
    radius = base.norm()

    def normalize(vec):
        return vec * (radius / vec.norm().clamp_min(1e-8))

    # Match the existing native CLI's generic clone-emotion direction at full
    # intensity. This gives the comparison an emotion-aware baseline.
    initial = {style: normalize(base + 0.25 * radius * read_vector(args.directions / f"dir_{key}.bin"))
               for style, key in DIRECTIONS.items()}
    parameters = {style: torch.nn.Parameter(vector.clone()) for style, vector in initial.items()}
    optimizers = {style: torch.optim.Adam([vector], lr=args.lr) for style, vector in parameters.items()}
    examples = {split: [] for split in SPLITS}
    reserved_pair, reserved_hashes = [], {}
    with torch.no_grad():
        for split, sentences in groups.items():
            for targets in sentences.values():
                for style, (text, wav) in targets.items():
                    if style == "neutral":
                        continue  # Frozen reference voice, never refit the anchor.
                    example, pad = prepare(talker, tokenizer, model.speech_tokenizer, model.config,
                                           text, wav, torch)
                    examples[split].append((style, example))
        if args.preview_qa:
            # One pre-existing Japanese utterance absent from every study split.
            # Keep its two recordings out of optimization and checkpoint selection.
            qa = json.loads(args.preview_qa.read_text(encoding="utf-8"))
            recorded = {row["file"]: row for row in qa["samples"]}
            text = qa["references"]["ja"]
            key = "".join(c for c in unicodedata.normalize("NFKC", text) if c.isalnum())
            if any(key in group for group in groups.values()):
                raise ValueError("External evaluation must use a distinct sentence")
            for style in ("happy", "sad"):
                wav = args.preview_qa.parent / f"ja-{style}.wav"
                row = recorded[wav.name]
                if row["expected_text"] != text or row["sha256"] != digest(wav):
                    raise ValueError("Inconsistent external listening fixture")
                reserved_hashes[style] = row["sha256"]
                example, _ = prepare(talker, tokenizer, model.speech_tokenizer, model.config,
                                     text, wav, torch)
                reserved_pair.append((style, example))
    model.speech_tokenizer = None

    @torch.no_grad()
    def score(split, vectors):
        by_style = {style: [] for style in DIRECTIONS}
        for style, example in examples[split]:
            by_style[style].append(float(loss(talker, example, vectors[style], pad, torch)))
        means = {style: sum(values) / len(values) for style, values in by_style.items()}
        return {"mean": sum(means.values()) / len(means), "styles": means}

    @torch.no_grad()
    def compare_conditions(items, vectors):
        # Apply every emotion vector to each exact same recording. A lower
        # diagonal means its own conditioning better predicts those codes.
        rows = {expected: {candidate: [] for candidate in vectors} for expected in vectors}
        margins, matches = [], 0
        for expected, example in items:
            costs = {candidate: float(loss(talker, example, vec, pad, torch))
                     for candidate, vec in vectors.items()}
            for candidate, ce in costs.items():
                rows[expected][candidate].append(ce)
            mismatched = [ce for candidate, ce in costs.items() if candidate != expected]
            margins.append(sum(mismatched) / len(mismatched) - costs[expected])
            matches += min(costs, key=costs.get) == expected
        matrix = {row: {col: sum(values) / len(values) for col, values in entries.items()}
                  for row, entries in rows.items()}
        means = {style: matrix[style][style] for style in vectors}
        return {"mean": sum(means.values()) / len(means), "styles": means,
                "ce_by_target_and_condition": matrix, "matching_style_lowest_ce": matches,
                "mismatched_minus_matched_ce": sum(margins) / len(margins)}

    report = {
        "format": "1024 little-endian float32 values per full speaker endpoint (native --load-voice)",
        "architecture": "four separate normalized trainable speaker embeddings; neutral and all Qwen weights frozen",
        "metric": "utterance-mean codec0 CE + 0.5 * sampled residual-codebook CE",
        "seed": args.seed, "epochs": args.epochs, "learning_rate": args.lr, "device": args.device,
        "dtype": str(dtype), "pytorch": str(torch.__version__),
        "hardware": torch.cuda.get_device_name() if args.device == "cuda" else "CPU",
        "model_sha256": digest(args.model / "model.safetensors"),
        "base_sha256": digest(args.speaker), "manifest_sha256": digest(args.manifest),
        "generic_directions_sha256": {style: digest(args.directions / f"dir_{token}.bin")
                                      for style, token in DIRECTIONS.items()},
        "trainable_parameters": len(DIRECTIONS) * base.numel(), "trainable_backbone_parameters": 0,
        "examples": {split: len(items) for split, items in examples.items()},
        "baseline_validation": (compare_conditions(examples["validation"], initial)
                                if args.ranked else score("validation", initial)), "history": [],
    }
    if args.ranked:
        report["ranking"] = {"weight": RANK_WEIGHT, "margin": RANK_MARGIN, "temperature": RANK_TEMPERATURE,
                             "negative": "one incorrect style per recording, rotating each epoch",
                             "selection": "require CE <= baseline and gap > baseline; minimize CE - 0.5 * gap"}
    best_score = math.inf
    best = initial if args.ranked else None
    report["selected_epoch"] = 0
    styles = tuple(DIRECTIONS)
    for epoch in range(1, args.epochs + 1):
        order = list(examples["train"])
        randomizer.shuffle(order)
        for style, example in order:
            optimizers[style].zero_grad(set_to_none=True)
            voice = normalize(parameters[style])
            objective = loss(talker, example, voice, pad, torch)
            participating = [style]
            if args.ranked:
                offset = 1 + (epoch - 1) % (len(styles) - 1)
                other = styles[(styles.index(style) + offset) % len(styles)]
                optimizers[other].zero_grad(set_to_none=True)
                wrong = normalize(parameters[other])
                wrong_cost = loss(talker, example, wrong, pad, torch)
                ordering = (objective - wrong_cost + RANK_MARGIN) / RANK_TEMPERATURE
                objective = objective + RANK_WEIGHT * RANK_TEMPERATURE * torch.nn.functional.softplus(ordering)
                participating.append(other)
            objective = objective + 0.1 * (voice - initial[style]).square().sum() / radius.square()
            objective.backward()
            for member in participating:
                torch.nn.utils.clip_grad_norm_([parameters[member]], 1.0, error_if_nonfinite=True)
                optimizers[member].step()
        current = {style: normalize(vec.detach()) for style, vec in parameters.items()}
        validation = (compare_conditions(examples["validation"], current)
                      if args.ranked else score("validation", current))
        criterion = (ranked_selection(validation, report["baseline_validation"])
                     if args.ranked else validation["mean"])
        report["history"].append({"epoch": epoch, "validation": validation})
        print(f"epoch {epoch}, validation CE {validation['mean']:.5f}", flush=True)
        if criterion < best_score:
            best_score = criterion
            best = {style: vec.clone() for style, vec in current.items()}
            report["selected_epoch"] = epoch
    if best is None:
        raise ValueError("No finite validation objective")
    report["baseline_test"] = compare_conditions(examples["test"], initial)
    report["trained_test"] = compare_conditions(examples["test"], best)
    if reserved_pair:
        compared = {"generic": initial, "selected": best}
        if args.compare:
            if digest(args.compare / "base.bin") != report["base_sha256"]:
                raise ValueError("Comparison checkpoint must use the same base speaker")
            compared["previous"] = {style: read_vector(args.compare / f"{style}.bin") for style, _ in reserved_pair}
        report["independent_happy_sad_pair"] = {
            "fixture_sha256": reserved_hashes, "sentence": qa["references"]["ja"],
            "scores": {name: compare_conditions(reserved_pair, {style: voices[style] for style, _ in reserved_pair})
                       for name, voices in compared.items()},
        }
    report["delta_l2"] = {style: float((best[style] - vec).norm()) for style, vec in initial.items()}
    report["optimizer_steps"] = len(examples["train"]) * args.epochs
    if args.ranked:
        report["individual_adam_updates"] = 2 * report["optimizer_steps"]
    report["elapsed_seconds"] = round(monotonic() - start_time, 2)
    if args.device == "cuda":
        report["peak_torch_cuda_mib"] = round(torch.cuda.max_memory_allocated() / 2**20, 1)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    # Publish the entire bundle atomically. Keep previous voices and failed runs intact.
    with TemporaryDirectory(dir=args.output.parent) as work:
        bundle = Path(work) / "bundle"
        bundle.mkdir(mode=0o700)
        report["files"] = {}
        for name, vec in {"base": base, **best}.items():
            path = bundle / f"{name}.bin"
            raw = np.asarray(vec.detach().cpu(), dtype="<f4")
            if raw.shape != (1024,) or not np.isfinite(raw).all():
                raise ValueError(f"Non-finite or incomplete learned vector: {name}")
            path.write_bytes(raw.tobytes())
            report["files"][path.name] = digest(path)
        (bundle / "training.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
        bundle.rename(args.output)
    print(json.dumps({key: report[key] for key in ("trained_test", "baseline_test", "selected_epoch",
                                                    "delta_l2", "elapsed_seconds")}, indent=2))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("manifest", "model", "speaker", "directions", "output"):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument("--epochs", type=int, default=8)
    parser.add_argument("--lr", type=float, default=0.005)
    parser.add_argument("--seed", type=int, default=25071)
    parser.add_argument("--device", choices=["cuda", "cpu"], default="cuda")
    parser.add_argument("--ranked", action="store_true", help="add a matched-vs-wrong-style objective")
    parser.add_argument("--preview-qa", type=Path, help="evaluate an independent happy/sad preview pair after selection")
    parser.add_argument("--compare", type=Path, help="prior endpoint directory to include in the independent comparison")
    train(parser.parse_args())
