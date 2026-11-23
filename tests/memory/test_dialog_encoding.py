from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from packages.plugins.memory.src.sennmem.dialog_encoding import encode_turn
from packages.plugins.memory.src.sennmem.dialog_memory import DialogMemory


def encode(text, role="user"):
    return encode_turn(source_id="turn:1", role=role, speaker="u1",
                       recorded_at=datetime(2026, 11, 21, 18, tzinfo=ZoneInfo("Asia/Tokyo")), text=text)


@pytest.mark.parametrize("text", [
    "她說：「我喜歡航海。」",
    "如果天氣好，明天下午提醒我登山。",
    "朋友說，如果我遲到，請叫我小林。",
    "I like hiking today.",
    "我喜歡星圖嗎？",
    "The story is about someone who said, call me Jenny.",
])
def test_quoted_hypothetical_temporary_or_question_is_only_an_episode(text):
    event, claims = encode(text)
    assert event.text == text and not claims


@pytest.mark.parametrize("role", ["assistant", "document", "system"])
def test_roles_never_derive_first_person_user_preference(role):
    event, claims = encode("請叫我小林。", role)
    assert event.role == role and not claims


@pytest.mark.parametrize("text,expected", [
    ("明天下午問我底座修好了沒。", "2026-11-22T15:00:00+09:00"),
    ("明天下午三點半提醒我製琴。", "2026-11-22T15:30:00+09:00"),
    ("明天上午九點二十五分提醒我製琴。", "2026-11-22T09:25:00+09:00"),
    ("明天 09:35 提醒我跟進排練。", "2026-11-22T09:35:00+09:00"),
    ("Remind me about rehearsal tomorrow at 4:00 pm.", "2026-11-22T16:00:00+09:00"),
    ("今天 15:00 提醒我排練。", None),
    ("明天下午 25:00 提醒我排練。", None),
    ("明天 12:90 提醒我排練。", None),
])
def test_civil_clock_preserves_given_precision_and_verbatim_source(text, expected):
    event, claims = encode(text)
    if expected:
        claim, = claims
        assert claim.kind == "appointment" and claim.due_at == expected and claim.quote in text
        assert event.event_on is None
    else:
        assert not claims


def test_observation_and_own_declaration_have_distinct_authority():
    _, (weak,) = encode("我又去練習陶藝。")
    _, (strong,) = encode("我做陶藝十年了，這一直是我的興趣。")
    assert (weak.kind, strong.kind) == ("hypothesis", "preference")
    assert weak.key == strong.key == "interest:陶藝"


def test_unpunctuated_multiline_and_retraction_do_not_mix_claims():
    _, claims = encode("請叫我小青\n我不再喜歡陶藝。")
    assert [(c.kind, c.key, c.value) for c in claims] == [
        ("preference", "address", "小青"), ("retract", "interest:陶藝", "陶藝")]


def test_conditional_and_multiple_dates_do_not_supply_a_single_observed_date():
    for text in ("如果明天演出就太好了。", "昨天住在神戶，今天到了京都。"):
        event, _ = encode(text)
        assert event.event_on is None


def test_different_report_day_and_event_date_on_reopen(tmp_path):
    db = tmp_path / "episode.sqlite"
    event, claims = encode("昨天在高松見了策展人。")
    with_store = DialogMemory(db, "one")
    try:
        assert with_store.write(event, claims)
    finally:
        with_store.close()
    reopened = DialogMemory(db, "one")
    try:
        assert reopened.events()[0].event_on == "2026-11-20"
    finally:
        reopened.close()


def test_negative_forms_question_without_mark_and_intended_time():
    assert not encode("我喜歡柚子嗎")[1]
    assert not encode("她說，‘Call me Jo.’")[1]
    assert encode("明天我打算去京都。")[0].event_on is None
    _, claims = encode("Do not ask me about Woodwork.")
    assert claims[0].key == "woodwork"
