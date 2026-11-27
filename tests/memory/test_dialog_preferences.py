"""Current owner evidence, legacy deliveries and erasure through the optional dialog backend."""
from uuid import uuid4

import pytest

from packages.protocol.contracts.delivery import exchange_turn_id
from packages.plugins.memory.dialog_backend import DialogBackend
from packages.protocol.contracts.identity import PlatformIdentity

pytestmark = [pytest.mark.anyio, pytest.mark.usefixtures("dialog_test_encoder")]
WHO = PlatformIdentity("matrix", "reader")


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
async def memory(tmp_path):
    backend = DialogBackend(tmp_path)
    await backend.initialize()
    backend.recorded_at = lambda: "2027-01-25T11:00:00+09:00"
    try:
        yield backend
    finally:
        await backend.close()


async def record(memory, text, day, *, delivery=None, room="home", who=WHO):
    delivery = delivery or uuid4().hex
    await memory.commit_delivered_exchange(who, text, "I like my own writing.", delivery_id=delivery,
                                          session_id=room, recorded_at=f"2027-01-{day:02}T11:00:00+09:00")
    return delivery


async def raw(memory, question, *, who=WHO, room="home"):
    return (await memory.recall(who, question, session_id=room)).raw_result


def tastes(result):
    return {r["value"] for r in result["claims"] if r["kind"] == "preference" and r["key"].startswith("interest:")}


async def test_caller_topic_preserves_original_and_filters_scope_quotes_and_future(memory):
    body = "I like jazz music. I like paper folding."
    ident = await record(memory, body, 11)
    await record(memory, 'I like your chamber music.', 12)
    await record(memory, 'My friend said “I like folk music.”', 13)
    await record(memory, 'I like private piano music.', 14, room="other")
    await record(memory, 'I like rock music.', 15, who=PlatformIdentity("matrix","other-reader"))
    await record(memory, 'I like electronic music.', 26)
    result = await raw(memory, "What music do I like?")
    assert tastes(result) == {"jazz music"}
    assert [(r["id"],r["original"]) for r in result["events"]] == [(exchange_turn_id(ident,"user"),body)]
    assert not (await memory.recall(WHO,"What music do I like?",session_id="home",allowed_scopes=())).context
    utterance = await raw(memory,"What did I say on January 12, 2027 about chamber music?")
    assert [r["original"] for r in utterance["events"]] == ['I like your chamber music.']
    assert not tastes(utterance)


@pytest.mark.parametrize("legacy",[False,True])
async def test_contradiction_as_of_forget_retry_and_reaffirmation(memory,legacy):
    await record(memory, "I like jazz music.", 10)
    withdrawal = uuid4().hex
    if legacy:
        event,claims = memory._encode(source_id=exchange_turn_id(withdrawal,"user"),role="user",
                                     speaker=WHO.platform_user_id,text="I don't like jazz music.",
                                     recorded_at="2027-01-12T11:00:00+09:00")
        assert not claims
        with memory._store(WHO,"home") as store:
            assert store.write(event, claims)  # a pre-upgrade confirmed receipt
    await record(memory,"I don't like jazz music.",12,delivery=withdrawal)
    await record(memory,"I don't like jazz music.",12,delivery=withdrawal)
    assert tastes(await raw(memory,"As of 2027-01-11, what are my hobbies?")) == {"jazz music"}
    result = await raw(memory,"What music do I like?")
    assert not result["events"] and not tastes(result)
    assert memory.forget_source(WHO,"home",exchange_turn_id(withdrawal,"user"))
    await record(memory,"I don't like jazz music.",12,delivery=withdrawal)
    after = await raw(memory,"What music do I like?")
    assert not after["events"] and not tastes(after)
    await record(memory,"I like jazz music.",14)
    assert tastes(await raw(memory,"What music do I like?")) == {"jazz music"}


@pytest.mark.parametrize("other",["I don't like your jazz music.", "I don't like jazz music tonight.",
                                  "My friend said, “I don't like jazz music.”", "I don't like jazz music at work.",
                                  "I don't like jazz music, except on Sundays."])
async def test_limited_or_unowned_negative_never_retires_durable_value(memory,other):
    await record(memory, "I like jazz music.", 10)
    ident = await record(memory,other,12)
    assert tastes(await raw(memory,"What music do I like?")) == {"jazz music"}
    memory.forget_source(WHO,"home",exchange_turn_id(ident,"user"))
    assert tastes(await raw(memory,"What music do I like?")) == {"jazz music"}


