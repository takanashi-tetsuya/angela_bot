"""Recognize direct instructions about unsolicited contact, retaining the user's own words."""
from __future__ import annotations

from dataclasses import dataclass
import re
import unicodedata


def folded(text: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", text).casefold().split())


@dataclass(frozen=True)
class TopicPreference:
    topic: str
    allowed: bool
    statement: str

    def matches(self, text: str) -> bool:
        if self.topic == "*":
            return True
        if self.topic.isascii():
            return bool(re.search(r"(?<![a-z0-9_])" + re.escape(self.topic) + r"(?![a-z0-9_])", folded(text)))
        return self.topic in folded(text)

    def blocks(self, text: str) -> bool:
        return not self.allowed and self.matches(text)


# Only an unquoted instruction from the user can change the local rule. Keep
# quoted topic names, but drop quoted dialogue before looking for imperatives.
_QUOTES = re.compile(r'「[^」]*」|『[^』]*』|“[^”]*”|"[^"]*"|‘[^’]*’')
_ACTION = r"(?:追[問问]|[詢询][問问]|[問问]|提醒|[聯联][絡络]|[聯联][繫系]|check\s+(?:in|up)|follow\s+up|ask|remind|contact)"
_REPORTED = re.compile(r"台[詞词]|[劇剧]本|如果|倘若|假如|(?:他|她|別人|别人)[說说]|\b(?:if|quoted?|said)\b", re.I)
_PREFIX = r"(?:(?:[從从](?:[現现]在起|今往[後后])|[現现]在|[以往今之][後后]|接下[來来]|[請请]|拜[託托]|麻[煩烦]|希望|我希望|你|妳|您|再也|就|也|先)\s*)*"
_ZH = re.compile(_PREFIX +
    r"(?P<action>不要|不用|[別别]|不必|可以|歡迎|欢迎)(?:你|妳|您)?(?:以[後后])?(?:再|繼續|继续)?"
    r"(?:主[動动])?(?:再)?(?P<verb>" + _ACTION + r")(?P<topic>.*)$", re.I)
_EN = re.compile(r"(?:(?:from now on|in future|please)\s+)*(?P<action>don't|do not|never|stop|you (?:can|may)|feel free to)\s+"
    r"(?:asking|checking in|following up|reminding|contacting|ask|check in|follow up|contact|remind)\b(?P<topic>.*)$", re.I)
_GLOBAL = re.compile(r"(?:任何(?:事|事情|話題|话题|東西|东西)|所有(?:事|話題|话题)|anything|at all)$", re.I)
_PERSISTENT = re.compile(r"再|以[後后]|從現在起|从现在起|往[後后]|主[動动]|never|from now on|anymore|again", re.I)
_TEMPORARY = re.compile(r"今天|今晚|這次|这次|這一輪|这一轮|暫時|暂时|today|tonight|this time|for now", re.I)
_ABOUT = re.compile(r"^(?:[關关][於于]|有[關关]|至[於于]|[談谈]到)\s*(.+?)$|^(.+?)(?:這件事|这件事|的事|的[話话][題题])$")
_ONLY_WHEN_ASKED = re.compile(r"(?:只(?:有|在)?|等)(?:到)?我(?:自己|主[動动]|明[確确])+(?:[開开]口|[問问]|提[起及說说])"
                              r".{0,12}(?:再|才)(?:回[覆复答]|[問问]|[談谈]|聊|提醒)")
_ADDRESS_ZH = re.compile(_PREFIX + r"(?P<negative>(?:再也)?(?:不要|[別别]|不用|不必))?(?:再|改|直接)?"
                         r"(?:叫|喊|稱呼|称呼)(?:我)?(?P<name>[\w·・ -]{1,32}?)(?:就好|即可|就行)?$", re.I)
_ADDRESS_EN = re.compile(r"(?:please |from now on )*(?P<negative>don't |do not |never )?call me "
                         r"(?P<name>[\w·・ -]{1,32}?)(?: instead| anymore)?$", re.I)


def addresses(text):
    """Direct, user-authored forms of address. Quoted dialogue cannot change a preference."""
    text = _QUOTES.sub(lambda m: "" if re.search(r"叫|喊|[稱称]呼|call", m[0], re.I) else m[0][1:-1], text)
    for sentence in re.split(r"[。.!！?？；;\n]", text):
        if _REPORTED.search(sentence) or _TEMPORARY.search(sentence):
            continue
        for clause in re.split(r"[，,:：]", sentence):
            match = _ADDRESS_ZH.fullmatch(clause.strip()) or _ADDRESS_EN.fullmatch(clause.strip())
            if match:
                yield match['name'].strip(), not bool(match['negative'])


def topic_preferences(text: str) -> list[TopicPreference]:
    """Extract explicit changes only. A bare, temporary request still silences this turn."""
    text = _QUOTES.sub(lambda m: "" if re.search(_ACTION, m[0], re.I) else m[0][1:-1], text)
    preferences = []
    for sentence in re.split(r"[。！？!?;；\n]|(?<!\w)\.|\.(?=\s|$)", text):
        if _REPORTED.search(sentence) or _TEMPORARY.search(sentence):
            continue
        fronted = ""
        for clause in re.split("[，,：:]", sentence):
            clause = clause.strip()
            if fronted and _ONLY_WHEN_ASKED.search(clause):
                preferences.append(TopicPreference(fronted, False, sentence.strip()))
                continue
            directive = re.sub(r"^我不希望(?:你|妳|您)(?:再)?", "不要再", clause)
            match = _ZH.fullmatch(directive) or _EN.fullmatch(directive)
            if not match:
                lead = _ABOUT.fullmatch(clause) or re.search(r"我(?:想)?等自己想[講讲說说]時再[講讲說说](.+)$", clause)
                if lead:
                    fronted = folded(next(group for group in lead.groups() if group))
                continue
            action = folded(match['action'])
            allow = action in {"可以", "歡迎", "欢迎", "you can", "you may", "feel free to"}
            topic = folded(match['topic']).strip(" ，,。.!！?？")
            topic = re.sub(r"^(?:我的|我(?![們们])|[關关][於于]|有[關关]|跟我|和我|me\b|(?:in )?with me\b|about\b|on\b|my\b|the\b|to\b|\s)+",
                           "", topic).strip()
            topic = re.sub(r"(?:\s+(?:anymore|again)|[了啦吧])$", "", topic).strip()
            topic = re.sub(r"(?:的?(?:[進进]度|近[況况]|[狀状][況况])|的事)$", "", topic).strip()
            topic = re.sub(r"(?:做得|[進进]行得)?(?:怎[麼么][樣样]|如何)$", "", topic).strip()
            if not topic:
                topic = fronted
            if _GLOBAL.fullmatch(topic):
                topic = "*"
            if not topic:
                # A pronoun cannot turn a local permission into permission for
                # every topic. Only a direct stop on all contact is unambiguous.
                if not allow and _PERSISTENT.search(sentence) and re.search(r"[聯联][絡络繫系]|contact", clause, re.I):
                    topic = "*"
                else:
                    continue
            # Store compact subject names only. Other natural-language nuance is
            # left to the persona's source-bound stance when judging a draft.
            if len(topic) <= 100:
                preferences.append(TopicPreference(topic, allow, sentence.strip()))
    return preferences


def blocking_topics(rules, text):
    """A named grant can lift a blanket veto for that particular subject."""
    blocked = {r.topic for r in rules if r.blocks(text)}
    if "*" in blocked and any(r.allowed and r.topic != "*" and r.matches(text) for r in rules):
        blocked.remove("*")
    return blocked


def asks_for_space(text: str) -> bool:
    stripped = _QUOTES.sub("", text)
    return bool(re.search(r"(?:不要|不用|別|别)(?:再)?(?:追問|追问|提醒我|主動聯絡|主动联系)|不想再[談谈聊]|leave me alone",
                          stripped, re.I))
