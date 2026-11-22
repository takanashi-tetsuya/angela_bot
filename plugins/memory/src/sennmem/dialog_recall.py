"""Retrieve original events from a caller-authorized conversation or source collection."""
from __future__ import annotations

import calendar
from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime, timedelta
import math
import re

from .source_span_recall import _norm, _terms


_MONTHS = {name.casefold(): i for names in (calendar.month_name, calendar.month_abbr)
           for i, name in enumerate(names) if i}
_MONTH = "(?:" + "|".join(sorted(_MONTHS, key=len, reverse=True)) + ")"
_DATE = re.compile(
    r"(?<![0-9])(?P<iso>[0-9]{4}-[0-9]{1,2}-[0-9]{1,2})(?![0-9])"
    r"|(?<![0-9])(?:(?P<zy>[0-9]{4})\s*年\s*)?(?P<zm>[0-9]{1,2})\s*月\s*(?P<zd>[0-9]{1,2})\s*[日號号]"
    rf"|\b(?P<em>{_MONTH})\.?\s+(?P<ed>\d{{1,2}})(?:st|nd|rd|th)?(?:,?\s+(?P<ey>\d{{4}}))?\b"
    rf"|\b(?P<dd>\d{{1,2}})(?:st|nd|rd|th)?\s+(?:of\s+)?(?P<dm>{_MONTH})\.?(?:,?\s+(?P<dy>\d{{4}}))?\b"
    r"|\b(?P<ago>\d{1,4}|a|one|two|three|four|five|six|seven|eight|nine|ten)\s+(?P<unit>days?|weeks?)\s+ago\b"
    r"|(?<![\d零〇一二兩两三四五六七八九十百])(?P<zago>\d{1,4}|[一二兩两三四五六七八九十])\s*(?P<zunit>天|週|周)前"
    r"|\b(?P<enrel>the day before yesterday|the day after tomorrow|yesterday|today|tomorrow|"
    r"last night|this (?:morning|afternoon|evening)|tonight)\b"
    r"|(?P<zhrel>前天|昨天|昨日|昨晚|今天|今日|今早|今晚|明天|明日|後天|后天)", re.I)
_OFFSET = {word: offset for offset, words in (
    (-2, ("前天", "the day before yesterday")), (-1, ("昨天", "昨日", "昨晚", "yesterday", "last night")),
    (0, ("今天", "今日", "今早", "今晚", "today", "tonight", "this morning", "this afternoon", "this evening")), (1, ("明日", "明天", "tomorrow")),
    (2, ("後天", "后天", "the day after tomorrow"))) for word in words}
_SMALL_NUMBERS = {word: n for n, word in enumerate("zero one two three four five six seven eight nine ten".split())}
_SMALL_NUMBERS["a"] = 1
_RANGE = re.compile(r"\b(?:before|after|since|until|between|earlier than|later than|by)\s*$", re.I)
_SENTENCES = re.compile(r"(?<=[.!?。！？;；])\s*|\n+")
_QUOTES = re.compile(r'''「[^」]*」|『[^』]*』|“[^”]*”|"[^"]*"|‘(?:[^’\n]|(?<=\w)’(?=\w))*’(?!\w)|(?<!\w)'(?:[^'\n]|(?<=\w)'(?=\w))*'(?!\w)''')
_ZH_WHERE = r"(?:在|去|到)?(?:哪(?:一?[座個个](?:城市|[國国]家|地方)|[裡里兒儿])|何[処處处]|什[麼么]地方)"
_LOCATION_QUERY = re.compile(r"\b(?:where|locations?|city|town|country|geographical|venue)\b|在哪|" + _ZH_WHERE, re.I)
_LOCATION_CUE = re.compile(r"\b(?i:in|at|to|from|visited|near)\s+(?:the\s+)?[A-Z][a-z]+|"
                           r"\b(?i:at home|at work|at school|in the office)\b|[在到去於于住][\u3400-\u9fff]{1,}")
