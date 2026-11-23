from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

import pytest

from packages.plugins.memory.src.sennmem.dialog_memory import Claim, DialogMemory, Event


def event(id_, day, text, **props):
    return Event(id_, props.pop('role', 'user'), props.pop('speaker', 'Alice'),
                 f'2026-10-{day:02}T12:30:00+02:00', text, **props)


def append(store, seq, day, kind, key, value, text, due_at=None):
    item = event(seq, day, text)
    return store.write(item, [Claim(kind, key, value, text, due_at=due_at)])


@pytest.fixture
def memory(tmp_path):
    store = DialogMemory(tmp_path / 'private.sqlite', 'telegram:private:1')
    yield store
    store.close()


def test_two_dates_and_original_text_survive_restart(tmp_path):
    path = tmp_path / 'db'
    memory = DialogMemory(path, 'home')
    sample = event('1', 4, 'Yesterday I was in Boston.', subject='Calvin', topic='visit', event_on='2026-10-03')
    assert memory.write(sample)
    assert not memory.write(sample)
    identity = memory.storage_identity
    memory.close()
    again = DialogMemory(path, 'home')
    try:
        assert again.storage_identity == identity
        saved, = again.events()
        assert saved.event_on == '2026-10-03'
        assert saved.recorded_at == '2026-10-04T10:30:00.000000+00:00'
        assert saved.text == sample.text and saved.speaker == 'Alice'
        with pytest.raises(ValueError, match='reused'):
            again.write(event('1', 5, 'A different text'))
    finally:
        again.close()


@pytest.mark.parametrize('role', ['assistant', 'document', 'system'])
def test_roles_can_be_recalled_but_cannot_establish_user_preferences(memory, role):
    sample = event(role, 1, 'I like pottery.', role=role)
    with pytest.raises(ValueError):
        memory.write(sample, [Claim('preference', 'interest', 'pottery', 'I like pottery.')])
    assert not memory.events()
    assert memory.write(sample)
    assert memory.current('preference', 'interest') is None


def test_invalid_quote_or_duplicate_claim_rolls_back_whole_event(memory):
    sample = event('s', 1, 'I prefer tea')
    pref = Claim('preference', 'drink', 'tea', 'tea')
    with pytest.raises(ValueError, match='quote'):
        memory.write(sample, [pref, Claim('preference', 'address', 'Ron', 'Ron')])
    assert not memory.events()
    with pytest.raises(ValueError, match='duplicate'):
        memory.write(sample, [pref, pref])
    assert memory.write(sample, [pref])
    assert memory.current('preference', 'drink')['quote'] == 'tea'


def test_user_correction_retains_old_date_and_quotes(memory):
    append(memory,'b',4,'preference','address','小禾','叫我小禾。')
    append(memory,'a',3,'preference','address','老師','叫我老師。')
    assert memory.current('preference','address')['value'] == '小禾'
    assert memory.current('preference','address','2026-10-03T23:00:00Z')['value'] == '老師'
    assert [r['source_id'] for r in memory.history('preference','address')] == ['a','b']
    append(memory,'c',5,'retract','address','老師','別再叫我老師。')
    assert memory.current('preference','address')['value'] == '小禾'
    append(memory,'d',6,'retract','address','小禾','也別叫我小禾。')
    assert memory.current('preference','address') is None
    assert memory.forget_source('d')
    assert memory.current('preference','address') is None
    append(memory,'e',7,'preference','address','小禾','還是叫我小禾吧。')
    assert memory.current('preference','address')['source_id'] == 'e'


def test_hypotheses_require_independent_evidence_and_are_kept_as_tentative(memory):
    key = 'interest:models'
    for id_, day, text in [('a',1,'I built the blue model.'), ('clone',2,'I built the blue model.'),
                           ('b',3,'Today I fitted a new tank kit.')]:
        append(memory,id_,day,'hypothesis',key,'models',text)
    derived = memory.current('hypothesis',key)
    assert derived['support_ids'] == ['a','b'] and derived['support_count'] == 2
    assert memory.current('preference',key) is None
    memory.forget_source('b')
    assert memory.current('hypothesis',key)['support_count'] == 1


