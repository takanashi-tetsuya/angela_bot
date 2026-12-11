from __future__ import annotations

import asyncio
from hashlib import sha256
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from services.core.chatbot.final_answer_gate import FinalAnswerGate
from services.core.chatbot.llm.engine import GenerationText
from services.core.chatbot.messages import split_reply_paragraphs, strip_prompt_timestamp_prefix
from services.core.chatbot.runtime import send_final_reply


def test_reply_newlines_create_at_most_three_messages_without_dropping_text() -> None:
    assert split_reply_paragraphs("第一段\n\n第二段\r\n第三段\n第四段") == [
        "第一段", "第二段", "第三段 第四段"
    ]
    assert split_reply_paragraphs("單段") == ["單段"]
    assert split_reply_paragraphs("\n \n") == []


def test_timestamp_cleanup_only_removes_bare_leading_metadata() -> None:
    label = "[Message recorded at: 2026-12-11T01:30:16+00:00]"
    history = "[History recorded at: 2026-12-10T01:30:16Z]"
    assert strip_prompt_timestamp_prefix(label + "\r\n" + history + "\n\n  本文") == "  本文"
    assert strip_prompt_timestamp_prefix(label) == ""
    example = "```text\n" + label + "\n```"
    assert strip_prompt_timestamp_prefix(example) == example


def test_final_gate_audits_rewritten_prose_after_removing_timestamp() -> None:
    expected = "確認できたわ。"
    rewrite = GenerationText("[History recorded at: 2026-12-11T01:30:16+00:00]\n" + expected, finish_reason="stop")
    gate = FinalAnswerGate(audit_engine=None,
                          rewrite_engine=SimpleNamespace(generate_response=AsyncMock(return_value=rewrite)))
    gate._check_natural = AsyncMock(side_effect=[("rejected", [], "try again"), ("approved", [], "")])
    result = asyncio.run(gate.enforce(question="どう？", draft="最初の草稿", memory=None, route=None, task_context="test"))
    assert gate._check_natural.await_args.kwargs["draft"] == expected
    assert result.text == expected
    assert result.approved_text_sha256 == sha256(expected.encode()).hexdigest()


def test_final_reply_sends_three_parts_with_two_random_intervals() -> None:
    sent: list[str] = []

    async def send_text(text: str) -> None:
        sent.append(text)

    fake_sleep = AsyncMock()
    with patch("services.core.chatbot.outbox.random.uniform", side_effect=[0.15, 0.45]) as draw:
        with patch("services.core.chatbot.outbox.asyncio.sleep", fake_sleep):
            asyncio.run(send_final_reply("一\n二\n三\n四", send_text))

    assert sent == ["一", "二", "三 四"]
    assert draw.call_args_list == [((0.1, 0.5),), ((0.1, 0.5),)]
    assert [call.args[0] for call in fake_sleep.await_args_list] == [0.15, 0.45]
