"""Fit a 0.6B Qwen CustomVoice speaker vector from private Japanese speech targets.

Run separately from the desktop using the official qwen-tts training environment.
Only the speaker parameter participates in Adam updates. The binary output is a
little-endian float32 vector accepted by the native Qwen CLI's --load-voice.
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import random
import tempfile


def digest(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def corpus(manifest):
    from unicodedata import normalize

    examples, texts, hashes = [], set(), set()
    for line in manifest.read_text().splitlines():
        row = json.loads(line)
        wav = (manifest.parent / row["audio"]).resolve()
        if not wav.is_relative_to(manifest.parent.resolve()) or not wav.is_file():
            raise ValueError("Expected a local corpus waveform")
        if row.get("language") != "ja" or row["split"] not in {"train", "validation", "test"}:
            raise ValueError("Expected labeled Japanese training, validation and test splits")
        signature = "".join(c for c in normalize("NFKC", row["text"]) if c.isalnum())
        checksum = digest(wav)
        if not signature or signature in texts or checksum in hashes:
            raise ValueError("Each item must have its own sentence and audio")
        if row.get("sha256", checksum) != checksum:
            raise ValueError(f"{wav.name} changed after the corpus was prepared")
        examples.append((row["split"], row["text"], wav))
        hashes.add(checksum)
        texts.add(signature)
    if {split for split, _, _ in examples} != {"train", "validation", "test"}:
        raise ValueError("All three data splits are required")
    return examples


@dataclass
class Example:
    start: object
    end: object
    codes: object
    first_label: int


def prepare(talker, tokenizer, codec, config, text, wav, torch):
    """Reproduce the native CLI's Japanese known-text, x-vector prompt layout."""
    import math
    import soundfile as sf
    from scipy.signal import resample_poly

    samples, rate = sf.read(wav, dtype="float32")
    if samples.ndim != 1 or not 0.1 <= len(samples) / rate <= 30 or not (samples == samples).all():
        raise ValueError(f"Expected a bounded mono waveform: {wav}")
    divisor = math.gcd(rate, 24000)
    speech = resample_poly(samples, 24000 // divisor, rate // divisor)
    codes = codec.encode(speech, sr=24000).audio_codes[0].long().to(talker.device)
    if codes.ndim != 2 or codes.shape[1] != talker.config.num_code_groups:
        raise ValueError("Unexpected Qwen 12 Hz codec layout")
    settings = config.talker_config
    def ids(values):
        return torch.tensor(values, dtype=torch.long, device=talker.device)
    def spoken_text(values):
        return talker.text_projection(talker.get_text_embeddings()(ids(values)))
    def speech_tokens(values):
        return talker.get_input_embeddings()(ids(values))

    role = tokenizer.encode("<|im_start|>assistant\n", add_special_tokens=False)
    text_ids = tokenizer.encode(text, add_special_tokens=False)
    pad, bos = spoken_text([config.tts_pad_token_id, config.tts_bos_token_id])
    language = speech_tokens([settings.codec_think_id, settings.codec_think_bos_id,
                              settings.codec_language_id["japanese"], settings.codec_think_eos_id])
    start = torch.cat([spoken_text(role), pad + language])
    code_pad, code_bos = speech_tokens([settings.codec_pad_id, settings.codec_bos_id])
    prompt = torch.cat([(bos + code_pad)[None], spoken_text([*text_ids, config.tts_eos_token_id]) + code_pad,
                        (pad + code_bos)[None]])
    teacher = talker.get_input_embeddings()(codes[:, 0])
    for i, residual in enumerate(talker.code_predictor.get_input_embeddings()):
        teacher = teacher + residual(codes[:, i + 1])
    # The special speaker slot carries TTS_PAD in addition to the learned vector.
    end = torch.cat([prompt, teacher + pad])
    return Example(start, end, codes, len(start) + len(prompt)), pad


def loss(talker, example, voice, pad, torch):
    import torch.nn.functional as F

    embeds = torch.cat((example.start, (pad + voice.to(pad.dtype))[None], example.end))[None]
    mask = torch.ones(embeds.shape[:2], dtype=torch.long, device=embeds.device)
    output = talker(inputs_embeds=embeds, attention_mask=mask, output_hidden_states=True, use_cache=False)
    first = example.first_label
    codes = example.codes
    end = codes.new_tensor([talker.config.codec_eos_token_id])
    targets = torch.cat((codes[:, 0], end))
    semantic = F.cross_entropy(output.logits[0, first:].float(), targets)
    # Supervise the acoustic codebooks as well. Sample across the whole utterance
    # to keep frozen-network backward passes practical on a laptop GPU.
    frames = torch.linspace(0, len(codes) - 1, min(8, len(codes)), device=embeds.device).round().long()
    hidden = output.hidden_states[0][-1][0, first + frames]
    labels = codes[frames]
    residual_logits, _ = talker.forward_sub_talker_finetune(labels, hidden)
    acoustic = F.cross_entropy(residual_logits.float().flatten(0, 1), labels[:, 1:].flatten())
    return semantic + 0.5 * acoustic


def publish(path, content):
    # Readers always see a complete artifact; never mutate the original checkpoint.
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        f.write(content)
        tmp = Path(f.name)
    tmp.replace(path)


def train(args):
    import numpy as np
    import torch
    from qwen_tts.core.models import Qwen3TTSForConditionalGeneration
    from transformers import Qwen2Tokenizer

    examples = corpus(args.manifest)
    randomizer = random.Random(args.seed)
    torch.manual_seed(args.seed)
    torch.set_num_threads(4)
    if args.epochs < 1 or args.lr <= 0:
        raise ValueError("Expected positive epochs and learning rate")
    device = args.device
    dtype = torch.bfloat16 if device == "cuda" else torch.float32
    checkpoints = args.model.resolve()
    model = Qwen3TTSForConditionalGeneration.from_pretrained(str(checkpoints), local_files_only=True,
        dtype=dtype, attn_implementation="sdpa", device_map=device).eval().requires_grad_(False)
    talker = model.talker
    config = model.config
    if config.tts_model_type != "custom_voice" or talker.config.hidden_size != 1024:
        raise ValueError("Expected the Qwen3-TTS-12Hz 0.6B CustomVoice checkpoint")
    tokenizer = Qwen2Tokenizer.from_pretrained(str(checkpoints), local_files_only=True)
    splits = {"train": [], "validation": [], "test": []}
    with torch.no_grad():
        for split, text, wav in examples:
            item, pad = prepare(talker, tokenizer, model.speech_tokenizer, config, text, wav, torch)
            splits[split].append(item)
    # All codec labels are fixed from this point on.
    model.speech_tokenizer = None
    original = talker.get_input_embeddings().weight[talker.config.spk_id["ono_anna"]].detach().float()
    radius = talker.get_input_embeddings().weight[3061].detach().float().norm()
    baseline = original * (radius / original.norm())
    speaker = torch.nn.Parameter(baseline.clone())
    optimizer = torch.optim.Adam([speaker], lr=args.lr)

    def vector():
        return speaker * (radius / speaker.norm().clamp_min(1e-8))

    @torch.no_grad()
    def score(split, vec):
        return sum(float(loss(talker, ex, vec, pad, torch)) for ex in splits[split]) / len(splits[split])

    results = {"metric": "mean per-utterance teacher-forced codec0 CE + 0.5 * sampled residual CE",
               "seed": args.seed, "epochs": args.epochs, "learning_rate": args.lr,
               "model_sha256": digest(checkpoints / "model.safetensors"),
               "manifest_sha256": digest(args.manifest), "device": device, "dtype": str(dtype),
               "trainable_parameters": speaker.numel(), "trainable_backbone_parameters": 0,
               "counts": {k: len(v) for k, v in splits.items()}, "history": []}
    results["baseline"] = {s: score(s, baseline) for s in ("train", "validation")}
    best_score, best, best_epoch = float("inf"), None, 0
    for epoch in range(1, args.epochs + 1):
        order = list(splits["train"])
        randomizer.shuffle(order)
        for ex in order:
            optimizer.zero_grad(set_to_none=True)
            candidate = vector()
            objective = loss(talker, ex, candidate, pad, torch)
            # With a small synthetic corpus, penalize large changes from the preset.
            objective = objective + 0.1 * (candidate - baseline).square().sum() / radius.square()
            objective.backward()
            torch.nn.utils.clip_grad_norm_([speaker], 1.0, error_if_nonfinite=True)
            optimizer.step()
        current = vector().detach()
        validation = score("validation", current)
        results["history"].append({"epoch": epoch, "validation": validation})
        print(f"epoch {epoch}: validation {validation:.5f}", flush=True)
        if validation < best_score:
            best, best_score, best_epoch = current.clone(), validation, epoch
    # The test targets participate in neither weight fitting nor epoch selection.
    results["baseline"]["test"] = score("test", baseline)
    results["selected_epoch"] = best_epoch
    results["trained"] = {s: score(s, best) for s in splits}
    results["delta_l2"] = float((best - baseline).norm())
    results["speaker_cosine_to_initial"] = float(torch.nn.functional.cosine_similarity(best, baseline, dim=0))
    results["optimizer_steps"] = args.epochs * len(splits["train"])
    binary = np.asarray(best.detach().cpu(), dtype="<f4").tobytes()
    if len(binary) != 4096 or not np.isfinite(np.frombuffer(binary, dtype="<f4")).all():
        raise ValueError("Invalid learned voice")
    args.output.mkdir(parents=True, exist_ok=True)
    publish(args.output / "speaker.bin", binary)
    results["vector_sha256"] = hashlib.sha256(binary).hexdigest()
    publish(args.output / "training.json", (json.dumps(results, indent=2) + "\n").encode())
    print(json.dumps(results, indent=2))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path)
    parser.add_argument("--model", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--seed", type=int, default=41032)
    parser.add_argument("--epochs", type=int, default=10)
    parser.add_argument("--lr", type=float, default=0.01)
    parser.add_argument("--device", choices=("cuda", "cpu"), default="cuda")
    train(parser.parse_args())
