"""Consent survives chat turns; an unsolicited draft cannot undo a user's instruction."""
import json
from pathlib import Path
import sqlite3
from types import SimpleNamespace
from unittest.mock import AsyncMock
import asyncio

import pytest

from services.core.chatbot.checkin_preferences import topic_preferences
from services.core.chatbot.initiative import Checkins, PrivateRoom
from services.core.adapters.telegram import draft_checkin, private_checkin_role_state
from services.core.chatbot.persona import get_dynamic_persona_prompt, load_persona
from packages.plugins.psychology import RoleStateStore
from packages.protocol.contracts.identity import PlatformIdentity
from services.core.chatbot.llm.engine import GenerationText

ROOM = PrivateRoom(7, 11, 2)
DAY = 1795219200  # 2026-11-21 09:00 Asia/Tokyo


@pytest.fixture
def agenda(tmp_path):
    clock = [DAY]
    store = Checkins(tmp_path / 'agenda.sqlite', clock=lambda: clock[0])
    yield store, clock
    store.close()


def say(store, room, user, assistant='知道了。'):
    version = store.conversation_started(room, user)
    if version:
        store.conversation_finished(room, user, assistant, started_version=version)


async def poll(store, room, answer):
    writer = answer if callable(answer) else AsyncMock(return_value=answer)
    send = AsyncMock()
    await store.dispatch_due(room.bot_id, busy=lambda _: False, can_send=lambda _: True, draft=writer, send=send)
    return [call.args[1] for call in send.await_args_list]


@pytest.mark.parametrize('instruction,subject,allowed', [
    ('再也不要追問我的打擊樂。', '打擊樂', False),
    ('從現在起請別問我花苗的進度，等我自己開口。', '花苗', False),
    ('我不希望你再主動問關於扦插的事。', '扦插', False),
    ('關於試音，等我主動問再回覆。', '試音', False),
    ('試音的事，你以後可以主動問我了。', '試音', True),
    ('關於長笛考試，以後不要再問我了。', '長笛考試', False),
    ('please do not ask me about my flute exam anymore.', 'flute exam', False),
    ('以後可以再主動問我風箏做得怎麼樣。', '風箏', True),
])
def test_explicit_directives_preserve_subject(instruction, subject, allowed):
    assert [(r.topic,r.allowed) for r in topic_preferences(instruction)] == [(subject,allowed)]


@pytest.mark.parametrize('text', ['他說：「不要再問我的陶盆」。', '如果順利，可以主動問我陶盆的事。',
                                  '現在可以再問我了。', '不用提醒我。'])
def test_quote_condition_unspecified_permission_never_unblocks_a_topic(text):
    assert not topic_preferences(text)


def test_topic_restriction_opt_in_reopen_and_scope(tmp_path):
    async def check():
        path = tmp_path / 'checkin.sqlite'
        clock = [DAY]
        store = Checkins(path,clock=lambda:clock[0])
        say(store, ROOM, '先別主動追問陶盆的事，我會自己說。')
        store.close()
        store = Checkins(path,clock=lambda:clock[0])
        try:
            store.command(ROOM,['on'],event='on')
            say(store,ROOM,'陶盆還沒上釉。')
            blank = AsyncMock(return_value='陶盆進展如何？')
            clock[0]+=14400
            assert await poll(store,ROOM,blank)==[]
            blank.assert_not_called()
            for other in (PrivateRoom(7,12,2),PrivateRoom(7,11,3)):
                store.command(other,['on'],event='on');say(store,other,'陶盆還沒上釉。')
            clock[0]+=14400
            assert await poll(store,ROOM,'陶盆進展如何？')==['陶盆進展如何？']*2
            say(store,ROOM,'陶盆的事，以後可以再主動問我了。')
            say(store,ROOM,'陶盆還沒上釉。')
            clock[0]+=14400
            assert await poll(store,ROOM,'陶盆進展如何？')==['陶盆進展如何？']
        finally:
            store.close()
    asyncio.run(check())