_SELF = re.compile(r"\b(?:I|we)\b|我(?!的|朋友|同事|同學|同学|[爸媽妈姐哥弟妹兒儿女])", re.I)
_SELF_QUERY = re.compile(r"\bI\b|我(?:們|们)?(?:當時|当时|之前|那天)?(?:在|去|到|住|演出|表演)", re.I)
_HEARSAY = re.compile(r"\b(?:I|we) (?:heard|think|thought|believe|suspect|was told|were told)\b"
                      r"|[她他][說说]|告[訴诉]我|我(?:[聽听][說说]|[覺觉]得|猜|想像)", re.I)
_SPEECH_QUERY = re.compile(r"\b(?:what|which .+?) (?:did|had) (?P<speaker>[\w .’'-]+?) "
                           r"(?:say|mention|report|write)\b(?=\s*(?:on\b|about\b|regarding\b|concerning\b|"
                           r"yesterday\b|today\b|last\b|this\b|[?？,.]|$))"
                           r"|(?:說|说|提|寫|写)(?:了|過|过)?(?:些|了些)?什[麼么]|(?:哪|什)[一麼么]?句話", re.I)
_RECENT = re.compile(r"\b(?:recently|lately)\b|最近|近來|近来", re.I)
_STATE_QUERY = re.compile(r"\b(?:as of|currently|at present)\b|"
                          r"\b(?:what|which|where|how|who)\b(?:(?!\b(?:did|had|was|were|will|would)\b)[^?!.])*?"
                          r"\b(?:is|are|am|does|do)\b|"
                          r"目前|當時正在|当时正在|截至", re.I)
_RECENT_ACCOUNT = re.compile(r"\b(?:I|we)(?:['’]ve| have)?\s+just\s+"
                             r"(?:\w+(?:ed|en)|took|got|met|saw|went|began|made|came|ran|bought|read|won|found|lost)\b|"
                             r"\b(?:recently|lately)[, ]+\s*(?:I|we)\b|"
                             r"\b(?:I|we)\b[^.!?]{0,80}\b(?:recently|lately)\b|"
                             r"我(?:們|们)?(?:剛剛?|刚刚?|最近|近來|近来)|(?:最近|近來|近来)我", re.I)
# The source must affirm its own present state. A past-tense mention in a
# same-day session does not establish a state on the session date.
_STATE_ACCOUNT = re.compile(r"\b(?:I['’]m|we['’]re)\b|\b(?:I|we)"
                            r"\s+(?:am|are|have (?:a|an|the|my|our|some)|own|live|work|study|play|like|love|prefer|enjoy|use|need|feel|"
                            r"want|usually|normally|often|currently|still)\b|"
                            r"\b(?:my|our) (?:favou?rite|current)\b|我(?:們|们)?(?:正在|現在|现在|目前|喜歡|喜欢|住在|擁有|拥有)", re.I)
_INDIRECT = re.compile(r"\b(?:said|says|told|thinks?|thought|asked|hopes?|wishes)\b.{0,40}\b(?:I|we)\b|"
                       r"\b(?:I|we)(?:['’]ve| have)\s+(?:heard|been told)\b|"
                       r"\b(?:if|when)\s+(?:I|we)\b|[她他][說说]|告[訴诉]我", re.I)
_SHIFT = re.compile(r"(?:,?\s*\b(?:but|and|while|although)\s+)(?=(?:I|we|s?he|they|my|our|the|(?-i:[A-Z][a-z]+))\s)", re.I)
_TIME_FILLER = {"as", "currently", "just", "lately", "recently", "present", "mention", "report", "write"}
_SELF_QUOTING = re.compile(r"\b(?:I|we) (?:said|asked|wrote|replied|answered)|我(?:[們们])?[說说問问寫写]",
                           re.I)
_INTENTION = re.compile(r"\b(?:want|hope|wish|intend|would like) to\b|想要|希望|打算", re.I)
_CONDITIONAL = re.compile(r"\b(?:if|suppose|imagined?|wish|planning to|plan to|intend to|might|will)\b|假如|假設|假设|如果|打算|計劃|计划|夢見|梦见", re.I)
_FILLER = {"city", "location", "town", "country", "venue", "geographical", "at", "located", "my", "me",
           "happen", "happened", "remember", "some", "about", "said", "say", "there", "that", "doing",
           "previously", "previous", "place", "you", "go", "went", "tell"}