def test_due_withdrawal_and_later_oneoff_do_not_change_standing_permission(memory):
    key = 'layout'
    assert not memory.allows(key)
    append(memory,'a',1,'boundary',key,'deny','Please do not check on layout.')
    append(memory,'b',2,'appointment',key,'ask','Just tomorrow ask about layout.','2026-10-03T12:30:00Z')
    assert not memory.due('2026-10-03T11:00:00Z')
    only, = memory.due('2026-10-03T13:00:00Z')
    assert only['source_id'] == 'b' and not memory.allows(key)
    assert memory.consume('b',key,'2026-10-03T13:00:00Z')
    assert not memory.consume('b',key,'2026-10-03T13:00:01Z')
    assert not memory.due('2026-10-03T14:00:00Z')
    assert memory.history('appointment',key,'2026-10-02T20:00:00Z')[0]['consumed_at'] is None
    append(memory,'c',4,'appointment',key,'ask','Check on the layout tomorrow.','2026-10-05T15:00:00Z')
    append(memory,'d',5,'boundary',key,'deny',"On second thought, don't ask.")
    append(memory,'e',6,'boundary',key,'allow','You can ask in future.')
    assert memory.allows(key)
    assert not memory.due('2026-10-06T22:00:00Z')
    assert memory.forget_source('d')
    assert not memory.due('2026-10-06T22:00:00Z')


def test_global_and_specific_permissions_follow_time_with_specificity_tiebreak(memory):
    append(memory,'g',1,'boundary','*','allow','You may ask about anything.')
    append(memory,'s',2,'boundary','pottery','deny','Except pottery.')
    assert memory.allows('music') and not memory.allows('pottery')
    msg = event('x',3,'Stop asking me, except about music.')
    memory.write(msg,[Claim('boundary','*','deny','Stop asking me'), Claim('boundary','music','allow','except about music')])
    assert memory.allows('music') and not memory.allows('other')
    assert memory.allows('other','2026-10-01T19:00:00Z')


def test_erasure_removes_derived_and_replay_and_never_reinstates_stale_state(tmp_path):
    path = tmp_path / 'db'
    a, b = DialogMemory(path,'private'), DialogMemory(path,'group')
    try:
        append(a,'old',1,'preference','address','先生','請叫我先生。')
        msg = event('s',2,'Call me Willow.',subject='profile-card')
        pref = Claim('preference','address','Willow',msg.text)
        a.write(msg,[pref])
        b.write(msg,[pref])
        assert a.forget_subject('profile-card') == 1
        assert not a.write(msg,[pref])
        assert a.current('preference','address') is None
        assert a.current('preference','address','2026-10-01T15:00:00Z')['source_id'] == 'old'
        assert [e.source_id for e in a.events()] == ['old']
        assert b.current('preference','address')['quote'] == 'Call me Willow.'
        assert a.forget_subject('profile-card') == 0
        assert not a.forget_source('delayed')
        assert not a.write(event('delayed',2,'Late delivery'))
    finally:
        a.close()
        b.close()


def test_concurrent_claims_deliver_only_once(tmp_path):
    path = tmp_path / 'db'
    memory = DialogMemory(path,'scope')
    append(memory,'s',1,'appointment','music','ask','Ask me tomorrow.','2026-10-02T12:30:00Z')
    memory.close()
    def consume(_):
        other = DialogMemory(path,'scope')
        try:
            return other.consume('s','music',datetime(2026,10,2,14,tzinfo=timezone.utc))
        finally:
            other.close()
    with ThreadPoolExecutor(max_workers=4) as pool:
        assert sum(pool.map(consume,range(8))) == 1


def test_timestamp_contract_rejects_ambiguous_time_and_past_reservations(memory):
    with pytest.raises(ValueError):
        memory.write(Event('q','user','Alice','2026-11-22T04:00','hi'))
    with pytest.raises(ValueError):
        append(memory,'s',4,'appointment','layout','ask','Ask me later.','2026-10-01T12:30:00Z')
    assert not memory.events()


def test_local_report_day_survives_utc_midnight_roundtrip(tmp_path):
    from packages.plugins.memory.src.sennmem.dialog_encoding import encode_turn
    from packages.plugins.memory.src.sennmem.dialog_recall import rank_events
    path = tmp_path / 'db'
    memory = DialogMemory(path, 'a')
    dt = '2026-11-22T00:30:00+09:00'
    event, claims = encode_turn(source_id='n',role='user',speaker='Ana',recorded_at=dt,
                                 text='Yesterday I was in Boston.')
    assert memory.write(event,claims)
    memory.close()
    new = DialogMemory(path,'a')
    try:
        same, = new.events()
        assert same.reported_on == '2026-11-22' and same.recorded_at.startswith('2026-11-21T15:30')
        assert same.event_on == '2026-11-21'
        assert not new.write(same,claims)
        assert rank_events('Where was Ana on November 21?', [same],reference_date=dt) == [same]
        assert rank_events('Where was Ana on November 20?', [same],reference_date=dt) == []
    finally:
        new.close()


