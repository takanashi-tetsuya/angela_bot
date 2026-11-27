from dataclasses import replace
from uuid import uuid4

import pytest

from packages.plugins.memory.dialog_backend import DialogBackend
from packages.plugins.memory.src.sennmem.dialog_encoding import encode_turn
from packages.protocol.contracts.identity import PlatformIdentity
from packages.protocol.contracts.memory import is_personal_viewing_recall


SOURCE = "私は今日、星降る庭という映画を観ました。"
WHO = PlatformIdentity("desktop", "local")
NOW = "2026-11-23T19:00:00+09:00"


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.mark.parametrize("query", ["你還記得我今天看了什麼電影嗎", "我今天看了甚麼電影", "我今天看了哪部電影",
                                   "我昨天看的电影叫什么", "今日私が観た映画のタイトルは何だっけ",
                                   "今日どの映画を観たか覚えてる？", "何の映画を見たんだっけ", "Which film did I see today?"])
def test_personal_viewing_query(query):
    assert is_personal_viewing_recall(query)


@pytest.mark.parametrize("query", ["今天推薦我看什麼電影？", "『我今天看了甚麼電影』要怎麼翻譯？",
                                   "我今天看了哪部電影，另外有哪些新片上映？", "友人が今日観た映画は何？"])
def test_other_queries_are_not_restricted(query):
    assert not is_personal_viewing_recall(query)


@pytest.mark.anyio
@pytest.mark.usefixtures("dialog_test_encoder")
@pytest.mark.parametrize("source", [SOURCE, "今日は『星降る庭』という映画を観たよ。"])
async def test_viewing_source_crosses_language_without_crossing_audience_or_date(tmp_path, source):
    backend = DialogBackend(tmp_path)
    await backend.initialize()
    backend.recorded_at = lambda: NOW
    async def save(text, session="private"):
        await backend.commit_delivered_exchange(WHO, text, "うん。", delivery_id=uuid4().hex,
                                                session_id=session, recorded_at=NOW)
    # Simulate a pre-upgrade turn without a native topic. No backfill may be required.
    legacy, _ = encode_turn(source_id="legacy-report", role="user", speaker="local", recorded_at=NOW, text=source)
    assert not legacy.topic
    with backend._store(WHO, "private") as journal:
        journal.write(replace(legacy, topic=""))
    new_report = "我昨天看了《夏の道》這個電影。"
    await save(new_report)
    for decoy in ["我想看星降る庭這部電影。", "我今天看了漫畫《水》。",
                  "我的朋友今天看了《海》这部电影。", "我今天沒有看電影。",
                  "私が今日見たい映画は『雲』です。", "今日私は「海という映画を観た」と言った。",
                  "我今天看了什麼電影？", "如果我今天看了《星》這部電影呢？"]:
        await save(decoy)
    await save("我今天看了《石》這部電影。", "another-session")
    await backend.close()
    reopened = DialogBackend(tmp_path)
    await reopened.initialize()
    reopened.recorded_at = lambda: NOW
    for query, expected in [("我今天看了甚麼電影？", source),
                            ("今日どの映画を観たか覚えてる？", source),
                            ("What movie did I watch yesterday?", new_report)]:
        result = await reopened.recall(WHO, query, session_id="private")
        assert [r["original"] for r in result.raw_result["events"]] == [expected]
        assert result.raw_result["graph"]["hardlinks"] and result.raw_result["graph"]["l2_episodes"] == 1
        assert expected in result.context
    assert not (await reopened.recall(PlatformIdentity("desktop","other"), "我今天看了甚麼電影？",
                                     session_id="private")).context
    assert reopened.forget_source(WHO, "private", "legacy-report")
    assert not (await reopened.recall(WHO, "我今天看了甚麼電影？", session_id="private")).context
    await reopened.close()