async def test_existing_explicit_interest_forms_and_hypotheses_stay_qualified(memory):
    await record(memory, "我做陶藝十年了，這一直是我的興趣。", 10)
    await record(memory, "我的興趣是賞鳥。", 11)
    await record(memory, "My hobby is rowing.", 12)
    await record(memory, "I practiced lettering.", 13)
    await record(memory, "I again practiced lettering.", 14)
    result = await raw(memory, "我的興趣是什麼？")
    assert tastes(result) == {"陶藝", "賞鳥", "rowing"}
    assert [r["value"] for r in result["claims"] if r["kind"] == "hypothesis"] == ["lettering"]


@pytest.mark.parametrize(("body","query","withdraw"), [
    ("I usually listen to chamber music.", "What music do I usually listen to?", "I don't like chamber music."),
    ("我經常聽室內樂。", "我平時聽哪些音樂？", "我不喜歡室內樂。"),
])
async def test_original_only_habit_and_exact_withdrawal(memory,body,query,withdraw):
    await record(memory,"Call me Ziggy.",9)
    await record(memory,body,11)
    result=await raw(memory,query)
    assert [row["original"] for row in result["events"]] == [body]
    assert not result["claims"]
    ident=await record(memory,withdraw,12)
    assert not (await raw(memory,query))["events"]
    memory.forget_source(WHO,"home",exchange_turn_id(ident,"user"))
    assert not (await raw(memory,query))["events"]
    await record(memory,body,13)
    assert [row["original"] for row in (await raw(memory,query))["events"]] == [body]


@pytest.mark.parametrize("body",["I like chamber music.","I usually listen to chamber music."])
async def test_late_delivery_of_earlier_source_after_withdrawal_was_erased(memory,body):
    from sqlite3 import connect

    removed="I don't like chamber music."
    ident=await record(memory,removed,12)
    assert memory.forget_source(WHO,"home",exchange_turn_id(ident,"user"))
    await record(memory,removed,12,delivery=ident)
    with connect(memory.path) as db:
        assert not db.execute("SELECT text FROM dialog_event").fetchall()
        assert not db.execute("SELECT quote FROM dialog_claim").fetchall()
        hashes = db.execute("SELECT series_hash FROM dialog_erased_revision").fetchall()
        assert hashes and all(len(row[0])==64 for row in hashes)
    await record(memory,body,10)
    result=await raw(memory,"What music do I like?")
    assert not result["events"] and not tastes(result)
    # A different audience/speaker and a genuinely later reaffirmation are independent.
    other=PlatformIdentity("matrix","other-owner")
    await record(memory,body,10,who=other)
    assert (await raw(memory,"What music do I like?",who=other))["events"]
    await record(memory,body,13)
    assert (await raw(memory,"What music do I like?"))["events"]


async def test_compliment_not_materialized_and_dirty_legacy_receipt_hidden_on_replay(memory):
    import sqlite3

    sentence = "I like your painting."
    ident = await record(memory,sentence,10)
    source_id = exchange_turn_id(ident,"user")
    key = "interest:your painting"
    with sqlite3.connect(memory.path) as db:
        seq, original, signature = db.execute("SELECT seq,text,signature FROM dialog_event WHERE source_id=?",
                                               (source_id,)).fetchone()
        assert original == sentence and not db.execute("SELECT key FROM dialog_claim WHERE event_seq=?",(seq,)).fetchall()
        # An old encoder originally materialized this row under the same input signature.
        db.execute("INSERT INTO dialog_claim(event_seq,kind,key,value,quote) VALUES(?,'preference',?,?,?)",
                   (seq,key,"your painting","I like your painting"))
    await record(memory,sentence,10,delivery=ident)
    with memory._store(WHO,"home") as store:
        assert store.current("preference",key) is None
        assert not store.history("preference",key)
        assert not store.claims_for_sources([source_id],"preference")
    assert not (await raw(memory,"What are my hobbies?"))["events"]
    with sqlite3.connect(memory.path) as db:
        assert db.execute("SELECT text,signature FROM dialog_event WHERE seq=?",(seq,)).fetchone() == (sentence,signature)
        assert db.execute("SELECT count(*) FROM dialog_claim WHERE event_seq=?",(seq,)).fetchone()[0] == 1


async def test_tentative_practice_cannot_resurrect_a_retired_interest(memory):
    await record(memory, "I practiced lettering.", 10)
    await record(memory, "I again practiced lettering.", 11)
    withdrawn = await record(memory, "I don't like lettering.", 12)
    for erase in (False, True):
        if erase:
            memory.forget_source(WHO,"home",exchange_turn_id(withdrawn,"user"))
        result = await raw(memory, "What are my hobbies?")
        assert not result["events"] and not result["claims"]
