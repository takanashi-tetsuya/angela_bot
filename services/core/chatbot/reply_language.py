"""Check conversational prose before delivery while preserving literal code and names."""
import re


JAPANESE_INSTRUCTION = (
    "相手の言語にかかわらず、回答の本文はすべて自然な日本語で書いてください。"
    "原文の引用、コード、固有名詞は原綴りのまま残してかまいません。"
)

_LITERALS = re.compile(r'```[\s\S]*?```|`[^`\n]*`|https?://[^\s)）]+|「[^」]*」|『[^』]*』|“[^”]*”|"[^"\n]*"')
_KANA = re.compile(r"[ぁ-ゖァ-ヺｦ-ﾝ]")
_HIRAGANA = re.compile(r"[ぁ-ゖ]")
_LATIN_WORDS = re.compile(r"[A-Za-z]+")
_HAN = re.compile(r"[\u3400-\u9fff]")


def looks_like_japanese(text: str) -> bool:
    """Detect clear language mismatches, allowing foreign literals in Japanese prose."""
    prose = _LITERALS.sub(" ", text)
    if not prose.strip(" \n\t。！？!?") and re.fullmatch(r"[「『][^」』]+[」』][。！？!?]?", text.strip()):
        prose = text
    if not _KANA.search(prose):
        return False
    for phrase in re.split(r"[。！？!?\n]+", prose):
        if not _HIRAGANA.search(phrase):
            if len(_LATIN_WORDS.findall(phrase)) >= 4 or len(_HAN.findall(phrase)) >= 5:
                return False
    # A katakana character name embedded in otherwise foreign text does
    # not establish the reply language. Pure katakana interjections do.
    return bool(_HIRAGANA.search(prose) or not (_LATIN_WORDS.search(prose) or _HAN.search(prose)))
