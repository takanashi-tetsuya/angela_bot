"""Source-bound encoding of delivered conversation turns.

Every turn remains an attributable episode. Only unambiguous first-person
declarations or instructions produce claims. Unrecognized or conditional
language stays available as an episode for later evidence-based recall.
"""
from __future__ import annotations

from datetime import date, datetime, time, timedelta
import re

from .dialog_memory import Claim, Event
from .dialog_recall import resolve_event_day


# Work on original spans, so every claim can refer to verbatim evidence.
_SENTENCES = re.compile(r"[^。！？!?；;\n.]+[。！？!?；;.]*")
_QUOTED = re.compile(r"""「[^」]*」|『[^』]*』|“[^”]*”|"[^"]*"|‘[^’]*’|(?<!\w)'[^'\n]+'(?!\w)""")
_INDIRECT = re.compile(r"如果|假如|倘若|要是|假設|假设|台詞|台词|轉述|转述|[她他][說说]|[朋友家人同事][說说]|もし|仮に|たとえば|例えば|\b(?:if|unless|hypothetically|said|suppose)\b", re.I)
_QUESTION = re.compile(r"[?？]|[嗎吗][。.!！\s]*$")
_INTENDED = re.compile(r"打算|計[劃画划]|計畫|计划|希望|預計|预计|也許|也许|可能|"
                       r"\b(?:will|might|hope to|plan to|planning to|intend to)\b", re.I)
_TEMPORARY = re.compile(r"今天|今晚|這次|这次|暫時|暂时|今天想|今日だけ|今夜だけ|今回だけ|一時的に|today|tonight|for now|this time", re.I)
_CONJUNCTION = re.compile(r"(?:但|不過|不过|除非|而不是|\bbut\b|\bexcept\b|\bunless\b)", re.I)
_SUBJECT_PREFIX = r"(?:(?:以[後后]|往[後后]|今[後后]|[從从]現在起|[從从]现在起|[請请]|麻[煩烦]|你|妳|您|先)\s*)*"
_ADDRESS = re.compile(_SUBJECT_PREFIX + r"(?P<neg>不要|[別别]|不用)?(?:再|改|直接)?(?:叫|喊|[稱称]呼)我\s*(?P<name>[\w·・ -]{1,32}?)(?:就好|即可)?$", re.I)
_EN_ADDRESS = re.compile(r"(?:(?:from now on|please)\s+)*(?P<neg>don't |do not |never )?call me\s+(?P<name>[\w·・ -]{1,32}?)(?: instead| anymore)?$", re.I)
_JA_ADDRESS = re.compile(r"(?:これからは?)?(?:私|僕)(?:を|のこと[はを])(?P<bracket>「)?(?P<name>[\w・ー-]{1,32}?)(?(bracket)」)"
                         r"と(?:呼んで|(?P<neg>呼ばないで))(?:ください|下さい|ね)?$")
