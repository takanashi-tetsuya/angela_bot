"""Calendar constraints for spoken evidence. A reporting date is distinct from an event cue."""
from __future__ import annotations

import calendar
from dataclasses import dataclass
from datetime import date
import re

from .dialog_recall import (_calendar_day, _CONDITIONAL, _DATE, _MONTH, _MONTHS, _QUOTES,
                            _RANGE, resolve_event_day, temporal_query_basis)


_MONTH_YEAR = re.compile(
    rf"\b(?P<name>{_MONTH})\.?,?\s+(?:of\s+)?(?P<en_year>[0-9]{{4}})\b"
    r"|(?<![0-9])(?P<zh_year>[0-9]{4})\s*年\s*(?P<zh_month>[0-9]{1,2})\s*月"
    r"|(?<![0-9])(?P<iso_year>[0-9]{4})-(?P<iso_month>[0-9]{2})(?![0-9-])", re.I)
_RANGE_AFTER = re.compile(r"^\s*(?:以前|以後|以后|之前|之後|之后|以來|以来|為止|为止)")
_RANGE_BEFORE = re.compile(r"\b(?:from|through|prior to|up to)\s*$|(?:從|从|自)\s*$", re.I)
_UNRESOLVED = re.compile(rf"\b(?:as of|during|in|from|between|before|after)\s+(?:the\s+)?{_MONTH}\b"
                         r"|(?<![0-9])(?:[0-9]{4}年\s*)?[0-9]{1,2}\s*月|(?<![0-9])[0-9]{4}-[0-9]{1,2}(?![0-9])", re.I)
_MONTH_RANGE = re.compile(rf"\b{_MONTH}\.?\s*(?:to|through|or|[-–—])\s*{_MONTH}\b", re.I)
_AS_OF = re.compile(r"\bas[- ]of\b|\bas (?:it|things) stood\b|截至|截止(?:到)?", re.I)
_RELATIVE_PERIOD = re.compile(r"\b(?:last|next|this)\s+(?:week(?:end)?|month|year|"
                              r"monday|tuesday|wednesday|thursday|friday|saturday|sunday)\b|"
                              r"(?:上|下|這|这)(?:個|个)?(?:月|週|周)|去年|明年", re.I)
_REPORT_IN = re.compile(r"\bwhat (?:did|had) [\w'’ -]+? (?:say|mention|report|write)\s+(?:in|during)\b", re.I)
_STATES = re.compile(r"\b(?:what|which)\s+(?:was|were)\s+(?:my|our|his|her|their|[\w'’ -]+?['’]s)\s+"
                     r"(?:name|nickname|address|hobb(?:y|ies)|preferences?)\b|"
                     r"我的(?:名字|稱呼|称呼|興趣|兴趣|愛好|爱好)", re.I)


@dataclass(frozen=True)
class CalendarWindow:
    basis: str
    start: str | None = None
    end: str | None = None
    precision: str | None = None

    def allows_report(self, reported_on):
        """Hard source eligibility. Event questions can use a later eyewitness account."""
        if self.basis in {"event", "unrestricted"}:
            return True
        if self.basis == "ambiguous":
            return False
        report = _calendar_day(reported_on).isoformat()
        if self.basis == "state":
            return report <= self.end
        return self.start <= report <= self.end

    def source_cue(self, reported_on, text, *, grounded=False):
        """Describe the time cue of an original turn; no attribution or fact is inferred."""
        if not self.allows_report(reported_on):
            return None
        if self.basis == "unrestricted":
            return "unrestricted"
        if self.basis == "state":
            return "as_of"
        if self.basis != "event":
            return "report_window"
        if grounded:
            return "event_date"
        report = _calendar_day(reported_on)
        visible = _QUOTES.sub(" ", text.partition("[Sharing image")[0])
        # A calendar match is only a retrieval cue, including in a retrospective
        # report. A planned or hypothetical observation supplies no occurrence cue.
        source = calendar_window(visible, report)
        if (source.start and self.start <= source.start <= source.end <= self.end
                and source.start <= report.isoformat() and not _CONDITIONAL.search(visible)):
            return "event_date"
        if self.start <= report.isoformat() <= self.end:
            return "report_window"
        return None


def _excluded_range(question, match):
    before, after = question[:match.start()], question[match.end():]
    return _RANGE.search(before) or _RANGE_BEFORE.search(before) or _RANGE_AFTER.match(after)


def calendar_window(question, reference_date=None):
    """Resolve one exact day or a calendar month with a year, using local source dates."""
    if not isinstance(question, str):
        raise ValueError("Expected a calendar query string")
    days = list(_DATE.finditer(question))
    # Mask exact dates before matching month/year. The month in an ISO date or
    # Chinese full date must not be interpreted as a second time constraint.
    remaining = _DATE.sub(lambda match: " " * len(match[0]), question)
    months = list(_MONTH_YEAR.finditer(remaining))
    if _MONTH_RANGE.search(question) or any(_excluded_range(question, m) for m in [*days, *months]):
        return CalendarWindow("ambiguous")
    if days:
        selected = resolve_event_day(question, reference_date)
        if not selected or months or _UNRESOLVED.search(remaining):
            return CalendarWindow("ambiguous")
        first = last = selected
        precision = "day"
    elif months:
        intervals = set()
        for m in months:
            month = _MONTHS[m["name"].casefold()] if m["name"] else int(m["zh_month"] or m["iso_month"])
            year = int(m["en_year"] or m["zh_year"] or m["iso_year"])
            try:
                first_day = date(year, month, 1)
                last_day = first_day.replace(day=calendar.monthrange(year, month)[1])
            except ValueError:
                return CalendarWindow("ambiguous")
            intervals.add((first_day.isoformat(), last_day.isoformat()))
        rest = _MONTH_YEAR.sub(" ", remaining)
        if len(intervals) != 1 or _UNRESOLVED.search(rest):
            return CalendarWindow("ambiguous")
        first, last = intervals.pop()
        precision = "month"
    else:
        unresolved = _UNRESOLVED.search(remaining) or _AS_OF.search(question) or _RELATIVE_PERIOD.search(question)
        return CalendarWindow("ambiguous" if unresolved else "unrestricted")

    basis = temporal_query_basis(question)
    if _AS_OF.search(question):
        basis = "state"
    elif _REPORT_IN.search(question):
        basis = "utterance"
    elif basis == "event" and _STATES.search(question):
        basis = "state"
    return CalendarWindow(basis, first, last, precision)
