"""Live chat wiring for Codex-style sandbox execution, approvals, and mode switching.

Bridges verified private desktop/Telegram conversations to ``SandboxGateway``
and ``GatewaySandboxBridge``. Models can propose ``run_command`` only in
the verified owner's private chat when the root-installed, SHA-256-pinned
``codex-linux-sandbox`` helper is available.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, replace
from hashlib import sha256
import logging
import os
from pathlib import Path
import re
import shlex
from threading import Lock
from typing import Sequence

from packages.protocol.contracts.paths import application_home
from packages.protocol.contracts.tool_limits import WORKSPACE_FILE_BYTES
from services.core.chatbot.owner_access import ToolReply, authorized_private_owner
from services.core.chatbot.public_search_agent import native_supported
from services.core.chatbot.utils.logger import setup_logger
from services.core.sandbox_dialogue_bridge import GatewaySandboxBridge, PendingSandboxApproval
from services.tool_gateway.approval_policy import ApprovalMode, parse_approval_mode
from services.tool_gateway.codex_sandbox import CodexSandboxConfig, CodexSandboxRunner
from services.tool_gateway.sandbox_gateway import SandboxGateway
from services.tool_gateway.server import GatewaySession

LOG = setup_logger(__name__)
ENV_SANDBOX_SHELL = "ANGELA_SANDBOX_SHELL"
_REQ_ID_RE = re.compile(r"^[0-9a-f]{32}\Z")


@dataclass(frozen=True, slots=True)
class _StoredPending:
    owner_key: tuple[str, str]
    item: PendingSandboxApproval


def sandbox_shell_enabled() -> bool:
    return os.getenv(ENV_SANDBOX_SHELL, "1").strip().casefold() not in {"0", "off", "false", "no"}


def format_approval_preview_block(pending_items: Sequence[PendingSandboxApproval]) -> str:
    """Render deterministic approval instructions so request IDs are never corrupted by LLM text."""
    blocks: list[str] = []
    for entry in pending_items:
        p = entry.preview
        argv = p.get("argv") or []
        if p.get("name") == "write_file":
            _, path, content, revision = argv
            blocks.append("\n".join((
                "【サンドボックス実行の承認待ち】",
                f"ファイル書き込み: {path} ({revision}, {len(content.encode('utf-8'))} UTF-8 bytes)",
                "ファイルの内容:", content,
                f"承認: /sandbox_approve {entry.request_id}",
                f"拒否: /sandbox_deny {entry.request_id}",
            )))
            continue
        cmd_preview = " ".join(shlex.quote(str(a)) for a in argv) if isinstance(argv, list) else str(argv)
        roots = ", ".join(f"`{r}`" for r in (p.get("writable_roots") or [])) or "`none`"
        new_roots = [f"`{r}`" for r in (p.get("new_writable_roots") or [])]
        domains = ", ".join(f"`{d}`" for d in (p.get("allowed_domains") or [])) or "`none`"
        net_mode = str(p.get("network_mode", "restricted"))
        lines = [
            "【サンドボックス実行の承認待ち】",
            f"コマンド: `{cmd_preview}`",
            f"作業ディレクトリ: `{p.get('cwd', '')}`",
            f"書き込み許可: {roots}",
        ]
        if new_roots:
            lines.append(f"初回確認ディレクトリ: {', '.join(new_roots)}")
        lines.extend(
            [
                f"ネットワーク: `{net_mode}`（許可ドメイン: {domains}）",
                f"承認: /sandbox_approve {entry.request_id}",
                f"拒否: /sandbox_deny {entry.request_id}",
            ]
        )
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks)


def _format_execution_receipt(event: dict[str, object]) -> str:
    payload = event.get("payload") if isinstance(event.get("payload"), dict) else {}
    status = str(payload.get("status", "error"))
    sandbox = payload.get("sandbox") if isinstance(payload.get("sandbox"), dict) else {}
    argv = sandbox.get("argv")
    cmd_line = ""
    if isinstance(argv, list) and argv:
        cmd_preview = " ".join(shlex.quote(str(a)) for a in argv)
        cmd_line = f"\nCommand: `{cmd_preview}`"
    if status == "denied":
        reason = str(payload.get("output", "Declined"))
        return f"Sandbox command denied: {reason}{cmd_line}"
    exit_code = payload.get("exit_code")
    output = str(payload.get("output", "")).strip()
    if len(output) > 3000:
        output = output[:2980] + "\n...[truncated]"
    header = (
        f"Sandbox status: {status} (exit_code={exit_code}, network={sandbox.get('network_mode', 'restricted')})"
        f"{cmd_line}"
    )
    if not output:
        return header + "\n(no output)"
    return header + "\n\n" + output


class SandboxChatFlow:
    """Owns the shared ``SandboxGateway``, pending human approvals, and chat control commands."""

    def __init__(self, *, home: Path | None = None, gateway: SandboxGateway | None = None,
                 workspace_gateway: GatewaySession | None = None) -> None:
        self._home = Path(home).resolve() if home is not None else None
        self._gateway = gateway
        self._workspace_gateway = workspace_gateway
        self._lock = Lock()
        self._pending: dict[str, _StoredPending] = {}
        self._character_life = None

    @property
    def gateway(self) -> SandboxGateway:
        if self._gateway is None:
            resolved_home = self._home if self._home is not None else application_home()
            self._gateway = SandboxGateway(resolved_home)
        return self._gateway

    def helper_ready(self) -> bool:
        try:
            self.gateway.runner.verify()
            return True
        except Exception:
            return False

    @staticmethod
    def task_id_for(identity, conversation_key: str | None) -> str:
        raw = f"{getattr(identity, 'key', 'owner')}:{conversation_key or 'default'}"
        return "chat-" + sha256(raw.encode("utf-8")).hexdigest()[:24]

    def eligible(self, host, turn, writer) -> bool:
        return bool(sandbox_shell_enabled() and self.workspace_write_eligible(turn, writer) and self.helper_ready())

    def workspace_write_eligible(self, turn, writer) -> bool:
        r = turn.request
        if (
            r.public_group_context
            or r.voice_turn
            or r.web is not None
            or writer.mentioned is not None
            or r.source_text != r.text
            or r.allowed_scopes is not None
        ):
            return False
        return bool(authorized_private_owner(r.identity, r.session_key) and native_supported(writer.engine))

    async def propose_workspace_write(self, identity, session_key: str, args: dict | None,
                                      pending: list[PendingSandboxApproval]) -> dict:
        if not authorized_private_owner(identity, session_key):
            return {"status": "denied", "reason": "Workspace writes require the verified owner's private chat."}
        with self._lock:
            if self._workspace_gateway is None:
                home = self._home if self._home is not None else application_home()
                self._workspace_gateway = GatewaySession(workspace=home / "tool_workspace",
                                                         audit_path=home / "logs/tool_gateway.jsonl")
            gateway = self._workspace_gateway
        try:
            event = await asyncio.to_thread(gateway.request, "write_file", args)
        except ValueError:
            return {"status": "denied", "reason": ("Provide a permitted relative workspace path and UTF-8 content "
                                                   f"up to {WORKSPACE_FILE_BYTES // 1024} KiB. It must pass Gateway policy.")}
        except (OSError, RuntimeError):
            return {"status": "unavailable", "reason": "Workspace Gateway unavailable."}
        preview = event["payload"]
        if event["type"] != "tool.approval_requested":
            return {"status": "denied", "reason": preview.get("output", "Workspace write declined.")}
        request_id = preview["request_id"]
        pending.append(PendingSandboxApproval(self.task_id_for(identity, session_key), f"write-{request_id}", request_id, preview))
        return {"status": "approval_required", "reason": "The owner must approve the exact file preview. The file has not been written.",
                "path": preview["argv"][1]}

    def close(self) -> None:
        with self._lock:
            self._pending.clear()
            if self._workspace_gateway is not None:
                self._workspace_gateway.close()

    def make_bridge(self, identity, session_key: str) -> GatewaySandboxBridge:
        return GatewaySandboxBridge(
            self.gateway,
            task_id=self.task_id_for(identity, session_key),
        )

    def register_pending(
        self,
        identity,
        conversation_key: str,
        items: Sequence[PendingSandboxApproval],
    ) -> None:
        owner_key = (identity.key, conversation_key)
        with self._lock:
            for item in items:
                if item.request_id:
                    if item.preview.get("name") == "write_file":
                        item = replace(item, preview={"name": "write_file"})
                    self._pending[item.request_id] = _StoredPending(owner_key=owner_key, item=item)

    def _owner_pending(self, owner_key: tuple[str, str]) -> list[_StoredPending]:
        with self._lock:
            return [entry for entry in self._pending.values() if entry.owner_key == owner_key]

    def _pop_pending(self, owner_key: tuple[str, str], request_id: str | None) -> _StoredPending | None:
        with self._lock:
            if request_id is not None:
                entry = self._pending.get(request_id)
                if entry is not None and entry.owner_key == owner_key:
                    self._pending.pop(request_id, None)
                    return entry
                return None
            matches = [e for e in self._pending.values() if e.owner_key == owner_key]
            if len(matches) == 1:
                only = matches[0]
                self._pending.pop(only.item.request_id, None)
                return only
            return None

    async def reply(self, identity, text: str, conversation_key: str | None = None) -> str | None:
        if not isinstance(text, str) or len(text) > 256 or "\n" in text or "\r" in text:
            return None
        parts = text.strip().split()
        if not parts:
            return None
        verb = parts[0].split("@", 1)[0].casefold()
        if verb not in {"/sandbox_status", "/sandbox_mode", "/sandbox_approve", "/sandbox_deny"}:
            return None

        if not authorized_private_owner(identity, conversation_key):
            return "Sandbox commands are only authorized in the verified owner's private chat."

        owner_key = (identity.key, conversation_key or identity.key)

        if verb == "/sandbox_status":
            helper_ok = self.helper_ready()
            mode = self.gateway.approval_mode.value
            task_id = self.task_id_for(identity, conversation_key)
            confirmed = self.gateway.confirmed_writable_roots(task_id)
            pending = self._owner_pending(owner_key)
            lines = [
                f"Sandbox shell: {'enabled' if sandbox_shell_enabled() else 'disabled'}",
                f"Helper verified: {'yes' if helper_ok else 'no (fail-closed)'}",
                f"Approval mode: {mode}",
                f"Default writable root: {self.gateway.default_writable_root}",
                f"Confirmed extra roots: {', '.join(confirmed) if confirmed else 'none'}",
                f"Pending approvals: {', '.join(p.item.request_id for p in pending) if pending else 'none'}",
                "Switch mode: /sandbox_mode manual | auto-review | full-access",
            ]
            return "\n".join(lines)

        if verb == "/sandbox_mode":
            if len(parts) == 1:
                return (
                    f"Current approval mode: {self.gateway.approval_mode.value}\n"
                    "Usage: /sandbox_mode manual | auto-review | full-access"
                )
            if len(parts) != 2:
                return "Usage: /sandbox_mode manual | auto-review | full-access"
            try:
                parsed: ApprovalMode = parse_approval_mode(parts[1])
                updated = self.gateway.set_approval_mode(parsed)
            except ValueError:
                return "Unknown mode. Use: manual, auto-review, or full-access."
            return f"Sandbox approval mode updated to: {updated.value}"

        # /sandbox_approve [ID] or /sandbox_deny [ID]
        approved = verb == "/sandbox_approve"
        req_id: str | None = None
        if len(parts) == 2:
            if not _REQ_ID_RE.fullmatch(parts[1]):
                return "Provide the 32-character approval ID shown in the preview."
            req_id = parts[1]
        elif len(parts) > 2:
            return f"Usage: {verb} [request_id]"

        stored = self._pop_pending(owner_key, req_id)
        if stored is None:
            mine = self._owner_pending(owner_key)
            if req_id is None and len(mine) > 1:
                ids = ", ".join(e.item.request_id for e in mine)
                return f"Multiple approvals pending; specify one ID: {ids}"
            return "No matching pending sandbox approval found."

        workspace_write = stored.item.preview.get("name") == "write_file"
        try:
            if workspace_write:
                event = await asyncio.to_thread(self._workspace_gateway.decide, stored.item.request_id, approved)
            else:
                event = await asyncio.to_thread(
                    self.gateway.decide, stored.item.task_id, stored.item.execution_id, stored.item.request_id, approved,
                )
        except Exception as exc:
            LOG.warning("Sandbox approval decision failed: %s", type(exc).__name__)
            return f"Sandbox decision failed: {exc}"

        if workspace_write:
            payload = event["payload"]
            receipt = f"Workspace write status: {payload['status']}\n{payload['output']}"
        else:
            receipt = _format_execution_receipt(event)
        life = getattr(self, "_character_life", None)
        record_sbx = getattr(life, "record_sandbox_result", None) if life is not None else None
        if callable(record_sbx):
            try:
                record_sbx(identity, conversation_key or identity.key,
                           execution_id=stored.item.execution_id, summary=receipt)
            except Exception as exc:
                LOG.debug("Could not project approved sandbox receipt to mind (%s)", type(exc).__name__)
        follow_up = None
        if approved:
            operation = "作業領域へのファイル書き込み" if workspace_write else "サンドボックスコマンド"
            follow_up = (f"ユーザーが承認した{operation}の結果が返った。"
                         "実際の状態と出力を確認して、必要なら自然な日本語で簡潔に報告して。\n\n" + receipt)
        return ToolReply(receipt, narrated=True, follow_up_prompt=follow_up)
