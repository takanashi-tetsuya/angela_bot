"""Synthetic direct-account and calendar regressions independent of LoCoMo."""
from types import SimpleNamespace

import pytest

from packages.plugins.memory.src.sennmem.dialog_recall import dated_source_rank, rank_events, resolve_event_day, temporal_query_basis


def account(key, text, *, speaker="Mira", day="2028-04-02", **extras):
    return SimpleNamespace(source_id=key, role="user", text=text, speaker=speaker,
                           recorded_at=day, event_on=None, topic="", subject="", **extras)


def selected(question, history, **options):
    return [row.source_id for row in rank_events(question, history, **options)]


@pytest.mark.parametrize(("question", "basis"), [
    ("What did Mira say about her pottery work on 2 April 2028?", "utterance"),
    ("What instrument is Mira playing on 2 April 2028?", "state"),
    ("As of 2 April 2028, where does Mira live?", "state"),
    ("What project did Mira recently start as of 2 April 2028?", "recent_report"),
    ("What did Mira do on 2 April 2028?", "event"),
    ("What did Mira say she performed on 2 April 2028?", "event"),
])
def test_query_calendar_basis(question, basis):
    assert temporal_query_basis(question) == basis


def test_current_state_is_a_same_day_self_report():
    history = [
        account("direct", "I'm playing the bassoon.", reported_on="2028-04-02"),
        account("past", "Yesterday I played my instrument in the park."),
        account("other", "Mira is playing my instrument.", speaker="Noel"),
        account("question", "Am I playing my instrument too loudly?"),
        account("quote", 'Noel said, "I am playing an instrument."'),
        account("reported", "Noel thinks I am playing an instrument."),
        account("plan", "I'm planning to borrow an instrument."),
        account("clause", "I am resting, but my sister is playing an instrument."),
        account("older", "I am playing the harp.", day="2028-04-01"),
        account("past-perfect", "I have played the same instrument before."),
    ]
    assert selected("What instrument is Mira playing on 2 April 2028?", history) == ["direct"]
    assert selected("Where does Mira live as of April 3rd, 2028?", history) == []


def test_reporting_something_recently_does_not_date_its_occurrence():
    history = [
        account("recent", "I just started a ceramics course."),
        account("same-day-only", "I studied a ceramics course."),
        account("plan", "I recently decided I will start a ceramics course."),
        account("quoted", "Noel said 'I recently enrolled in the ceramics course'."),
        account("future", "I recently scheduled the ceramics course for tomorrow."),
        account("just-emphasis", "I just love the ceramics course."),
        account("other", "I recently started a ceramics course.", speaker="Noel"),
        account("older", "I just started a ceramics course.", day="2028-03-25"),
    ]
    assert selected("What course did Mira recently start as of April 2, 2028?", history) == ["recent"]
    assert selected("What course did Mira start on April 2, 2028?", history) == []


def test_speech_date_binds_to_reporter_even_when_two_people_are_named():
    history = [account("speaker", "Noel's pottery was delightful yesterday."),
               account("other", "Mira thought my pottery was delightful.", speaker="Noel"),
               account("elsewhere", "Noel's pottery was beautiful.", day="2028-04-04")]
    assert selected("What did Mira say about Noel's pottery on 2 April 2028?", history) == ["speaker"]
    assert selected("What did Rowan say about Noel's pottery on 2 April 2028?", history) == []


def test_own_words_and_spoken_questions_are_attributed_to_the_reporter():
    history = [account("own", 'I asked, "Did the kiln crack?"'),
               account("in-person", "Did the kiln crack?"),
               account("quoted", 'Noel asked, "Did the kiln crack?"'),
               account("other", "The kiln cracked yesterday.", speaker="Noel")]
    assert set(selected("What did Mira say about the kiln on April 2, 2028?", history)) == {"own", "in-person"}
    assert selected("What did Mira do with the kiln on April 2, 2028?", history) == []


@pytest.mark.parametrize(("reference", "expected"), [
    ("two weeks ago", "2027-12-21"), ("a day ago", "2028-01-03"),
    ("two or three days ago", None), ("三天前", "2028-01-01"), ("兩週前", "2027-12-21"),
    ("三到五天前", None), ("二十三天前", None), ("昨晚", "2028-01-03"),
    ("this morning", "2028-01-04"), ("last night", "2028-01-03"),
])
def test_relative_event_day_uses_local_reporting_day(reference, expected):
    assert resolve_event_day(reference, "2028-01-04T00:01:00+09:00") == expected


def test_dated_rank_finds_original_without_caption_inference():
    rows = [{"id": key, "speaker": "Mira", "date": "2028-04-02", "text": text}
            for key, text in (("unrelated", "It was beautiful. [Sharing image: I am playing an instrument.]"),
                              ("source", "I am playing the oboe."))]
    assert dated_source_rank("What instrument is Mira playing on 2 April 2028?", rows, ["unrelated"]) == ["source"]