def test_filtered_effective_state_and_subject_erasure_from_natural_text(memory):
    from packages.plugins.memory.src.sennmem.dialog_encoding import encode_turn
    for i, text in enumerate(['請叫我小禾。', '以後請叫我小杉。', '今天我去練習攀岩。', '我喜歡拉琴。']):
        e, claims = encode_turn(source_id=str(i),role='user',speaker='p',recorded_at=f'2026-11-0{i+1}T12:00+08:00',text=text)
        assert memory.write(e, claims)
    assert [r['value'] for r in memory.current_claims('preference',source_ids=['0'])] == ['小杉']
    assert memory.current_claims('preference',source_ids=[]) == []
    assert [r['key'] for r in memory.current_claims('preference',source_ids=['3'],include_keys=['address'])] == ['address','interest:拉琴']
    assert memory.forget_subject('攀岩') == 1
    assert not memory.current_claims('hypothesis')
    assert memory.forget_subject('p') == 3
    assert not memory.events()


def test_earlier_named_denial_stops_composite_and_broad_invitation_cannot_bypass(memory):
    append(memory,'a',1,'boundary','*','allow','Usually you can ask.')
    append(memory,'b',2,'boundary','稻米','deny','不用問稻米。')
    append(memory,'c',3,'boundary','木琴','allow','可以問木琴。')
    assert not memory.allows('稻米試種') and memory.allows('木琴')
    assert not memory.allows('木琴與稻米') and memory.allows('陶器')
    append(memory,'d',4,'boundary','稻米試種','allow','可以問稻米試種。')
    assert memory.allows('稻米試種') and not memory.allows('稻米育種')


@pytest.mark.parametrize('veto,key,should_cancel', [
    ('木琴','木琴排練',True),('木琴排練','木琴',True),('art','party',False),
    ('art','Fine Art Fair',True),('sam','samurai',False)])
def test_composite_appointment_erasing_withdrawal_never_revives(memory,veto,key,should_cancel):
    append(memory,'a',1,'appointment',key,'ask','Ask me on Friday.','2026-10-08T11:00:00Z')
    append(memory,'b',2,'boundary',veto,'deny','I withdraw permission for that topic.')
    assert bool(memory.due('2026-10-08T11:05:00Z')) != should_cancel
    assert memory.forget_source('b')
    assert bool(memory.due('2026-10-08T11:05:00Z')) != should_cancel


def test_room_can_retire_one_appointment_before_due_without_marking_it_sent(memory):
    append(memory,'a',1,'appointment','book','ask','Ask me about book.','2026-10-04T11:00:00Z')
    assert not memory.retire_appointment('wrong','book','2026-10-02T12:00:00Z')
    assert memory.retire_appointment('a','book','2026-10-02T12:00:00Z')
    assert not memory.retire_appointment('a','book','2026-10-02T12:00:00Z')
    assert not memory.due('2026-10-04T11:00:00Z')
    row, = memory.claims_for_sources(['a'], 'appointment')
    assert row['consumed_at'] is None and row['retired_at'] is not None
    assert memory.current('appointment','book','2026-10-01T20:00:00Z')['retired_at'] is None


def test_declared_delivery_window_and_asof_replay(memory):
    e = Event('n','user','u','2026-11-22T17:00:00+09:00','今晚 22:30 提醒我還書。')
    c = Claim('appointment','還書','提醒','22:30 提醒我還書',
              due_at='2026-11-22T22:30:00+09:00',deliver_at='2026-11-23T08:00:00+09:00')
    memory.write(e,[c])
    assert not memory.due('2026-11-22T23:00:00+09:00')
    assert not memory.consume('n','還書','2026-11-23T07:59:59+09:00')
    for instant in ('2026-11-23T08:00:00+09:00','2026-11-23T10:00:00+09:00'):
        row, = memory.due(instant)
        assert row['source_id']=='n' and memory.current('appointment','還書',instant) == row
    late = '2026-11-23T10:00:01+09:00'
    assert not memory.due(late) and not memory.consume('n','還書',late)
    assert memory.current('appointment','還書',late) is None
    assert memory.history('appointment','還書')[0]['quote'] == '22:30 提醒我還書'
    assert memory.consume('n','還書','2026-11-23T09:59:00+09:00')
    assert not memory.due('2026-11-23T10:00:00+09:00')


def test_same_day_reminder_expires_after_actual_window(memory):
    append(memory,'s',3,'appointment','garden','ask','Ask about the garden.','2026-10-04T12:00:00Z')
    assert memory.due('2026-10-04T14:00:00Z')[0]['deliver_at'] == memory.due('2026-10-04T14:00:00Z')[0]['due_at']
    assert not memory.due('2026-10-04T14:00:00.000001Z')
    assert memory.current('appointment','garden','2026-10-05T12:00:00Z') is None


