"""Bind a cross-language viewing question to the speaker's dated, completed activity."""
from dataclasses import replace
import re

from .dialog_recall import _CONDITIONAL, _DATE, _QUOTES, _SENTENCES, resolve_event_day


_TOPIC = "映画・電影・电影・watched film"
_FILM = re.compile(r"映画|[电電]影|\b(?:movie|film)s?\b", re.I)
_SELF = re.compile(r"我(?!的(?:朋友|同事|家人))|私|わたし|僕|ぼく|俺|\bI\b", re.I)
# Japanese diary statements routinely omit the subject. Accept a standalone
# completed viewing phrase; a named subject or a second predicate stays outside it.
_JA_DIARY = re.compile(r"(?:(?:今日|昨日|一昨日)(?:は|に)?[、,\s]*)?"
                       r"(?:(?:[^はがを、,。！？?『』「」\s]{1,64})?(?:という|っていう))?"
                       r"映画を(?:観|見)(?:た|ました)(?:よ|の|んだ|んです)?[。.!！\s]*")
_WATCHED = re.compile(r"(?:看|[觀观]看?)(?:了|[过過])|看的是|(?:観|見)(?:た(?!い|く|ら|かった)|ました|てきた|て来た)|"
                      r"\b(?:watched|saw|have seen)\b", re.I)
_NOT_PERSONAL = re.compile(
    r"[?？]|[嗎吗]|如果|也許|也许|沒|没|還沒|还没|不是|不曾|想看|朋友|同事|家人|妹妹|姐姐|哥哥|弟弟|[她他][說说看]|"
    r"かも|もし|だったら|予定|ことがな|観ていない|見ていない|と言|って言|と聞|友人|友達|家族|同僚|彼[はが女]|"
    r"\b(?:not|never|didn.t|hadn.t|my (?:friend|sister|brother)|they|she|he|said|asked|heard)\b", re.I)


def as_viewing_report(row, window=None):
    """Attribute an activity and its day from the same clause. Preserve the verbatim source turn."""
    if row.role != "user" or (row.subject and row.subject != row.speaker):
        return None
    # Titles are often quoted. Words inside a quote cannot supply actor, action or date.
    masked = _QUOTES.sub(" ", row.text)
    clauses = [part for part in _SENTENCES.split(masked) if part.strip()]
    for clause in clauses:
        if not (_FILM.search(clause) and _WATCHED.search(clause)
                and (_SELF.search(clause) or _JA_DIARY.fullmatch(clause.strip()))):
            continue
        if _NOT_PERSONAL.search(clause) or _CONDITIONAL.search(clause):
            continue
        day = resolve_event_day(clause, row.reported_on or row.recorded_at)
        if not day and len(clauses) == 1 and not _DATE.search(clause):
            day = row.event_on
        if window and window.start and (not day or not window.start <= day <= window.end):
            continue
        return replace(row, topic=_TOPIC, event_on=day)
    return None
