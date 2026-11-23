"""Compare successful, source-specific observations across wakeups."""
from hashlib import sha256
from difflib import SequenceMatcher


def fingerprint(data: str) -> str:
    return sha256(data.encode("utf-8")).hexdigest()


def transition(previous: str | None, current: str) -> str:
    if previous is None:
        return "baseline"
    return "unchanged" if previous == current else "changed"


def describe_changes(before: list[str], after: list[str]) -> dict:
    """Quote the first changed lines from each source window, in their original order."""
    removed, added = [], []
    for op, i, j, k, l in SequenceMatcher(None, before, after, autojunk=False).get_opcodes():
        if op != "equal":
            removed.extend(before[i:j])
            added.extend(after[k:l])
    return {"removed": removed[:3], "added": added[:3], "removed_count": len(removed), "added_count": len(added)}