_ZH_FILLER = re.compile(_ZH_WHERE + r"|請問|请问|"
                        r"怎麼|怎么|什麼|什么|那天|在哪|記得|记得|曾經|曾经|我們|我们|了嗎|了吗")
_IRREGULAR = {"bought": "buy", "met": "meet", "ate": "eat", "took": "take", "chosen": "choose",
              "chose": "choose", "wrote": "write", "built": "build"}


def _calendar_day(value):
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date) or value is None:
        return value
    # Canonical LoCoMo source times use the local calendar day printed after "on".
    if " on " in value:
        day = value.split(" on ", 1)[1]
        for fmt in ("%d %B, %Y", "%d %b, %Y"):
            try:
                return datetime.strptime(day, fmt).date()
            except ValueError:
                continue
    try:
        return datetime.fromisoformat(value).date()
    except ValueError as exc:
        raise ValueError(f"Expected ISO date or datetime, got {value!r}") from exc


def _value(match, anchor):
    if match["iso"]:
        return date(*map(int, match["iso"].split("-")))
    for yy, mm, dd in (("zy", "zm", "zd"), ("ey", "em", "ed"), ("dy", "dm", "dd")):
        if match[dd]:
            year = int(match[yy]) if match[yy] else (anchor.year if anchor else None)
            month = int(match[mm]) if mm == "zm" else _MONTHS[match[mm].casefold()]
            return date(year, month, int(match[dd])) if year else None
    if anchor is None:
        return None
    if match["ago"]:
        value = match["ago"].casefold()
        count = int(value) if value.isdigit() else _SMALL_NUMBERS[value]
        offset = -count * (7 if match["unit"].casefold().startswith("week") else 1)
    elif match["zago"]:
        value = match["zago"].replace("兩", "二").replace("两", "二")
        count = int(value) if value.isdigit() else "一二三四五六七八九十".index(value) + 1
        offset = -count * (1 if match["zunit"] == "天" else 7)
    else:
        offset = _OFFSET[(match["enrel"] or match["zhrel"]).casefold()]
    return anchor + timedelta(days=offset)


def resolve_event_day(text, recorded_at=None):
    """Resolve one exact calendar date; ambiguous, invalid and unanchored references abstain."""
    matches = list(_DATE.finditer(text))
    if not matches:
        return None
    anchor = _calendar_day(recorded_at)
    days = set()
    for m in matches:
        if _RANGE.search(text[:m.start()]) or re.match(r"\s*(?:以前|以後|以后|之前|之後|之后|以來|以来)", text[m.end():]):
            return None
        if (m["ago"] or m["zago"]) and re.search(r"(?:\b(?:to|or)\s+|[到至~～–-]\s*)$", text[:m.start()], re.I):
            return None
        try:
            days.add(_value(m, anchor))
        except (ValueError, OverflowError):
            return None
    return next(iter(days)).isoformat() if len(days) == 1 and None not in days else None


def _name_pattern(name):
    name = re.escape(_norm(name))
    return re.compile(r"(?<![a-z0-9_])" + name + r"(?![a-z0-9_])") if name.isascii() else re.compile(name)


def _content_terms(text):
    terms = set(_terms(_norm(_ZH_FILLER.sub(" ", _DATE.sub(" ", text))))) - _FILLER
    # Use adjacent characters for unsegmented prose. Sharing 我 or 的 says little.
    terms = {t for t in terms if t.isascii() or len(t) > 1}
    return {_IRREGULAR.get(t, t[:-1] if t.isascii() and len(t) > 4 and t.endswith("s") else t) for t in terms}


def _clauses(row, day):
    original = _QUOTES.sub(" ", row.text)
    has_multiple_sentences = len([s for s in _SENTENCES.split(original) if s.strip()]) > 1
    report_day = getattr(row, "reported_on", None) or row.recorded_at
    for sentence in _SENTENCES.split(original):
        # Words inside dialogue cannot establish that the narrator did the quoted action.
        visible = sentence.strip()
        if not visible or visible.endswith(("?", "？")):
            continue
        if day:
            stated = resolve_event_day(visible, report_day)
            if stated != day:
                # An explicit event annotation can bind an otherwise undated source.
                # Never attach its date to an unrelated sentence in a multi-event turn.
                annotated = _calendar_day(row.event_on)
                if not annotated or annotated.isoformat() != day or _DATE.search(original) or has_multiple_sentences:
                    continue
        yield visible