_CONTACT = re.compile(_SUBJECT_PREFIX + r"(?P<act>不要|[別别]|不用|不必|可以|[歡欢]迎)(?:再)?(?:主[動动])?(?:[詢询]問|[詢询]问|追[問问]|[問问]|提醒|[聯联][絡络繫系])(?:我)?(?P<topic>.*)$")
_EN_CONTACT = re.compile(r"(?:(?:from now on|please)\s+)*(?P<act>don't|do not|never|you can|feel free to)\s+(?:ask|remind|contact|check in with) me(?: about)?\s*(?P<topic>.*)$", re.I)
_INTEREST = re.compile(r"(?:我(?:一直|平時|平常|最|很|特別)?(?:喜[歡欢]|熱愛|热爱)|我(?:的)?(?:興趣|兴趣|愛好|爱好)是|I (?:really |especially )?(?:like|love) |my hobby is )(?P<topic>.+)$", re.I)
_ACTIVITY = re.compile(r"(?:今天|昨天|上週|上周)?我(?:今天|昨天)?(?:又|也)?(?:去|有去|在家)?(?:[練练][習习]|學習|学习)\s*(?P<topic>.+)$|I (?:again |also )?(?:practiced|practised) (?P<english>.+)$", re.I)
_LONG_INTEREST = re.compile(r"我(?:做|玩|學|学|練|练)(?P<topic>[\w·・-]{1,30}?)(?:已[經经])?(?:[\d一二兩两三四五六七八九十百幾几多半]+)年(?:了)?[，,]\s*[這这]一直是我的(?:興趣|兴趣|愛好|爱好)$")
_NO_LONGER = re.compile(r"(?:我(?:現在|现在|已經|已经)?不再喜[歡欢]|I no longer (?:like|love) )(?P<topic>.+)$", re.I)
_CANCEL = re.compile(r"(?:[請请])?取消(?:我)?(?P<topic>.+?)的(?:提醒|[預预][約约])$|(?:please )?cancel (?:the |my )?reminder (?:for|about) (?P<english>.+)$", re.I)
_DAY = r"(?:\d{4}-\d{2}-\d{2}|今天|明天|後天|后天|today|tomorrow)"
_CLOCK_NUMBER = r"(?:\d{1,2}|[零〇一二兩两三四五六七八九十]{1,3})"
_REMINDER = re.compile(rf"(?:[請请])?(?P<day>{_DAY})\s*(?P<period>上午|下午|晚上|早上|中午)?\s*(?P<hour>{_CLOCK_NUMBER})(?:(?:[:：](?P<minute>\d{{2}}))|[點点時时](?:(?P<half>半)|(?P<zh_minute>{_CLOCK_NUMBER})分)?)\s*(?:[請请])?(?:再)?(?:提醒|[問问])我\s*(?P<topic>.+)$", re.I)
_DAYPART_HOUR = {"上午": 9, "早上": 9, "中午": 12, "下午": 15, "晚上": 19}
_DAYPART_REMINDER = re.compile(rf"(?:[請请])?(?P<day>{_DAY})\s*(?P<period>{'|'.join(_DAYPART_HOUR)})\s*(?:[請请])?(?:再)?(?:提醒|[問问])我\s*(?P<topic>.+)$", re.I)
_EN_REMINDER = re.compile(rf"(?:please )?(?:ask|remind) me (?:about )?(?P<topic>.+?) (?:on )?(?P<day>{_DAY}) at (?P<hour>\d{{1,2}}):(?P<minute>\d{{2}})(?:\s*(?P<period>am|pm))?$", re.I)


def _topic(text: str) -> str:
    text = re.sub(r"^(?:我的|[關关][於于]|my |the )", "", text.strip(), flags=re.I)
    text = re.sub(r"(?:的(?:[進进]度|近[況况]|事)|的話題|的話题| anymore| again)$", "", text, flags=re.I).strip()
    if not text or len(text) > 80 or _CONJUNCTION.search(text):
        return ""
    return text.casefold() if text.isascii() else text


