"""One explicitly registered test, one operator approval, one isolated receipt.

This is not a remote shell. Chat/model text cannot specify executable names,
arguments, paths or file content. The operator pins the test locally by digest.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
import os
import re
from time import monotonic
from typing import Literal

from pydantic import BaseModel, ConfigDict

from services.core.chatbot.owner_access import authorized_private_owner as _authorized
from services.core.personal_session_state import observe_generation_phase
from services.mind.local_text import LocalThoughtText
from services.tool_gateway.client import GatewayClient
from services.tool_gateway.policy_engine import load_policy

_NAME = "reviewed_run_test"
_ID = re.compile(r"[0-9a-f]{32}\Z")
_NATURAL = re.compile(r"(?:請|请)?(?:幫我|帮我)?(?:執行|执行|運行|运行)(?:已(?:登記|登记|註冊|注册|核准|審核|审核)的?)?(?:單元測試|单元测试|測試|测试)|(?:登録済み|承認済み)の(?:単体)?テストを実行して|(?:please )?run the registered (?:unit )?test", re.I)
_TEST_REFERENCE = re.compile(
    r"/test_review|(?:registered (?:unit )?test|unit test)|"
    r"(?:登記|登记|註冊|注册|核准|審核|审核)(?:過|过|的)?(?:單元測試|单元测试|測試|测试)|"
    r"單元測試|单元测试|登録済み(?:の)?(?:単体)?テスト|単体テスト", re.I,
)


def _enabled_for(identity, conversation_key) -> bool:
    try:
        return os.getenv("ANGELA_REVIEWED_TESTS") == "1" and _authorized(identity, conversation_key)
    except ValueError:
        return False


def reviewed_test_capability_context(identity, conversation_key, text: str) -> str:
    """Report configuration, without selecting or executing a test."""
    if not _TEST_REFERENCE.search(text):
        return ""
    if not _enabled_for(identity, conversation_key):
        return "The registered-test feature is not enabled for this conversation."
    return ("The registered-test feature is enabled for this private conversation. "
            "The application handles an explicit /test_review request, checks the locally registered test "
            "and digest, and requires human approval before execution.")


class TestChoice(BaseModel):
    model_config = ConfigDict(extra="forbid")
    operation: Literal["reviewed_run_test", "none"]


async def _choose(text):
    model = LocalThoughtText()
    data = await model.complete_local_text([
        {"role": "system", "content": "Classify the current explicit request. You may propose only "
         "the single operator-registered sandbox unit test, reviewed_run_test. Return none when not "
         "appropriate. Never provide commands, parameters, paths or approval decisions."},
        {"role": "user", "content": text},
    ], TestChoice, 40)
    return TestChoice.model_validate(data).operation == _NAME


@dataclass
class _Pending:
    client: GatewayClient
    owner: tuple[str, str]
    request_id: str
    argv: tuple[str, ...]
    expires: float


class ReviewedTestFlow:
    def __init__(self):
        self._lock = asyncio.Lock()
        self._pending = None
        self._expiry = None
        self._closed = False

    async def _drop(self):
        current = self._pending
        self._pending = None
        expiry, self._expiry = self._expiry, None
        if expiry is not None and expiry is not asyncio.current_task():
            expiry.cancel()
        if current is not None:
            await asyncio.to_thread(current.client.close)

    async def _expire(self, request_id):
        try:
            await asyncio.sleep(60)
            async with self._lock:
                if self._pending is not None and self._pending.request_id == request_id:
                    await self._drop()
        except asyncio.CancelledError:
            return

    async def close(self):
        async with self._lock:
            self._closed = True
            await self._drop()

    async def reply(self, identity, text, conversation_key):
        if not isinstance(text, str) or len(text) > 160 or "\n" in text or "\r" in text:
            return None
        clean = text.strip().rstrip("。！？!?").strip()
        parts = clean.split()
        if not parts:
            return None
        verb = parts[0].split("@", 1)[0].casefold()
        direct = verb == "/test_review"
        decision = verb in {"/test_approve", "/test_deny"}
        natural = bool(_NATURAL.fullmatch(clean))
        if not (direct or decision or natural):
            return None
        if not _enabled_for(identity, conversation_key):
            return "この会話では登録済みテストの実行が許可されていないわ。"
        owner = (identity.key, conversation_key)
        async with self._lock:
            if self._closed:
                return "テストサービスは停止しているわ。"
            if self._pending is not None and self._pending.expires <= monotonic():
                await self._drop()
            if decision:
                if len(parts) != 2 or not _ID.fullmatch(parts[1]):
                    return "承認または拒否には、確認画面に表示されたIDを指定してね。"
                pending = self._pending
                if pending is None or pending.owner != owner or pending.request_id != parts[1]:
                    return "一致する未使用の承認はないわ。"
                # Revalidate operator configuration and session authority before a decision.
                try:
                    command = load_policy().command(_NAME)
                    valid = tuple(command.audit_argv) == pending.argv
                except ValueError:
                    valid = False
                if not valid:
                    await self._drop()
                    return "登録内容が変更されたので、もう一度確認を依頼してね。"
                observe_generation_phase("registered_test_review_submitted")
                try:
                    event = await asyncio.to_thread(pending.client.decide, pending.request_id, verb == "/test_approve")
                    payload = event.get("payload", {})
                    if (event.get("type") != "tool.result" or payload.get("request_id") != pending.request_id
                            or payload.get("name") != _NAME or payload.get("level") != "L2"):
                        observe_generation_phase("registered_test_result_unconfirmed")
                        return "テストの実行結果を確認できなかったわ。"
                    status = payload.get("status")
                    if status == "denied":
                        observe_generation_phase("registered_test_denied")
                        return "承認されなかったので、テストは実行していないわ。"
                    if verb == "/test_deny":
                        # A declined proposal can never be reported as a success
                        # even if an inconsistent receipt arrives.
                        observe_generation_phase("registered_test_result_unconfirmed")
                        return "拒否後の結果を確認できなかったわ。再実行はしないよ。"
                    result = str(payload.get("output", ""))[:3000]
                    if status == "ok" and payload.get("exit_code") == 0:
                        observe_generation_phase("registered_test_completed")
                        return "登録済みテストがサンドボックスで完了したわ。\n\n【実行結果】\n" + result
                    observe_generation_phase("registered_test_failed")
                    return "テストに失敗したか実行できなかったわ。\n\n【実行結果】\n" + result
                except (OSError, ValueError, RuntimeError, TypeError):
                    observe_generation_phase("registered_test_result_unconfirmed")
                    return "承認または結果の確認に失敗したわ。勝手に再実行はしないよ。"
                finally:
                    await self._drop()
            if direct and len(parts) != 1:
                return "登録済みテストは引数なしの /test_review で選択してね。"
            if self._pending is not None:
                return "未決の承認があるわ。先に承認または拒否してね。"
            if natural:
                try:
                    if not await asyncio.wait_for(_choose(clean), timeout=35):
                        return "登録済みテストを実行する依頼か確認できなかったわ。"
                except Exception:
                    return "ローカルモデルで依頼を確認できなかったわ。テストは実行していないよ。"
            try:
                command = load_policy().command(_NAME)
            except ValueError:
                return "テストファイルがローカルで登録されていないわ。"
            client = GatewayClient()
            try:
                event = await asyncio.to_thread(client.request, _NAME, {})
                payload = event.get("payload", {})
                request_id = payload.get("request_id", "")
                argv = tuple(payload.get("argv", ()))
                if (event.get("type") != "tool.approval_requested" or payload.get("name") != _NAME
                        or payload.get("level") != "L2" or not isinstance(request_id, str)
                        or not _ID.fullmatch(request_id) or argv != tuple(command.audit_argv)):
                    return "審査で承認提案を作成できなかったわ。テストは実行していないよ。"
                self._pending = _Pending(client, owner, request_id, argv, monotonic() + 60)
                self._expiry = asyncio.create_task(self._expire(request_id))
                observe_generation_phase("registered_test_approval_requested")
                return ("登録済みテストを提案するわ。まだ実行していないよ。\n"
                        f"対象: {argv[3]}\n操作: Python unittest（Rootless Podman 内、ネットワークなし）\n"
                        f"内容: {argv[4]}\n承認期限: 最大60秒、今回限り。\n"
                        f"承認: /test_approve {request_id}\n拒否: /test_deny {request_id}")
            except (OSError, ValueError, RuntimeError, TypeError):
                return "テストの審査提案を作成できなかったわ。実行していないよ。"
            finally:
                if self._pending is None or self._pending.client is not client:
                    await asyncio.to_thread(client.close)
