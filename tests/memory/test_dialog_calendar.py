"""Calendar scopes through the real optional dialog backend with a local store."""
from uuid import uuid4

import pytest

from packages.plugins.memory.dialog_backend import DialogBackend
from packages.protocol.contracts.identity import PlatformIdentity

pytestmark = [pytest.mark.anyio, pytest.mark.usefixtures("dialog_test_encoder")]


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
async def backend(tmp_path):
    result=DialogBackend(tmp_path)
    await result.initialize()
    result.recorded_at=lambda:'2028-03-05T09:00:00+09:00'
    try:
        yield result
    finally:
        await result.close()


WHO=PlatformIdentity('matrix','first-person')


async def add(backend, at, body, session='room'):
    await backend.commit_delivered_exchange(WHO,body,'Acknowledged.',delivery_id=uuid4().hex,session_id=session,
                                            recorded_at=at)


@pytest.mark.parametrize('month',['February 2028','2028-02','last month','上個月'])
async def test_month_spoken_location_and_generic_utterance(backend,month):
    await add(backend,'2028-01-10T09:30:00+09:00','I was in Berlin.')
    await add(backend,'2028-02-29T09:30:00+09:00','I was in Tokyo.')
    await add(backend,'2028-02-29T10:30:00+09:00','My sister was in Lisbon.')
    await add(backend,'2028-03-01T09:30:00+09:00','I was in Istanbul.')
    await add(backend,'2028-02-29T17:30:00+09:00','I was in Paris.',session='different-room')
    def originals(result): return {e['original'] for e in result.raw_result['events']}
    place=await backend.recall(WHO,f'Where was I in {month}?',session_id='room')
    assert originals(place)=={'I was in Tokyo.'}
    assert place.raw_result['events'][0]['calendar_evidence']=={'cue':'report_window'}
    speech=await backend.recall(WHO,f'What did I say in {month}?',session_id='room')
    assert originals(speech)=={'I was in Tokyo.','My sister was in Lisbon.'}
    assert speech.raw_result['calendar_window']['end']=='2028-02-29'
    denied=await backend.recall(PlatformIdentity('matrix','different'),f'Where was I in {month}?',session_id='room')
    assert not denied.context


async def test_strict_event_cue_cannot_migrate_to_different_clause(backend):
    await add(backend,'2028-03-01T09:00:00+09:00','Yesterday I repaired the telescope. Today I painted a gate.')
    await add(backend,'2028-02-27T12:00:00+09:00','On January 5, 2028 I repaired the telescope mount.')
    await add(backend,'2028-02-28T12:00:00+09:00','I plan to repair a telescope.')
    hit=await backend.recall(WHO,'What telescope did I repair in February 2028?',session_id='room')
    assert len(hit.raw_result['events'])==1
    assert hit.raw_result['events'][0]['original']=='Yesterday I repaired the telescope. Today I painted a gate.'
    assert hit.raw_result['events'][0]['calendar_evidence']=={'cue':'event_date','span':'Yesterday I repaired the telescope.'}
    unrelated=await backend.recall(WHO,'Which gate did I paint in February 2028?',session_id='room')
    assert not unrelated.raw_result['events']


async def test_state_uses_local_month_end_and_never_today_for_ambiguous_month(backend):
    await add(backend,'2028-02-29T14:59:59+00:00','請叫我青鳥。')
    await add(backend,'2028-02-29T15:00:00+00:00','請改叫我冬青。')
    snapshot=await backend.recall(WHO,'截至 2028 年 2 月，我的稱呼是什麼？',session_id='room')
    assert snapshot.raw_result['history_as_of']=='2028-02-29T23:59:59.999999+09:00'
    assert '青鳥' in snapshot.context and '冬青' not in snapshot.context
    multi=await backend.recall(WHO,'截至 2028年2月或2028年3月，我的稱呼是什麼？',session_id='room')
    assert not multi.context
    current=await backend.recall(WHO,'我的稱呼是什麼？',session_id='room')
    assert current.raw_result['current_address']['value']=='冬青'


@pytest.mark.parametrize('query', ['本月或上個月的稱呼？','What was my name before February 2028?',
                                  'What was my name in February or March 2028?'])
async def test_ambiguous_range_cannot_return_current_setting(backend,query):
    await add(backend,'2028-02-29T15:00:00+00:00','請改叫我冬青。')
    result=await backend.recall(WHO,query,session_id='room')
    assert result.context==''


@pytest.mark.parametrize('query', ['上個月29日我在哪座城市排演？', '2028-02-29 我在哪座城市排演？',
                                  '我上個月在哪裡？', '我在 2028 年 2 月說了什麼？'])
async def test_chinese_query_with_calendar_month_and_month_day(backend,query):
    await add(backend,'2028-02-29T13:30:00+09:00','今天我在札幌排演。')
    await add(backend,'2028-03-01T13:30:00+09:00','今天我在神戶排演。')
    result=await backend.recall(WHO,query,session_id='room')
    assert [r['original'] for r in result.raw_result['events']]==['今天我在札幌排演。']


async def test_question_about_what_was_said_in_month_does_not_import_older_state(backend):
    await add(backend,'2028-01-15T11:00:00+09:00','Please call me Winter.')
    await add(backend,'2028-01-18T11:00:00+09:00','I like porcelain.')
    await add(backend,'2028-02-09T11:00:00+09:00','My hobbies include playing the oboe.')
    result=await backend.recall(WHO,'What did I say in February 2028 about my hobbies?',session_id='room')
    assert 'playing the oboe' in result.context
    assert not result.raw_result['claims'] and 'Winter' not in result.context and 'porcelain' not in result.context