def temporal_query_basis(question):
    """Identify what the question dates. A recent report does not date its event."""
    # In a multi-sentence query, a follow-up such as "What else is related?"
    # describes the retrieval request. Bind tense to the dated proposition.
    clauses = _SENTENCES.split(_DATE.sub(lambda match: match[0].replace(".", ""), question))
    dated = [clause for clause in clauses if _DATE.search(clause)]
    if len(dated) == 1 and re.search(r"\w", re.sub(
            r"\b(?:on|in|as|of|at)\b|截至|在", "", _DATE.sub("", dated[0]), flags=re.I)):
        question = dated[0]
    if _SPEECH_QUERY.search(question):
        return "utterance"
    if _RECENT.search(question):
        return "recent_report"
    if _STATE_QUERY.search(question):
        return "state"
    return "event"


def _utterance_clauses(row):
    def own_words(match):
        lead = _SENTENCES.split(row.text[:match.start()])[-1]
        attribution = _SELF_QUOTING.search(lead)
        if attribution and not lead[attribution.end():].strip(" ,:：，") and not _INDIRECT.search(lead):
            return match[0][1:-1]
        return " "

    for words in _SENTENCES.split(_QUOTES.sub(own_words, row.text)):
        if words.strip():
            yield words.strip()


def _reported_clauses(row, basis, report_day, question):
    for sentence in _clauses(row, None):
        for clause in _SHIFT.split(sentence):
            if _HEARSAY.search(clause) or _INDIRECT.search(clause) or _CONDITIONAL.search(clause):
                continue
            if re.search(r"\b(?:going to|used to|usedta|no longer)\b|以前|從前|从前", clause, re.I):
                continue
            if _INTENTION.search(clause) and not _INTENTION.search(question):
                continue
            if _DATE.search(clause):
                stated = resolve_event_day(clause, report_day)
                if not stated or stated > report_day.isoformat() or (basis == "state" and stated != report_day.isoformat()):
                    continue
            account = _STATE_ACCOUNT if basis == "state" else _RECENT_ACCOUNT
            if account.search(clause):
                yield clause


