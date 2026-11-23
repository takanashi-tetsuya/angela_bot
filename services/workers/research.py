"""Search within explicitly authorized documents for excerpts relevant to a question."""
import re

_WORD = re.compile(r"[a-zA-Z_][a-zA-Z_0-9.-]{1,}|[一-鿿ぁ-ヿ]+")
_COMMON = {"the", "and", "for", "with", "what", "read", "please", "that", "this", "from"}


def _terms(text: str) -> set[str]:
    terms = set()
    for word in _WORD.findall(text.casefold()):
        if word.isascii():
            if word not in _COMMON:
                terms.add(word)
        else:
            terms.update(word[i:i + 2] for i in range(max(1, len(word) - 1)))
    return terms


def excerpts(goal: str, text: str, limit: int, *, cite: bool = False) -> list[str]:
    paragraphs = [(number, part.strip()) for number, line in enumerate(text.splitlines(), 1)
                  for part in re.split(r"(?<=[。！？])", line) if part.strip()]
    wanted = _terms(goal)
    ranked = sorted(paragraphs, key=lambda item: -len(wanted & _terms(item[1])))
    chosen = ranked[:limit] if cite else sorted(ranked[:limit], key=lambda item: item[0])
    return [f"L{number}  {part[:320]}" if cite else part[:340] for number, part in chosen]


def analyze(context, text: str) -> dict:
    count = 1 if "brief" in context.preferences else (5 if "detailed" in context.preferences else 3)
    samples = excerpts(context.goal, text, count, cite="evidence_first" in context.preferences)
    return {"summary": "已檢索授權來源的段落。", "excerpts": samples,
            "finding": "document_observed" if samples else "empty_document"}
