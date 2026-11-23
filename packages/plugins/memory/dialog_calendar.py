"""Apply the shared SENNMEM calendar contract to audience-authorized chat originals."""
from dataclasses import replace
from datetime import date
import re


_RELATIVE_MONTH = re.compile(
    r"(?:(?:\bthe\s+)?(?P<before>\d{1,2})(?:st|nd|rd|th)?\s+of\s+)?"
    r"(?P<period>\b(?:this|last|next) month\b|本月|(?:上|下|這|这)(?:個|个)?月)"
    r"(?:\s*(?P<after>\d{1,2})\s*[日號号])?", re.I)
_GENERAL_UTTERANCE = re.compile(r"(?:what did I (?:say|mention|report|write)|"
                                r"我(?:都|曾經|曾经)?(?:說|说|提|寫|写)(?:了|過|过)?(?:些)?什[麼么])", re.I)


def _expand_relative_months(text, anchor):
    def expand(match):
        label = match["period"].casefold()
        offset = -1 if label.startswith(('last','上')) else 1 if label.startswith(('next','下')) else 0
        year, month = divmod(anchor.year * 12 + anchor.month - 1 + offset, 12)
        day = match["before"] or match["after"]
        suffix = f"-{int(day):02d}" if day else ""
        return f" {year:04d}-{month + 1:02d}{suffix} "
    return _RELATIVE_MONTH.sub(expand, text)


def query_window(question, reference, calendar_window):
    expanded = _expand_relative_months(question, reference)
    expanded = re.sub(r"\bas of now\b|截至(?:目前|現在|现在)", "as of " + reference.isoformat(), expanded, flags=re.I)
    return calendar_window(expanded, reference), expanded


def month_events(question, window, events, reference):
    from packages.plugins.memory.src.sennmem.dialog_recall import (_CONDITIONAL, _HEARSAY, _LOCATION_CUE, _LOCATION_QUERY,
                                       _QUOTES, _SELF, _SELF_QUERY, _SENTENCES, _content_terms, rank_events)
    from packages.plugins.memory.src.sennmem.episode_time import _MONTH_YEAR, calendar_window

    # Only the already resolved calendar expression is dropped from lexical ranking.
    # Otherwise "November" can itself be sufficient to select an unrelated report.
    topic_question = _MONTH_YEAR.sub(" MONTHWINDOW ", question)
    topic_question = re.sub(r"\b(?:in|during|as of)\s+MONTHWINDOW\b|[在於于]\s*MONTHWINDOW|MONTHWINDOW",
                            " ", topic_question, flags=re.I).strip()
    topic_question = re.sub(r"(?<=[\u3400-\u9fff])\s+(?=[\u3400-\u9fff])", "", topic_question)
    views, originals, cues = [], {}, {}
    for event in events:
        if event.role != "user":
            continue
        report = date.fromisoformat(event.recorded_at[:10])  # caller supplied local ISO timestamp
        if not window.allows_report(report):
            continue
        if window.basis == "event":
            sentences = [s.strip() for s in _SENTENCES.split(_QUOTES.sub(" ",event.text)) if s.strip()]
            for clause in sentences:
                if clause not in event.text or clause.endswith(("?", "？")) or _CONDITIONAL.search(clause):
                    continue
                expanded = _expand_relative_months(clause, date.fromisoformat(event.reported_on) if event.reported_on else report)
                mentioned = calendar_window(expanded, event.reported_on or report)
                if mentioned.basis == "ambiguous":
                    continue
                if mentioned.start and (not window.start <= mentioned.start <= mentioned.end <= window.end
                                        or mentioned.start > report.isoformat()):
                    continue
                explicit = (len(sentences) == 1 and event.event_on)
                if explicit and not window.start <= explicit <= window.end:
                    continue
                cue = window.source_cue(report, expanded, grounded=bool(explicit and explicit <= report.isoformat()))
                if cue:
                    # Score this clause independently. The reader receives its unmodified
                    # source turn together with the span and the strength of its date cue.
                    views.append(replace(event, text=clause))
                    originals[event.source_id] = event
                    cues[event.source_id,clause] = cue
        else:
            cue = window.source_cue(report, event.text)
            if cue:
                views.append(event)
                originals[event.source_id] = event
                cues[event.source_id,event.text] = cue

    if not views or not topic_question:
        return [], {}
    # Broad questions have no content words to rank. The audience contains a
    # single verified user; a location still needs a first-person source cue.
    broad = " ".join(topic_question.strip(" ,，、?!。？").split())
    if window.basis == "utterance" and _GENERAL_UTTERANCE.fullmatch(broad if broad.isascii() else broad.replace(" ","")):
        scored = sorted(views, key=lambda r: r.recorded_at, reverse=True)
    elif (window.basis == "event" and _LOCATION_QUERY.search(broad) and _SELF_QUERY.search(broad)
          and not _content_terms(broad)):
        scored = sorted((r for r in views if (not r.subject or r.subject == r.speaker)
                         and _SELF.search(r.text) and _LOCATION_CUE.search(r.text) and not _HEARSAY.search(r.text)),
                        key=lambda r: r.recorded_at, reverse=True)
    else:
        # Graph expansion requires complete events with unique source IDs. Month
        # views can represent multiple independently dated clauses of one original.
        scored = rank_events(topic_question,views,date_basis=window.basis,source_roles=("user",),
                             reference_date=reference,limit=len(views))
    scored.sort(key=lambda r: cues[r.source_id,r.text] == "report_window" and window.basis == "event")
    kept, details = [], {}
    for event in scored:
        if event.source_id not in details:
            kept.append(originals[event.source_id])
            details[event.source_id] = {"cue": cues[event.source_id,event.text]}
            if window.basis == "event" and event.text != originals[event.source_id].text:
                details[event.source_id]["span"] = event.text
        if len(kept) == 8:
            break
    return kept, details
