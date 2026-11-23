from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, patch

from services.core.chatbot.messages import split_reply_paragraphs
from services.core.chatbot.runtime import send_final_reply


def test_reply_newlines_create_at_most_three_messages_without_dropping_text() -> None:
    assert split_reply_paragraphs("第一段\n\n第二段\r\n第三段\n第四段") == [
        "第一段", "第二段", "第三段 第四段"
    ]
    assert split_reply_paragraphs("單段") == ["單段"]
    assert split_reply_paragraphs("\n \n") == []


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
