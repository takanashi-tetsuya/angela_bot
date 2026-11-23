import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

sdk = pytest.importorskip("qqbot_agent_sdk.api_client")

from services.core.adapters.qq import QQAdapter, QQApiClient
from services.core.chatbot.sensitive_topic_filter import SENSITIVE_TOPIC_REPLY


@pytest.mark.parametrize("scope,path", [
    ("c2c", "/v2/users/room/messages"),
    ("group", "/v2/groups/room/messages"),
    ("guild", "/channels/room/messages"),
])
@pytest.mark.parametrize("reply", [SENSITIVE_TOPIC_REPLY, "草莓牛奶很好喝。"])
def test_qq_wire_replies_without_quoting_incoming_text(monkeypatch, scope, path, reply):
    monkeypatch.setattr(sdk, "API_BASE", "https://qq-test.invalid")
    monkeypatch.setattr(sdk.QQApiClient, "next_msg_seq", staticmethod(lambda: 570))
    monkeypatch.setenv("QQ_MESSAGE_LIMIT", "4000")
    api = QQApiClient(app_id="test-app", client_secret="test-secret")
    monkeypatch.setattr(api, "ensure_token", AsyncMock(return_value="test-token"))
    requests = []

    def capture(request):
        requests.append((request.method, request.url.path, json.loads(request.content)))
        return httpx.Response(200, json={"id": "test-result"})

    async def exercise():
        async with httpx.AsyncClient(transport=httpx.MockTransport(capture)) as client:
            api.setup(client)
            adapter = QQAdapter(api, SimpleNamespace(), parser=object())
            event = SimpleNamespace(chat_scope=scope, chat_id="room", message_id="inbound-id")
            await adapter._send_text(event, reply)
            await adapter.close()

    asyncio.run(exercise())
    expected = {"content": reply, "msg_id": "inbound-id"}
    if scope != "guild":
        expected.update(msg_type=0, msg_seq=570)
    assert requests == [("POST", path, expected)]
