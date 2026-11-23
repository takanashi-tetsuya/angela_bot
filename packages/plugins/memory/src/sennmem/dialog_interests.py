"""Exact preference objects used for chat withdrawals, erasure, and habitual reports."""
import re

from .preference_evidence import (_claims, _denials, _norm, _STOP, _visible, denies_self_interest,
                                  supports_self_interest)

_EXCEPTION = re.compile(r"\b(?:except|unless|sometimes|when)\b|除非|除了|除外|有時|有时", re.I)
_HABIT = re.compile(r"\b(?:usually|normally|always|often|regularly)\b|平時|平时|經常|经常|每天|常常|通常|習慣|习惯")


def interest_label(value):
    value = _norm(value).strip(" .,;!?，。；！？")
    return re.sub(r"^(?:the |我的)", "", value)


def denial_values(text):
    """Only complete owned objects qualify for durable suppression or an anonymous marker."""
    if _EXCEPTION.search(text) or not denies_self_interest(text):
        return set()
    values = set()
    for _, target in _denials(_visible(text)):
        target = _STOP.split(target, maxsplit=1)[0].strip(" .,;!?，。；！？")
        value = interest_label(re.sub(r"(?:\s+(?:at all|anymore|any more)|了)$", "", target))
        if value and len(value) <= 80 and denies_self_interest(text, value):
            values.add(value)
    return values


def habitual_values(text):
    return {interest_label(claim.value) for claim in _claims(text)
            if _HABIT.search(claim.predicate) and len(claim.value) <= 80 and supports_self_interest(text,claim.value)}
