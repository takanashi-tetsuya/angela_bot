"""Indirect method reports stay attributable, audience-scoped and revisable across erasure."""
import sqlite3
from uuid import uuid4

import pytest

from packages.protocol.contracts.delivery import exchange_turn_id
from packages.plugins.memory.dialog_backend import DialogBackend
from packages.protocol.contracts.identity import PlatformIdentity


pytestmark = [pytest.mark.anyio, pytest.mark.usefixtures("dialog_test_encoder")]
OWNER = PlatformIdentity("matrix","method-owner")
OTHER = PlatformIdentity("matrix","method-neighbor")


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
async def backend(tmp_path):
    memory = DialogBackend(tmp_path)
    await memory.initialize()
    memory.recorded_at = lambda:"2027-06-22T14:00:00+09:00"
    try:
        yield memory
    finally:
        await memory.close()


async def record(mem, body, day, *, who=OWNER, room="private", delivery=None):
    ident=delivery or uuid4().hex
    await mem.commit_delivered_exchange(who,body,"I also play chess to unwind.",delivery_id=ident,session_id=room,
                                         recorded_at=f"2027-06-{day:02}T08:00:00+09:00")
    return ident


async def recall(mem, q, **opts):
    return (await mem.recall(opts.pop("who",OWNER),q,session_id=opts.pop("room","private"),**opts)).raw_result


def originals(raw):
    return [r["original"] for r in raw["events"]]


async def test_method_spans_are_attributed_and_never_become_native_preferences(backend):
    own="I play the cello to unwind."
    delivery=await record(backend,"My neighbor makes pottery. "+own,11)
    await record(backend,"I sketch to unwind.",12,who=OTHER)
    await record(backend,"I go skating to unwind.",13,room="other")
    await record(backend,"I sing to unwind.",26)
    result=await recall(backend,"How do I usually unwind?")
    assert originals(result)==[own]
    event=result["events"][0]
    assert event["speaker"]==OWNER.platform_user_id and event["id"]==exchange_turn_id(delivery,"user")
    start,end=event["method_evidence"]["source_span"]
    assert ("My neighbor makes pottery. "+own)[start:end]==own
    assert not result["claims"] and not (await recall(backend,"How do I usually unwind?",allowed_scopes=()))["events"]
    with backend._store(OWNER,"private") as store:
        assert not store.current_claims("preference")
    with sqlite3.connect(backend.path) as db:
        assert db.execute("SELECT count(*) FROM dialog_claim WHERE kind='preference'").fetchone()[0]==0


@pytest.mark.parametrize(("prior","withdraw","query"), [
    ("I play the cello to unwind.","I stopped playing the cello to unwind.","How do I usually unwind?"),
    ("我用寫日記整理想法。","我現在改用心智圖整理想法。","我平常怎麼整理想法？"),
])
async def test_forgotten_withdrawal_or_replacement_blocks_late_older_delivery(backend,prior,withdraw,query):
    ident=await record(backend,withdraw,14)
    assert backend.forget_source(OWNER,"private",exchange_turn_id(ident,"user"))
    await record(backend,withdraw,14,delivery=ident)
    await record(backend,prior,12)
    assert not originals(await recall(backend,query))
    await record(backend,prior,12,who=OTHER)
    assert originals(await recall(backend,query,who=OTHER))==[prior]
    with sqlite3.connect(backend.path) as db:
        rows=db.execute("SELECT series_hash FROM dialog_erased_revision").fetchall()
        assert rows and all(len(r[0])==64 for r in rows)
        assert not db.execute("SELECT 1 FROM dialog_event WHERE text=?",(withdraw,)).fetchall()
    await record(backend,prior,16)
    assert originals(await recall(backend,query))==[prior]


async def test_existing_deliveries_read_without_semantic_rewrite(backend):
    body="我一心煩就去河堤走兩圈。"
    dl=await record(backend,body,10)
    with sqlite3.connect(backend.path) as db:
        before=db.execute("SELECT seq,source_id,signature,text FROM dialog_event").fetchall()
    assert originals(await recall(backend,"我平常怎麼放鬆？"))==[body]
    await record(backend,body,10,delivery=dl)
    with sqlite3.connect(backend.path) as db:
        assert db.execute("SELECT seq,source_id,signature,text FROM dialog_event").fetchall()==before


async def test_withdrawal_scoped_to_setting_cannot_remove_other_method_reports(backend):
    weekend="I play the cello to unwind on weekends."
    tuesday="I play the cello to unwind on Tuesdays."
    await record(backend,weekend,10)
    await record(backend,tuesday,11)
    ident=await record(backend,"I stopped playing the cello to unwind on Tuesdays.",12)
    for erase in (False,True):
        if erase:
            backend.forget_source(OWNER,"private",exchange_turn_id(ident,"user"))
        assert originals(await recall(backend,"How do I usually unwind?"))==[weekend]
    await record(backend,tuesday,14)
    assert set(originals(await recall(backend,"How do I usually unwind?")))=={weekend,tuesday}


async def test_monthly_utterance_retains_the_users_quoted_plan(backend):
    body="I plan to read to unwind."
    await record(backend,body,11)
    assert not originals(await recall(backend,"How do I usually unwind?"))
    spoken=await recall(backend,"What did I say in June 2027?")
    assert originals(spoken)==[body]


async def test_exact_locator_refers_to_own_statement_after_identical_quotation(backend):
    own="I play the cello to unwind."
    body=f"She wrote “{own}” in her book. {own}"
    await record(backend,body,10)
    result=await recall(backend,"How do I usually unwind?")
    assert originals(result)==[own]
    start,end=result["events"][0]["method_evidence"]["source_span"]
    assert body[start:end]==own and start==body.rfind(own)