def test_new_global_instruction_can_follow_a_forgotten_global_veto(memory):
    append(memory,'f',1,'boundary','*','deny','Do not contact me.')
    assert memory.forget_source('f')
    assert not memory.allows('wood', default=True)
    append(memory,'g',2,'boundary','*','allow','You may ask again.')
    assert memory.allows('wood')


def test_initial_store_migrates_once_and_preserves_delivery_and_source_receipts(tmp_path):
    from hashlib import sha256
    import json
    import sqlite3
    path = tmp_path/'legacy'
    original = Event('d','user','A','2026-11-22T00:15:00+09:00','明天 13:00 提醒我借書。')
    claim = Claim('appointment','借書','借書','明天 13:00 提醒我借書','2026-11-23T13:00:00+09:00')
    old_event={'source_id':'d','role':'user','speaker':'A','recorded_at':'2026-11-21T15:15:00.000000+00:00',
               'text':original.text,'subject':'','topic':'','event_on':None}
    old_claim={'kind':'appointment','key':'借書','value':'借書','quote':claim.quote,'due_at':'2026-11-23T04:00:00.000000+00:00'}
    packet=json.dumps([old_event,[old_claim]],ensure_ascii=False,sort_keys=True,separators=(',',':')).encode()
    sql=sqlite3.connect(path)
    sql.executescript("""
    CREATE TABLE dialog_metadata(name TEXT PRIMARY KEY, value TEXT NOT NULL);
    INSERT INTO dialog_metadata VALUES('version','1'),('identity','seed-database-id');
    CREATE TABLE dialog_event(seq INTEGER PRIMARY KEY,scope TEXT,source_id TEXT,role TEXT,speaker TEXT,
       recorded_at TEXT,text TEXT,event_on TEXT,subject TEXT,topic TEXT,signature TEXT,UNIQUE(scope,source_id));
    CREATE TABLE dialog_claim(event_seq INTEGER REFERENCES dialog_event(seq) ON DELETE CASCADE,
       kind TEXT,key TEXT,value TEXT,quote TEXT,due_at TEXT,consumed_at TEXT,PRIMARY KEY(event_seq,kind,key));
    """)
    sql.execute('INSERT INTO dialog_event VALUES(?,?,?,?,?,?,?,?,?,?,?)',
                (1,'p','d','user','A',old_event['recorded_at'],original.text,None,'','',sha256(packet).hexdigest()))
    sql.execute('INSERT INTO dialog_claim VALUES(?,?,?,?,?,?,?)',
                (1,claim.kind,claim.key,claim.value,claim.quote,old_claim['due_at'],None))
    sql.commit()
    sql.close()
    path.chmod(0o600)
    m=DialogMemory(path,'p')
    try:
        assert m.storage_identity=='seed-database-id'
        assert m.events()[0].reported_on is None
        assert m.due('2026-11-23T04:30:00Z')[0]['deliver_at']==old_claim['due_at']
        assert not m.write(original,[claim])
        assert m.events()[0].reported_on=='2026-11-22'
        assert m.consume('d','借書','2026-11-23T05:00:00Z')
    finally:
        m.close()


def test_existing_private_db_must_not_be_world_readable_or_a_symlink(tmp_path):
    path = tmp_path/'db'
    memory = DialogMemory(path,'private')
    memory.close()
    path.chmod(0o644)
    with pytest.raises(ValueError, match='private regular'):
        DialogMemory(path,'private')
    path.chmod(0o600)
    link=tmp_path/'another-file'
    link.symlink_to(path)
    with pytest.raises(OSError):
        DialogMemory(link,'private')


def test_native_current_applies_legacy_untyped_denial_to_its_time_and_speaker(memory):
    from packages.plugins.memory.src.sennmem.dialog_encoding import encode_turn

    def write(id_, body, at, speaker="caller"):
        event, claims = encode_turn(source_id=id_, role="user", speaker=speaker, text=body,
                                    recorded_at=f"2027-01-{at:02}T11:30:00+09:00")
        return memory.write(event, claims)

    assert write("old", "I like chamber music.", 10)
    assert write("other", "I don't like chamber music.", 11, "different speaker")
    assert memory.current("preference", "interest:chamber music")["source_id"] == "old"
    # The second sentence was encoded by the prior writer, the first was only an event.
    assert write("withdraw", "I don't like chamber music. I no longer like folk music.", 12)
    assert memory.current("preference", "interest:chamber music", "2027-01-11T23:59:59+09:00")["source_id"] == "old"
    assert memory.current("preference", "interest:chamber music") is None
    assert not memory.current_claims("preference")
    assert not write("withdraw", "I don't like chamber music. I no longer like folk music.", 12)
    assert write("new", "I like chamber music.", 13)
    assert memory.current("preference", "interest:chamber music")["source_id"] == "new"