def _clock_number(value):
    if value.isascii() and value.isdigit():
        return int(value)
    digits = {"〇": 0, "零": 0, "一": 1, "二": 2, "兩": 2, "两": 2,
              "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
    if value in digits:
        return digits[value]
    if value.count("十") == 1:
        tens, ones = value.split("十")
        if (not tens or tens in digits) and (not ones or ones in digits):
            return (digits[tens] if tens else 1) * 10 + (digits[ones] if ones else 0)
    if len(value) == 2 and value[0] in {"〇", "零"} and value[1] in digits:
        return digits[value[1]]
    raise ValueError("ambiguous clock number")


def _due(match, timestamp: datetime):
    word = match["day"].casefold()
    offsets = {"今天": 0, "today": 0, "明天": 1, "tomorrow": 1, "後天": 2, "后天": 2}
    try:
        day = timestamp.date() + timedelta(days=offsets[word]) if word in offsets else date.fromisoformat(word)
        period = (match["period"] or "").casefold()
        fields = match.groupdict()
        hour = _clock_number(fields["hour"]) if fields.get("hour") else _DAYPART_HOUR[period]
        minute = 30 if fields.get("half") else _clock_number(fields.get("minute") or fields.get("zh_minute") or "0")
        if period and fields.get("hour"):
            if not 1 <= hour <= 12:
                return None
            hour = hour % 12 + (12 if period in {"下午", "晚上", "中午", "pm"} else 0)
        due = datetime.combine(day, time(hour, minute), timestamp.tzinfo)
        return due.isoformat() if due > timestamp else None
    except ValueError:
        return None


def _claim(clause, timestamp, temporary):
    if match := (_REMINDER.fullmatch(clause) or _DAYPART_REMINDER.fullmatch(clause) or _EN_REMINDER.fullmatch(clause)):
        topic, due = _topic(match["topic"]), _due(match, timestamp)
        if topic and due:
            return Claim("appointment", topic, topic, clause, due_at=due)
        return None
    if match := _CANCEL.fullmatch(clause):
        topic = _topic(match["topic"] or match["english"])
        return Claim("cancel", topic, topic, clause) if topic else None
    if match := _ACTIVITY.fullmatch(clause):
        topic = _topic(match["topic"] or match["english"])
        return Claim("hypothesis", "interest:" + topic, topic, clause) if topic else None
    if temporary:
        return None
    if match := (_ADDRESS.fullmatch(clause) or _EN_ADDRESS.fullmatch(clause) or _JA_ADDRESS.fullmatch(clause)):
        return Claim("retract" if match["neg"] else "preference", "address", match["name"].strip(), clause)
    if match := (_CONTACT.fullmatch(clause) or _EN_CONTACT.fullmatch(clause)):
        topic = _topic(match["topic"])
        if not topic and re.search(r"[聯联][絡络繫系]|contact", clause, re.I):
            topic = "*"
        allow = match["act"].casefold() in {"可以", "歡迎", "欢迎", "you can", "feel free to"}
        if topic:
            return Claim("boundary", topic, "allow" if allow else "deny", clause)
    if match := _INTEREST.fullmatch(clause):
        topic = _topic(match["topic"])
        return Claim("preference", "interest:" + topic, topic, clause) if topic else None
    if match := _NO_LONGER.fullmatch(clause):
        topic = _topic(match["topic"])
        return Claim("retract", "interest:" + topic, topic, clause) if topic else None
    return None


def encode_turn(*, source_id, role, speaker, recorded_at, text, subject="", topic=""):
    """Return a verbatim Event and zero or more claims, without writes or inference calls."""
    timestamp = recorded_at
    if isinstance(recorded_at, str):
        timestamp = datetime.fromisoformat(recorded_at.replace("Z", "+00:00"))
    if timestamp.tzinfo is None or timestamp.utcoffset() is None:
        raise ValueError("A source timestamp needs an explicit UTC offset")
    claims = {}
    # Ignore the entire reported/conditional sentence, even when punctuation in a
    # quotation would otherwise expose an apparently independent instruction.
    masked = _QUOTED.sub(lambda m: " " * len(m.group()), text)
    if role == "user":
        for sentence in _SENTENCES.finditer(masked):
            original = text[sentence.start():sentence.end()]
            statement = original.strip().rstrip("。.!！；;").strip()
            has_quotes = _QUOTED.search(original) or any(char in original for char in '「」『』“”"')
            if (_QUESTION.search(original) or _INDIRECT.search(original) or _CONJUNCTION.search(original)
                    or (has_quotes and not _JA_ADDRESS.fullmatch(statement))):
                continue
            temporary = bool(_TEMPORARY.search(original))
            if match := _LONG_INTEREST.fullmatch(statement):
                label = match["topic"]
                claim = Claim("preference", "interest:" + label, label, statement)
                claims[claim.kind, claim.key] = claim
            for part in re.split(r"[，,。.!！；;\n]", original):
                clause = part.strip()
                if clause:
                    claim = _claim(clause, timestamp, temporary)
                    if claim:
                        if claim.kind == "preference":
                            opposite = claims.get(("retract", claim.key))
                            if opposite and opposite.value == claim.value:
                                del claims["retract", claim.key]
                        claims[claim.kind, claim.key] = claim
    # An intended action has a due time, not an observed occurrence that day.
    event_on = None
    stated = not any(guard.search(text) for guard in (_QUOTED, _INDIRECT, _QUESTION, _INTENDED))
    if stated and all(c.kind != "appointment" for c in claims.values()):
        event_on = resolve_event_day(text, timestamp.isoformat())
    # An explicit topic in this turn can also index the episode. Keep unrelated
    # claims on one turn independent, without picking a fabricated common topic.
    if not topic:
        topics = {c.key.removeprefix("interest:") for c in claims.values()
                  if c.key not in {"address", "*"}}
        if len(topics) == 1:
            topic = topics.pop()
    event = Event(source_id=source_id, role=role, speaker=speaker, recorded_at=timestamp.isoformat(),
                  text=text, event_on=event_on, subject=subject, topic=topic)
    return event, tuple(claims.values())