def rank_events(question, events, *, subject=None, topic=None, event_on=None,
                reference_date=None, limit=8, source_roles=None, date_basis=None, prefer_recent=True):
    """Rank original scoped Event instances; insufficient subject/date/topic evidence yields [].

    The caller selects the collection. Source-role constraints are applied before extracting
    names or computing term frequency. Prefer passing an explicit subject/topic when known.
    Retrieval does not license an action, or promote the source to a durable assertion.
    """
    if not isinstance(question, str) or not question.strip() or type(limit) is not int or limit < 0:
        raise ValueError("Expected a nonblank question and nonnegative limit")
    if source_roles is None:
        roles = {"user"} if re.search(r"(?<!\w)(?:I|me|my)\b|我", question, re.I) else {"user", "document"}
    else:
        if isinstance(source_roles, str):
            raise ValueError("Pass source_roles as a collection")
        roles = set(source_roles)
    rows = [row for row in events if row.role in roles]
    if not limit or not rows:
        return []
    inferred = resolve_event_day(question, reference_date)
    if _DATE.search(question) and not inferred:
        return []
    day = _calendar_day(event_on).isoformat() if event_on else inferred
    if day and inferred and day != inferred:
        return []
    names = {_norm(n) for row in rows for n in (row.subject, row.speaker) if n}
    query = _norm(question)
    actors = {_norm(subject)} if subject else {n for n in names if _name_pattern(n).search(query)}
    if date_basis is None:
        # Keep undated ordinary recall independent of the dated source contract.
        date_basis = temporal_query_basis(question) if day or _SPEECH_QUERY.search(question) else "event"
    if date_basis not in {"event", "utterance", "state", "recent_report"}:
        raise ValueError("Unknown date_basis")
    if date_basis == "utterance" and not subject:
        match = _SPEECH_QUERY.search(question)
        if match and match["speaker"] and _norm(match["speaker"]) not in {"i", "we", "you"}:
            actors = {_norm(match["speaker"])}
    for actor in sorted(actors, key=len, reverse=True):
        query = _name_pattern(actor).sub(" ", query)
    query_terms = _content_terms(query)
    if date_basis != "event":
        query_terms -= _TIME_FILLER
    location = bool(_LOCATION_QUERY.search(question))
    self_location = location and _SELF_QUERY.search(question) and not actors
    wanted = _norm(topic) if topic else None
    freq = Counter(term for row in rows for term in _content_terms(row.text))
    past_question = not _CONDITIONAL.search(question)
    scores = []
    for pos, row in enumerate(rows):
        score = 0.
        report_day = _calendar_day(getattr(row, "reported_on", None) or row.recorded_at)
        if date_basis != "event":
            if day and report_day.isoformat() != day:
                continue
            if actors and actors != {_norm(row.speaker)}:
                continue
        if date_basis in {"state", "recent_report"}:
            if row.subject and _norm(row.subject) != _norm(row.speaker):
                continue
            clauses = _reported_clauses(row, date_basis, report_day, question)
        elif date_basis == "utterance":
            clauses = _utterance_clauses(row)
        else:
            clauses = _clauses(row, day if date_basis == "event" else None)
        for clause in clauses:
            lowered = _norm(clause)
            if date_basis == "event" and past_question and day and _CONDITIONAL.search(clause):
                continue
            if date_basis == "event" and self_location:
                if row.subject and _norm(row.subject) != _norm(row.speaker):
                    continue
                if not _SELF.search(clause) or _HEARSAY.search(clause):
                    continue
            if wanted and wanted != _norm(row.topic) and wanted not in lowered:
                continue
            if date_basis == "event" and actors and not _matches_actor(row, actors, clause, lowered):
                continue
            if location and not _LOCATION_CUE.search(clause):
                continue
            shared = query_terms.intersection(_content_terms(clause + " " + row.topic))
            if query_terms and not shared and not wanted:
                # A type word like 'city' is deliberately absent from query_terms.
                continue
            if not (shared or wanted or (day and (actors or location or date_basis == "utterance"))):
                continue
            score = max(score, 1. + sum(math.log1p(len(rows) / (1 + freq[t])) for t in sorted(shared)))
        if score:
            recency = report_day.toordinal() if prefer_recent and not day else 0
            scores.append((-score, -recency, pos, row))
    scores.sort(key=lambda item: item[:3])
    return [row for _, _, _, row in scores[:limit]]


def _matches_actor(row, actors, clause, lowered):
    if row.subject:
        return actors == {_norm(row.subject)}
    return all(
        (n == _norm(row.speaker) and _SELF.search(clause)) or
        (n != _norm(row.speaker) and _name_pattern(n).search(lowered))
        for n in actors
    )


@dataclass(frozen=True)
class _SourceEvent:
    source_id: str
    speaker: str
    recorded_at: str
    text: str
    role: str = "document"
    subject: str = ""
    topic: str = ""
    event_on: str | None = None


def dated_source_rank(question, records, baseline_ids, navigation_ids=(), *, reference_date=None):
    """Find date-grounded original IDs anywhere in one authorized collection.

    None means no unique date constraint to apply. [] means a date was recognized
    but no supporting original passed. Existing rank only breaks equal-support ties.
    """
    if resolve_event_day(question, reference_date) is None:
        return None
    views = {}
    for row in records:
        key = row["id"]
        if key in views:
            raise ValueError("Duplicate source ID in the supplied collection")
        # Image captions are generated metadata; the full original remains in the returned packet.
        views[key] = _SourceEvent(key, row["speaker"], row["date"], row["text"].partition("[Sharing image")[0])
    order = dict.fromkeys((*baseline_ids, *navigation_ids, *views))
    if not order.keys() <= views.keys():
        raise ValueError("Candidate ID outside the supplied collection")
    result = rank_events(question, (views[key] for key in order), reference_date=reference_date, limit=len(views))
    return [row.source_id for row in result]
