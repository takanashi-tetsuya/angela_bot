"""Check conversational prose before delivery while preserving literal code and names."""
import re


JAPANESE_INSTRUCTION = (
    "Write all user-facing prose in natural Japanese, regardless of the input language. "
    "Do not mix Chinese or English explanatory prose into the reply. Use Japanese words instead of inserted English nouns or Chinese phrases; put indispensable foreign names and literal code in Japanese quotation marks or backticks. Literal quotations, code, proper names, and numerical data may retain their original spelling."
)

_LITERALS = re.compile(r'```[\s\S]*?```|`[^`\n]*`|https?://[^\s)）]+|「[^」]*」|『[^』]*』|“[^”]*”|"[^"\n]*"')
_KANA = re.compile(r"[ぁ-ゖァ-ヺｦ-ﾝ]")
_HIRAGANA = re.compile(r"[ぁ-ゖ]")
_LATIN_WORDS = re.compile(r"[A-Za-z]+")
_HAN = re.compile(r"[\u3400-\u9fff]")
# Common unmistakably Chinese clauses, not individual shared kanji. Quoted
# literals are already removed; Japanese names and technical terms remain valid.
_CHINESE_CLAUSE = re.compile(
    r"(?:之类的|之類的|哪の|哪個|哪个|這個|这个|的話|的话|如何样|怎么样|怎麼樣|我(?:可以|會|会|已經|已经|想要|無法|无法|需要|是)|"
    r"你(?:的|可以|需要|想要|好|是)|(?:請問|请问|謝謝|谢谢|沒問題|没问题|這是|这是|目前我|請你|请你)|[吗嗎])"
)


def looks_like_japanese(text: str) -> bool:
    """Detect clear language mismatches, allowing foreign literals in Japanese prose."""
    prose = _LITERALS.sub(" ", text)
    if not prose.strip(" \n\t。！？!?") and re.fullmatch(r"[「『][^」』]+[」』][。！？!?]?", text.strip()):
        prose = text
    # Reject conspicuous lowercase English insertions in Japanese prose.
    # Names, acronyms, URLs and explicitly marked literal code remain eligible.
    known_technical = {"linux", "python", "llama", "git", "curl", "podman", "http", "https", "json", "toml"}
    if any(word not in known_technical for word in re.findall(r"(?<![A-Za-z0-9_])(?:[a-z]{3,})(?![A-Za-z0-9_])", prose)):
        return False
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
