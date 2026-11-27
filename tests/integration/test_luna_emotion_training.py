"""Keep speaker-training validation independent of the optional training stack."""
import hashlib
import json

import pytest

from scripts.train_japanese_emotions import DIRECTIONS, paired_examples, ranked_selection


@pytest.mark.parametrize("defect", [None, "leak", "missing", "changed", "duplicate_audio", "intensity"])
def test_emotion_corpus_requires_matched_independent_targets(tmp_path, defect):
    rows = []
    for split, text in (("train", "日が昇る。"), ("validation", "風が吹く。"), ("test", "雨が降る。")):
        for style in ("neutral", *DIRECTIONS):
            audio = tmp_path / f"{split}-{style}.wav"
            content = audio.stem.encode()
            audio.write_bytes(content)
            rows.append(dict(split=split, emotion=style, text=text, language="ja", intensity=1.0,
                             audio=audio.name, sha256=hashlib.sha256(content).hexdigest()))
    if defect == "leak":
        rows[-1]["text"] = rows[0]["text"]
    elif defect == "missing":
        rows.pop()
    elif defect == "changed":
        (tmp_path / rows[-1]["audio"]).write_bytes(b"replaced")
    elif defect == "duplicate_audio":
        rows[-1].update(audio=rows[0]["audio"], sha256=rows[0]["sha256"])
    elif defect == "intensity":
        rows[-1]["intensity"] = 0.3
    manifest = tmp_path / "manifest.jsonl"
    manifest.write_text("".join(json.dumps(row) + "\n" for row in rows))
    if defect:
        with pytest.raises(ValueError):
            paired_examples(manifest)
    else:
        groups = paired_examples(manifest)
        assert [len(group) for group in groups.values()] == [1, 1, 1]


def test_ranked_selection_demands_improvement_in_both_validation_metrics():
    def metrics(ce, margin):
        return {"mean": ce, "mismatched_minus_matched_ce": margin}

    generic = metrics(3.0, 0.01)
    assert ranked_selection(metrics(2.9, 0.01), generic) == float("inf")
    assert ranked_selection(metrics(3.1, 0.10), generic) == float("inf")
    assert ranked_selection(metrics(2.9, 0.10), generic) == pytest.approx(2.85)