def test_draft_checks_boundaries_in_both_directions_and_revocation(agenda):
    async def check():
        store,clock=agenda
        store.command(ROOM,['on'],event='on')
        say(store,ROOM,'不要再主動聯絡我。')
        say(store,ROOM,'以後可以主動問我關於便當的進度。')
        say(store,ROOM,'我打算做便當，下午開工。')
        clock[0]+=14400
        assert await poll(store,ROOM,'便當做好了嗎？')==['便當做好了嗎？']
        clock[0]+=86400; say(store,ROOM,'我打算做便當，下午開工。')
        clock[0]+=14400
        async def late(_):
            say(store,ROOM,'我改主意了，不要再問我的便當。')
            return '便當做好了嗎？'
        assert await poll(store,ROOM,late)==[]
    asyncio.run(check())


def test_draft_reads_voice_scoped_state_and_updates_address(tmp_path):
    async def check():
        role=RoleStateStore(tmp_path/'role.sqlite')
        persona=get_dynamic_persona_prompt()
        s=role.read(PlatformIdentity('telegram',str(ROOM.user_id)),persona)
        source='以後不要叫我船長，請叫我小燈。'
        role.commit(role.propose(s,hint='尊重稱呼約定。',source_refs=['turn:x'],user_text=source,reply_text='好的。'),
                    identity=PlatformIdentity('telegram',str(ROOM.user_id)),user_text=source,reply_text='好的。',delivery_id='d1')
        clock=[DAY]
        engine=SimpleNamespace(generate_response=AsyncMock(return_value=GenerationText('{"action":"ask","text":"小燈，陶盆做得如何？"}',finish_reason='stop')))
        runtime=SimpleNamespace(coordinator=SimpleNamespace(role_state_store=role,persona_prompt_factory=get_dynamic_persona_prompt,
                                                            fast_chat_engine=engine),semaphore=asyncio.Semaphore(1))
        store=Checkins(tmp_path/'agenda.sqlite',clock=lambda:clock[0],role_state_for=lambda r:private_checkin_role_state(runtime,r))
        try:
            store.command(ROOM,['on'],event='on')
            say(store,ROOM,'我打算做一個陶盆。');clock[0]+=14400
            assert await poll(store,ROOM,lambda cue:draft_checkin(runtime,cue))==['小燈，陶盆做得如何？']
            kwargs=engine.generate_response.await_args.kwargs
            assert load_persona()['persona']['voice']['日常節奏'] in kwargs['system_prompt']
            ctx=json.loads(kwargs['messages'][0].content)
            assert ctx['preferred_address']=='小燈' and ctx['private_role_state']['last_real_exchange']['user']==source
            assert private_checkin_role_state(runtime,PrivateRoom(7,12)) is None
            # Superseded name held in the new one is allowed only inside the new name.
            say(store,ROOM,'小燈還是算了，以後改叫我小燈老師。')
            say(store,ROOM,'我打算做一個陶盆。');clock[0]+=86400
            assert await poll(store,ROOM,'小燈老師，陶盆做好了嗎？')==['小燈老師，陶盆做好了嗎？']
            say(store,ROOM,'我還在做花器。');clock[0]+=86400
            assert await poll(store,ROOM,'小燈老師，老師的花器做好了嗎？')==[]
        finally:store.close();role.close()
    asyncio.run(check())


def test_legacy_appointment_subsequent_veto_and_fresh_one_off(agenda):
    async def check():
        store,clock=agenda
        store._ensure(ROOM)
        store.db.execute("UPDATE checkin SET appointment=?,topic='木工' WHERE room=?",(clock[0]+60,ROOM.key))
        store.db.execute("INSERT INTO checkin_command VALUES(?,?,?,?)",(ROOM.key,'legacy','約好了，老師！我會在 09:01 來問你一次。',clock[0]))
        store.db.commit()
        store.role_state_for=lambda _: {'last_real_exchange':{'user':'不要再追問我的木工。'},'hint':'等對方說。'}
        assert '老師' not in store.command(ROOM,['1','木工'],event='legacy')
        clock[0]+=60
        assert await poll(store,ROOM,'應該等')==[]
        store.command(ROOM,['on'],event='on')
        store.command(ROOM,['1','木工'],event='new')
        clock[0]+=60
        assert await poll(store,ROOM,'不會用到')==['之前約好聊的「木工」，現在進展怎麼樣？']
        say(store,ROOM,'木工還沒完成。');clock[0]+=14400
        assert await poll(store,ROOM,'不該追問木工')==[]
    asyncio.run(check())
