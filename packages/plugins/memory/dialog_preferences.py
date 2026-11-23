"""Adapt a private caller's first-person questions to the shared preference semantics."""
import re

from packages.plugins.memory.src.sennmem.dialog_interests import denial_values, habitual_values, interest_label
from packages.plugins.memory.src.sennmem.preference_evidence import preference_query, preference_supports_topic, supports_self_interest


_BROAD = re.compile(
    r"(?:(?:what are my (?:hobbies|interests)|what do i (?:like|love)(?: to do)?)"
    r"|(?:我的(?:興趣|兴趣|愛好|爱好)(?:是|有)?(?:什麼|什么|哪些)|我有(?:什麼|什么|哪些)(?:興趣|兴趣|愛好|爱好)"
    r"|我(?:平時|平时|平常|通常)?(?:喜歡|喜欢|熱愛|热爱)(?:什麼|什么|哪些)(?:活動|活动)?))", re.I)


def caller_interest_query(question):
    """Resolve current first-person questions only. Time and quoted utterances keep their own route."""
    question = question.strip().rstrip(" ?!？。")
    if _BROAD.fullmatch(question):
        return True, None
    if "我" in question:
        topic = preference_query(question, ("我",))
    elif re.search(r"\b(?:do i|my)\b", question, re.I) and "caller" not in question.casefold():
        named = re.sub(r"\bdo i\b", "does Caller", question, flags=re.I)
        named = re.sub(r"\bmy\b", "Caller's", named, flags=re.I)
        topic = preference_query(named, ("Caller",))
    else:
        topic = None
    return topic is not None, topic


class CallerPreferences:
    def __init__(self, reports, topic):
        # The native scope and time checks precede this read-only projection.
        self.sources = {r.source_id: (i, r) for i, r in enumerate(reports)}
        self.denials = {value: i for i, row in enumerate(reports) for value in denial_values(row.text)}
        self.topic = topic

    def habitual_sources(self, store, cutoff):
        for source_id, (pos, report) in self.sources.items():
            for value in habitual_values(report.text):
                if (self.denials.get(value, -1) <= pos
                        and (not self.topic or preference_supports_topic(self.topic, report.text, value))
                        and store.habitual_source_current(source_id, value, cutoff)):
                    yield source_id
                    break

    def supports(self, claim, *, current=False):
        if claim["kind"] not in {"preference", "hypothesis"} or not claim["key"].startswith("interest:"):
            return True
        found = self.sources.get(claim["source_id"])
        if found is None:
            return False
        pos, original = found
        value = claim["value"]
        if claim["kind"] == "preference" and not supports_self_interest(original.text, value):
            return False
        if self.topic and not preference_supports_topic(self.topic, original.text, value):
            return False
        # Some old receipts only stored a later denial as an original turn.
        return not current or self.denials.get(interest_label(value), -1) <= pos
