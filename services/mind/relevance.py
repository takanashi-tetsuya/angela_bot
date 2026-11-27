"""Small local vocabulary shared by evidence selection and the erasable SQLite note index."""
import re
import unicodedata


def terms(text: str) -> set[str]:
    normalized = unicodedata.normalize("NFKC", text).casefold()[:480]
    tokens = set(re.findall(r"[a-z0-9]{2,}", normalized))
    for run in re.findall(r"[\u3040-\u30ff\u3400-\u9fff]+", normalized):
        tokens.update(run[index:index + 2] for index in range(len(run) - 1))
    return tokens
