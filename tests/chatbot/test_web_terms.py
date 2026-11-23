import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from services.core.chatbot.web_terms import detect_public_terms
from services.core.chatbot.llm.engine import GenerationText


def classify(text, names=(), *, persona_names=()):
    engine = SimpleNamespace(generate_response=AsyncMock(return_value=json.dumps({"terms": names})))
    return asyncio.run(detect_public_terms(text, engine, persona_names=persona_names)), engine


@pytest.mark.parametrize("text,expected", [
    ("我最近在玩原神。", ("原神",)),
    ("我最近重看葬送的芙莉蓮。", ("葬送的芙莉蓮",)),
    ("I use PostgreSQL and Docker.", ("PostgreSQL", "Docker")),
    ("阿洛娜，最近去了清水寺。", ("清水寺",)),
    ("我喜歡原神和原神。", ("原神",)),
    ("葬送のフリーレンを見た。", ("葬送のフリーレン",)),
])
def test_unambiguous_public_mentions_without_model(text, expected):
    result, engine = classify(text)
    assert result == expected
    engine.generate_response.assert_not_awaited()


@pytest.mark.parametrize("text", [
    "老師，早安！", "阿洛娜，早安", "嗨，阿洛娜！", "Arona, hello!", "阿洛娜", "こんにちは", "🙂", "/clear",
    "不要幫我上網查原神，我只是想聊。", "Docker 別查", "先不用查，蟲師超好看",
    "Don't look it up, I like Docker!", "No web search please, PostgreSQL.", "蟲師を調べないで。",
])
def test_opt_out_and_chitchat_bypass_model(text):
    result, engine = classify(text, ["原神"])
    assert result == ()
    engine.generate_response.assert_not_awaited()


@pytest.mark.parametrize("text,names,expected", [
    ("我今天重看蟲師還是覺得配樂很好", ["蟲師"], ("蟲師",)),
    ("Isamu Noguchiの彫刻とモエレ沼公園はどうつながるの？", ["Isamu Noguchi", "モエレ沼公園"], ("Isamu Noguchi", "モエレ沼公園")),
    ("I tried kubernetes next to NixOS.", ["kubernetes", "NixOS"], ("kubernetes", "NixOS")),
    ("阿洛娜，清水寺和金閣寺你比較喜歡哪裡？", ["清水寺", "金閣寺"], ("清水寺", "金閣寺")),
    ("我的同學李明也很愛看蟲師", ["李明", "蟲師"], ("蟲師",)),
    ("Our private project Aurora is built with Kubernetes.", ["Aurora", "Kubernetes"], ("Kubernetes",)),
    ("我朋友的綽號是精靈，他重看葬送的芙莉蓮。", ["精靈", "葬送的芙莉蓮"], ("葬送的芙莉蓮",)),
    ("請以後叫我小白，這是我的電話 138-0000-0000。", ["138-0000-0000"], ()),
    ("點 https://secret.example/SecretCode ，我的 API key 是 SuperSecret。", ["SecretCode", "SuperSecret"], ()),
    ("今天小葉在嗎", ["小葉"], ()),
    ("最近蟲師很好看", ["蟲師", "蟲師"], ("蟲師",)),
    ("Pythonic 是什麼風格", ["Python"], ()),
    ("蟲師確實很好看。", ["Mushishi"], ()),
    ("明子是我朋友，會推薦蟲師。", ["明子", "蟲師"], ("蟲師",)),
    ("我以 Node.js 開發，最近在學 ASP.NET Core。", ["Node.js", "ASP.NET Core"], ("Node.js", "ASP.NET Core")),
    ("我在比較 .NET 和 Vue.js。", [".NET", "Vue.js"], (".NET", "Vue.js")),
    ("看了地。―關於地球的運動―，心情很複雜。", ["地。―關於地球的運動―"], ("地。―關於地球的運動―",)),
    ("我重看 Dr. STONE。", ["Dr. STONE"], ("Dr. STONE",)),
    ("我剛寫了一本小說叫《海邊花火》。", ["海邊花火"], ()),
    ("隱藏。公司 和 private.lab 是兩個內部網址。", ["隱藏。公司", "private.lab"], ()),
    ("That was Rina, my friend.", ["Rina"], ()),
    ("蟲師讓我想到某位朋友", ["蟲師讓我想到某位朋友"], ()),
    ("這個 repo 有個私人目錄 /me/Node.js/Code。", ["Node.js", "Code"], ()),
    ("I saw my colleague named Marion.", ["Marion"], ()),
    ("Our private project is called Skylark.", ["Skylark"], ()),
    ("I wrote a novel called Evensong.", ["Evensong"], ()),
    ("My colleague Dr. Park and I rewatched Frieren.", ["Park", "Frieren"], ("Frieren",)),
    ("遊戲中阿洛娜的配音是誰？", ["阿洛娜"], ("阿洛娜",)),
    ("遊戲中的角色阿洛娜最初為什麼出場？", ["阿洛娜"], ("阿洛娜",)),
    ("Who voices Arona?", ["Arona"], ("Arona",)),
    ("アロナの声優は誰ですか。", ["アロナ"], ("アロナ",)),
    ("阿洛娜，這個遊戲的配音如何？", ["阿洛娜"], ()),
    ("老師的遊戲角色設計好看嗎？", ["老師"], ()),
    ("遊戲中小葉的配音是誰？", ["小葉"], ()),
    ("阿洛娜，你覺得遊戲中阿洛娜的造型怎麼樣？", ["阿洛娜"], ("阿洛娜",)),
])
def test_semantic_terms_are_literal_and_exclude_private_context(text, names, expected):
    result, engine = classify(text, names, persona_names=("小葉",))
    assert result == expected
    options = engine.generate_response.await_args.kwargs
    assert options["task_context"] == "web:public-mentions"
    assert options["max_retries"] == 1
    assert options["request_options"]["response_format"]["type"] == "json_schema"
    packet = options["messages"][0].content
    assert "SuperSecret" not in packet and "138-0000-0000" not in packet


@pytest.mark.parametrize("raw", [
    'not json', '{"terms":"蟲師"}', '{"terms":["蟲師"],"query":"whole conversation"}',
    '{"terms":[1]}', '{"terms":["蟲師","蟲師","extra"]}',
    GenerationText('{"terms":["蟲師"]}', finish_reason="length"),
])
def test_detects_unavailable_or_incomplete_answers(raw):
    engine = SimpleNamespace(generate_response=AsyncMock(return_value=raw))
    assert asyncio.run(detect_public_terms("蟲師重看還是很精彩", engine)) == ()


def test_errors_degrade_and_cancellation_propagates():
    for error in [TimeoutError(), RuntimeError("private diagnostic")]:
        engine = SimpleNamespace(generate_response=AsyncMock(side_effect=error))
        assert asyncio.run(detect_public_terms("我昨天去了若草山", engine)) == ()
    engine = SimpleNamespace(generate_response=AsyncMock(side_effect=asyncio.CancelledError()))
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(detect_public_terms("我昨天去了若草山", engine))
