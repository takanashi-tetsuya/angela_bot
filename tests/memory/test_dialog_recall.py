"""A reminder or a report date must not become evidence for a completed event."""
from datetime import date
import pytest

from packages.plugins.memory.src.sennmem.dialog_memory import DialogMemory, Event
from packages.plugins.memory.src.sennmem.dialog_recall import dated_source_rank, rank_events, resolve_event_day


def event(source_id, text, *, speaker="星晴", day="2026-11-11T01:20:00+09:00", role="user", **kwargs):
    return Event(source_id, role, speaker, day, text, **kwargs)


@pytest.mark.parametrize(("source", "anchor", "expected"), [
    ("October 2nd, 2026", None, "2026-10-02"),
    ("2026 年 11 月 10 日", None, "2026-11-10"),
    ("11 月 10 日", "2026-11-22", "2026-11-10"),
    ("三天的練習", "2026-11-22", None),
    ("11 月 10 日", None, None),
    ("2 April, 2028", None, "2028-04-02"),
    ("yesterday", "2028-01-01T00:01:00+09:00", "2027-12-31"),
    ("3 weeks ago", "2027-01-05", "2026-12-15"),
    ("yesterday and tomorrow", "2027-01-05", None),
    ("before November 10, 2026", None, None),
    ("2026 年 11 月 10 日之前", None, None),
    ("2026-02-29", None, None),
    ("before yesterday", "2027-01-05", None),
])
def test_one_exact_date(source, anchor, expected):
    assert resolve_event_day(source, anchor) == expected


def test_record_and_event_date_differ_and_query_time_is_local():
    history = [event("correct", "昨天我在廣島演出。"), event("later", "今天我在橫濱演出。"),
               event("different-event", "昨天我在東京買書。"), event("quote", "她說：「昨天我在神戶演出。」")]
    hits = rank_events("11 月 10 日我在哪座城市演出？", history, reference_date="2026-11-22")
    assert [row.source_id for row in hits] == ["correct"]
    assert hits[0] is history[0]


@pytest.mark.parametrize("where", ["在哪座城市", "在哪個城市", "在哪一個城市", "在哪裡", "在什么地方"])
def test_first_person_location_without_an_activity_word(where):
    history = [event("self", "昨天我在京都。"),
               event("sister", "昨天我妹妹在福岡。", subject="妹妹"),
               event("sibling-no-annotation", "昨天我妹妹在奈良。"),
               event("report", "昨天她告訴我她在廣島。"),
               event("third", "昨天妹妹在大阪。")]
    result = rank_events(f"11月10日我{where}？", history, reference_date="2026-11-22")
    assert [row.source_id for row in result] == ["self"]


def test_source_and_event_question_bind_different_dates():
    history = [event("report", "Yesterday I was in Kyoto.", speaker="Rei"),
               event("other", "Today I am in Akashi.", day="2026-11-10", speaker="Mako")]
    assert [r.source_id for r in rank_events("What did Rei say on 2026-11-11?", history)] == ["report"]
    assert not rank_events("Where was Rei on 2026-11-11?", history)
    assert [r.source_id for r in rank_events("Where was Rei on 2026-11-10?", history)] == ["report"]


def test_database_reopen_retains_local_report_day(tmp_path):
    path = tmp_path / "events.sqlite"
    memory = DialogMemory(path, "telegram:synthetic:room")
    memory.write(event("after-midnight", "Yesterday I was in Kobe.", speaker="Rei",
                       day="2026-11-11T00:01:00+09:00", event_on="2026-11-10"))
    memory.close()
    memory = DialogMemory(path, "telegram:synthetic:room")
    try:
        rows = memory.events()
        assert rows[0].recorded_at.startswith("2026-11-10")
        assert rows[0].reported_on == "2026-11-11"
        for q in ("Where was Rei on 2026-11-10?", "What did Rei say on 2026-11-11?"):
            assert [r.source_id for r in rank_events(q, rows)] == ["after-midnight"]
        assert rank_events("Where was Rei on 2026-11-09?", rows) == []
    finally:
        memory.close()


def test_what_unsupported_and_plans_do_not_support_observed_events():
    history = [event("other", "Yesterday I played chess in Taipei.", speaker="Rei"),
               event("plan", "I plan to paint in Kochi on 2026-11-10.", speaker="Rei"),
               event("other-actor", "Yesterday I played flute in Kyoto.", speaker="Mako")]
    assert not rank_events("Where did Rei paint on 2026-11-10?", history)
    assert not rank_events("Where was Rei on 2026-11-10 and 2026-11-11?", history)
    assert not rank_events("Where was Rei before 2026-11-10?", history)
    assert not rank_events("Where was Rei on 2026-11-10?", history, event_on=date(2026,11,11))


def test_same_day_same_name_different_clause_and_quotation():
    history = [event("mixed", "Today I was in Nagoya. Yesterday I took a nap.", speaker="Rei"),
               event("quoted", 'Mako said, "Yesterday I was in Kyoto."', speaker="Rei")]
    assert not rank_events("Where was Rei on 2026-11-10?", history)


def test_roles_scope_and_abstention():
    rows = [event("user", "我去看了小提琴演奏。"), event("assistant", "我去看了鋼琴演奏。",role="assistant"),
            event("document", "我去看了鋼琴演奏。",role="document")]
    assert [r.source_id for r in rank_events("我去看了什麼演奏？", rows)] == ["user"]
    assert [r.source_id for r in rank_events("鋼琴", rows,source_roles={"assistant"})] == ["assistant"]
    assert not rank_events("尋找孔雀羽毛",rows)
    assert not rank_events("鋼琴", rows,topic="圍棋")


def test_recent_equal_support_only_when_unconstrained():
    rows = [event("old","My hobby is watercolor.",day="2026-06-01",speaker="Rei"),
            event("new","My hobby is watercolor.",speaker="Rei")]
    assert [r.source_id for r in rank_events("watercolor",rows)] == ["new","old"]
    assert not rank_events("watercolor on 2026-06-01",rows)  # report date alone is insufficient


def test_source_guard_reaches_beyond_original_list_and_rejects_foreign_ids():
    records = [dict(id="ranked",speaker="Rei",date="10:12 pm on 11 November, 2026",
                    text="Today I visited Sendai."),
               dict(id="off-list",speaker="Rei",date="10:12 pm on 11 November, 2026",
                    text="Yesterday I stayed in Fukuoka."),
               dict(id="graph",speaker="Rei",date="10:12 pm on 11 November, 2026",
                    text="I have always wanted to see Japan. [Sharing image: Yesterday I was in Osaka.]")]
    q = "Which city was Rei in on 10 November, 2026?"
    assert dated_source_rank(q,records,["ranked"],["graph"]) == ["off-list"]
    assert dated_source_rank("Which cities does Rei like?",records,["ranked"]) is None
    assert dated_source_rank("Where was Rei on 2026-11-04?",records,["ranked"]) == []
    with pytest.raises(ValueError,match="outside"):
        dated_source_rank(q,records,["unknown"])
