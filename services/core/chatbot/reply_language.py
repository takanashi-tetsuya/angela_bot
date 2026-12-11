"""Check conversational prose before delivery while preserving literal code and names."""
import re


JAPANESE_INSTRUCTION = (
    "Write all user-facing prose in natural Japanese regardless of input language. "
    "Do not mix languages in explanatory prose; preserve literal quotations, code, proper names and numerical data."
)


def reply_language_instruction(language: str) -> str:
    """One language instruction for a configured user-facing reply."""
    if language == "ja":
        return JAPANESE_INSTRUCTION
    if not language or language == "unknown":
        return ""
    return f"Write user-facing prose in the configured language ({language}); preserve literal quotations, code and names."

_LITERALS = re.compile(r'```[\s\S]*?```|`[^`\n]*`|https?://[^\s)）]+|「[^」]*」|『[^』]*』|“[^”]*”|"[^"\n]*"')
_KANA = re.compile(r"[ぁ-ゖァ-ヺｦ-ﾝ]")
_HIRAGANA = re.compile(r"[ぁ-ゖ]")
_LATIN_WORDS = re.compile(r"[A-Za-z]+")
_HAN = re.compile(r"[\u3400-\u9fff]")
# Common unmistakably Chinese clauses, not individual shared kanji. Quoted
# literals are already removed; Japanese names and technical terms remain valid.
_CHINESE_CLAUSE = re.compile(
    r"(?:我(?:可以|會|会|已經|已经|想要|無法|无法|需要|是)|"
    r"你(?:的|可以|需要|想要|好|是)|(?:請問|请问|謝謝|谢谢|沒問題|没问题|這是|这是|目前我|請你|请你)|[吗嗎])"
)


def looks_like_japanese(text: str) -> bool:
    """Detect clear language mismatches, allowing foreign literals in Japanese prose."""
    prose = _LITERALS.sub(" ", text)
    if not prose.strip(" \n\t。！？!?") and re.fullmatch(r"[「『][^」』]+[」』][。！？!?]?", text.strip()):
        prose = text
    if _CHINESE_CLAUSE.search(prose):
        return False
    if not _KANA.search(prose):
        return False
    for phrase in re.split(r"[。！？!?\n]+", prose):
        if not _HIRAGANA.search(phrase):
            if len(_LATIN_WORDS.findall(phrase)) >= 4 or len(_HAN.findall(phrase)) >= 5:
                return False
    # A katakana character name embedded in otherwise foreign text does
    # not establish the reply language. Pure katakana interjections do.
    return bool(_HIRAGANA.search(prose) or not (_LATIN_WORDS.search(prose) or _HAN.search(prose)))
