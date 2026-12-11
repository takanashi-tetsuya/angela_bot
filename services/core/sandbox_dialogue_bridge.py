"""Gateway-only bridge between ``PersonalDialogueTurn`` and ``SandboxGateway``.

Models can propose typed ``run_command`` actions, but every proposal
passes strictly through ``SandboxGateway`` (hard policy, permanent boundaries,
approval mode / Guardian review, durable SQLite task ledger, and the verified
``codex-linux-sandbox`` helper). Models never receive direct helper access or
permission-profile control, and every command output is bounded to the context
compaction token budget before re-entering the dialogue loop or working memory.
"""
from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
import math
from typing import Any
from uuid import uuid4

from packages.protocol.contracts.tool_limits import COMMAND_ARGUMENT_BYTES, COMMAND_ARGUMENT_COUNT, COMMAND_JSON_BYTES
from services.core.chatbot.context_compaction import (
    estimate_tokens,
    format_sandbox_working_memory_summary,
    sandbox_output_token_budget,
    summarize_command_output,
)
from services.core.chatbot.tool_description import ToolDefinition, ToolDescription
from services.core.personal_dialogue_turn import DEFAULT_MAX_SANDBOX_STEPS, DialogueRead, SandboxObservation
from services.tool_gateway.codex_sandbox import (
    DEFAULT_MAX_OUTPUT_BYTES, DEFAULT_TIMEOUT_SECONDS, MAX_TIMEOUT_SECONDS, SandboxPolicyError,
)
from services.tool_gateway.managed_proxy import ManagedAllowlistProxy
from services.tool_gateway.sandbox_gateway import SandboxGateway
from services.tool_gateway.task_ledger import identifier

SANDBOX_EXEC_TOOL_NAME = DialogueRead.SANDBOX_EXEC.value
_ARGV_LIMITS = (f"argv must contain 1 to {COMMAND_ARGUMENT_COUNT} non-empty strings, "
                f"each at most {COMMAND_ARGUMENT_BYTES} UTF-8 bytes without NUL.")

SANDBOX_EXEC_TOOL = ToolDefinition(
    name=SANDBOX_EXEC_TOOL_NAME,
    description=ToolDescription(
        purpose="Propose one bounded command in Angela's isolated bubblewrap/seccomp workspace sandbox via the Tool Gateway.",
        use_when="A workspace command is necessary for the authorized request.",
        observation="Receipt with status, exit code, denial reason and bounded output. Approval required means the command has not run.",
        limits=(f"{_ARGV_LIMITS} All JSON arguments combined must fit in {COMMAND_JSON_BYTES // 1024} KiB. "
                f"Up to {DEFAULT_MAX_SANDBOX_STEPS} command proposals per dialogue turn, including rejected proposals. "
                f"Process timeout defaults to {DEFAULT_TIMEOUT_SECONDS:g} seconds and is capped at {MAX_TIMEOUT_SECONDS:g} seconds. "
                f"Combined command output is capped at {DEFAULT_MAX_OUTPUT_BYTES // 1024} KiB and can be shortened further for context. "
                "The workspace is the default writable root. Additional roots require approval on first use. "
                "Network access is blocked by default. The managed proxy permits only declared public domains. "
                "Privilege elevation, system configuration and file deletion are always denied."),
    ),
    properties={
        "argv": {
            "type": "array",
            "items": {"type": "string", "minLength": 1, "maxLength": COMMAND_ARGUMENT_BYTES},
            "minItems": 1, "maxItems": COMMAND_ARGUMENT_COUNT,
            "description": (f"{_ARGV_LIMITS} Send a JSON array such as [\"ls\", \"-la\"]. "
                            "A script passed as one shell argument counts as one item."),
        },
        "cwd": {"type": "string", "minLength": 1, "maxLength": 512,
                "description": "Optional absolute directory inside a declared writable root. Defaults to the workspace."},
        "extra_writable_roots": {
            "type": "array",
            "items": {"type": "string", "minLength": 1, "maxLength": 512},
            "maxItems": 8, "description": "Requested writable roots, subject to approval.",
        },
        "allowed_domains": {
            "type": "array",
            "items": {"type": "string", "minLength": 1, "maxLength": 253},
            "maxItems": 16, "description": "Optional public hostnames for the managed proxy. Supply hostnames without schemes, ports or paths.",
        },
        "execution_id": {"type": "string", "minLength": 1, "maxLength": 128,
                         "description": "Optional identifier for retrieving an existing execution receipt."},
        "timeout_seconds": {"type": "number", "minimum": 1, "maximum": MAX_TIMEOUT_SECONDS,
                            "description": "Requested execution timeout."},
    },
    required=("argv",),
    prompt_guidance=("Keep programs and arguments in separate array elements. Use write_file for document contents if it is offered. "
                     "On approval_required or interrupted, report the status precisely and check the receipt before retrying."),
)

_ALLOWED_ARG_KEYS = frozenset(
    {
        "argv",
        "cwd",
        "extra_writable_roots",
        "allowed_domains",
        "execution_id",
        "timeout_seconds",
    }
)


@dataclass(frozen=True, slots=True)
class PendingSandboxApproval:
    """Structured preview surfaced to the outer session when Gateway pauses for human approval."""

    task_id: str
    execution_id: str
    request_id: str
    preview: dict[str, object]


def _validate_str_list(value: object, *, max_items: int, max_len: int, allow_empty: bool) -> list[str] | None:
    if not isinstance(value, list):
        return None
    if (not allow_empty and not value) or len(value) > max_items:
        return None
    cleaned: list[str] = []
    for item in value:
        if not isinstance(item, str) or not item or len(item) > max_len or "\x00" in item:
            return None
        cleaned.append(item)
    return cleaned


def _argv_error(argv: object) -> str | None:
    if not isinstance(argv, list) or not 1 <= len(argv) <= COMMAND_ARGUMENT_COUNT:
        return _ARGV_LIMITS
    for index, arg in enumerate(argv):
        if not isinstance(arg, str) or not arg or "\x00" in arg:
            return f"argv[{index}] must be a non-empty string without NUL."
        try:
            size = len(arg.encode("utf-8"))
        except UnicodeError:
            return f"argv[{index}] must be valid UTF-8."
        if size > COMMAND_ARGUMENT_BYTES:
            return f"argv[{index}] is {size} UTF-8 bytes. The limit is {COMMAND_ARGUMENT_BYTES} bytes per argument."
    return None


class GatewaySandboxBridge:
    """Enforces Gateway-only sandbox execution, receipt resolution, and context-budget truncation."""

    def __init__(
        self,
        gateway: SandboxGateway,
        *,
        task_id: str,
        max_observation_tokens: int | None = None,
        max_turn_tokens: int | None = None,
        managed_proxy_factory: Callable[[tuple[str, ...]], ManagedAllowlistProxy | None] | None = None,
    ) -> None:
        if not isinstance(gateway, SandboxGateway):
            raise TypeError("GatewaySandboxBridge requires a SandboxGateway instance")
        self.gateway = gateway
        self.task_id = identifier(task_id)
        default_obs_budget, default_turn_budget = sandbox_output_token_budget()
        self.max_observation_tokens = (
            default_obs_budget if max_observation_tokens is None else max(32, int(max_observation_tokens))
        )
        self.max_turn_tokens = (
            default_turn_budget if max_turn_tokens is None else max(64, int(max_turn_tokens))
        )
        self._managed_proxy_factory = managed_proxy_factory
        self._tokens_used = 0
        self._step_counter = 0
        self.observations: list[SandboxObservation] = []
        self.pending_approvals: list[PendingSandboxApproval] = []

    def _bound_output(self, raw_output: str) -> tuple[str, bool, int]:
        raw = str(raw_output or "")
        original_bytes = len(raw.encode("utf-8"))
        remaining = max(32, self.max_turn_tokens - self._tokens_used)
        budget = min(self.max_observation_tokens, remaining)
        bounded, truncated = summarize_command_output(raw, max_tokens=budget)
        self._tokens_used += estimate_tokens(bounded)
        return bounded, truncated, original_bytes

    def _event_to_observation(
        self,
        event: dict[str, Any],
        *,
        execution_id: str,
        receipt_resolved: bool,
    ) -> SandboxObservation:
        event_type = event.get("type")
        payload = event.get("payload") if isinstance(event.get("payload"), dict) else {}

        if event_type == "tool.approval_requested":
            request_id = str(payload.get("request_id", ""))
            reason = str(payload.get("reason", "human_approval_required"))
            self.pending_approvals.append(
                PendingSandboxApproval(
                    task_id=self.task_id,
                    execution_id=execution_id,
                    request_id=request_id,
                    preview=dict(payload),
                )
            )
            return SandboxObservation(
                status="approval_required",
                execution_id=execution_id,
                request_id=request_id,
                exit_code=None,
                output=f"Human approval required ({reason}) before execution.",
                writable_roots=tuple(str(x) for x in payload.get("writable_roots", ())),
                new_writable_roots=tuple(str(x) for x in payload.get("new_writable_roots", ())),
                allowed_domains=tuple(str(x) for x in payload.get("allowed_domains", ())),
                network_mode=str(payload.get("network_mode", "restricted")),
                denial_reason=reason,
                retryable=False,
                receipt_resolved=receipt_resolved,
            )

        if event_type != "tool.result":
            return SandboxObservation(
                status="unavailable",
                execution_id=execution_id,
                output="Unexpected Gateway response",
                denial_reason="malformed_gateway_event",
                retryable=False,
                receipt_resolved=receipt_resolved,
            )

        raw_status = str(payload.get("status", "error"))
        sandbox_meta = payload.get("sandbox") if isinstance(payload.get("sandbox"), dict) else {}
        review_outcome = str(sandbox_meta.get("review_outcome", ""))
        timed_out = bool(sandbox_meta.get("timed_out", False))
        truncated_by_sandbox = bool(sandbox_meta.get("output_truncated", False))
        denial_reason = str(payload.get("denial_reason", ""))
        exit_code = payload.get("exit_code")
        request_id = str(payload.get("request_id", ""))
        writable_roots = tuple(str(x) for x in sandbox_meta.get("writable_roots", ()))
        allowed_domains = tuple(str(x) for x in sandbox_meta.get("allowed_domains", ()))
        network_mode = str(sandbox_meta.get("network_mode", "restricted"))

        bounded_output, truncated_for_context, original_bytes = self._bound_output(
            str(payload.get("output", ""))
        )

        if raw_status == "ok":
            obs_status = "ok"
            retryable = True
        elif raw_status == "denied":
            obs_status = "denied"
            retryable = False
        elif review_outcome == "interrupted":
            obs_status = "interrupted"
            retryable = False
        elif timed_out:
            obs_status = "timed_out"
            retryable = True
        else:
            obs_status = "failed"
            retryable = True

        return SandboxObservation(
            status=obs_status,
            execution_id=execution_id,
            request_id=request_id,
            exit_code=exit_code if isinstance(exit_code, int) else None,
            output=bounded_output,
            output_truncated_for_context=truncated_for_context,
            original_output_bytes=original_bytes,
            timed_out=timed_out,
            output_truncated_by_sandbox=truncated_by_sandbox,
            writable_roots=writable_roots,
            allowed_domains=allowed_domains,
            network_mode=network_mode,
            denial_reason=denial_reason,
            retryable=retryable,
            receipt_resolved=receipt_resolved,
        )

    def resolve_receipt(self, execution_id: str) -> SandboxObservation | None:
        """Resolve an existing or interrupted execution directly from the durable task ledger."""
        clean_id = identifier(execution_id)
        event = self.gateway.receipt(self.task_id, clean_id)
        if event is None:
            return None
        return self._event_to_observation(event, execution_id=clean_id, receipt_resolved=True)

    def working_memory_summary(self, *, max_tokens: int | None = None) -> str:
        """Format a compact, context-budgeted digest of this turn's sandbox observations."""
        return format_sandbox_working_memory_summary(
            [obs.to_dict() for obs in self.observations],
            max_tokens=max_tokens,
        )

    async def execute_intent(self, args: dict[str, Any] | None) -> dict[str, object]:
        """Validate model tool arguments, route strictly through ``SandboxGateway``, and return a typed observation dict."""
        self._step_counter += 1
        fallback_exec_id = f"{self.task_id}-invalid-{self._step_counter}"

        if not isinstance(args, dict) or not set(args).issubset(_ALLOWED_ARG_KEYS):
            obs = SandboxObservation(
                status="denied",
                execution_id=fallback_exec_id,
                output=f"Expected a JSON object with the documented fields, at most {COMMAND_JSON_BYTES // 1024} KiB in total.",
                denial_reason="invalid_arguments",
                retryable=False,
            )
            self.observations.append(obs)
            return obs.to_dict()

        argv = args.get("argv")
        if error := _argv_error(argv):
            obs = SandboxObservation(
                status="denied",
                execution_id=fallback_exec_id,
                output=error,
                denial_reason="invalid_argv",
                retryable=False,
            )
            self.observations.append(obs)
            return obs.to_dict()

        cwd = args.get("cwd")
        if cwd is not None and (not isinstance(cwd, str) or not cwd or len(cwd) > 512 or "\x00" in cwd):
            obs = SandboxObservation(
                status="denied",
                execution_id=fallback_exec_id,
                output="Invalid working directory argument.",
                denial_reason="invalid_cwd",
                retryable=False,
            )
            self.observations.append(obs)
            return obs.to_dict()

        extra_roots: list[str] = []
        if "extra_writable_roots" in args:
            parsed_roots = _validate_str_list(
                args["extra_writable_roots"], max_items=8, max_len=512, allow_empty=True
            )
            if parsed_roots is None:
                obs = SandboxObservation(
                    status="denied",
                    execution_id=fallback_exec_id,
                    output="Invalid extra_writable_roots argument.",
                    denial_reason="invalid_writable_roots",
                    retryable=False,
                )
                self.observations.append(obs)
                return obs.to_dict()
            extra_roots = parsed_roots

        allowed_domains: list[str] = []
        if "allowed_domains" in args:
            parsed_domains = _validate_str_list(
                args["allowed_domains"], max_items=16, max_len=253, allow_empty=True
            )
            if parsed_domains is None:
                obs = SandboxObservation(
                    status="denied",
                    execution_id=fallback_exec_id,
                    output="Invalid allowed_domains argument.",
                    denial_reason="invalid_allowed_domains",
                    retryable=False,
                )
                self.observations.append(obs)
                return obs.to_dict()
            allowed_domains = parsed_domains

        timeout_seconds = DEFAULT_TIMEOUT_SECONDS
        if "timeout_seconds" in args:
            raw_timeout = args["timeout_seconds"]
            if (
                type(raw_timeout) not in (int, float)
                or not math.isfinite(raw_timeout)
                or not (1 <= float(raw_timeout) <= MAX_TIMEOUT_SECONDS)
            ):
                obs = SandboxObservation(
                    status="denied",
                    execution_id=fallback_exec_id,
                    output=f"timeout_seconds must be between 1 and {int(MAX_TIMEOUT_SECONDS)}.",
                    denial_reason="invalid_timeout",
                    retryable=False,
                )
                self.observations.append(obs)
                return obs.to_dict()
            timeout_seconds = float(raw_timeout)

        explicit_exec_id = args.get("execution_id")
        if explicit_exec_id is not None:
            try:
                execution_id = identifier(explicit_exec_id)
            except ValueError:
                obs = SandboxObservation(
                    status="denied",
                    execution_id=fallback_exec_id,
                    output="Invalid execution_id format.",
                    denial_reason="invalid_execution_id",
                    retryable=False,
                )
                self.observations.append(obs)
                return obs.to_dict()

            # Check the durable task ledger first so retries and interrupted runs resolve safely.
            existing = await asyncio.to_thread(self.gateway.receipt, self.task_id, execution_id)
            if existing is not None:
                obs = self._event_to_observation(existing, execution_id=execution_id, receipt_resolved=True)
                self.observations.append(obs)
                return obs.to_dict()
        else:
            execution_id = f"{self.task_id}-s{self._step_counter}-{uuid4().hex[:8]}"

        managed_proxy = None
        if allowed_domains and self._managed_proxy_factory is not None:
            managed_proxy = self._managed_proxy_factory(tuple(allowed_domains))

        try:
            event = await asyncio.to_thread(
                self.gateway.propose,
                self.task_id,
                execution_id,
                argv,
                extra_writable_roots=extra_roots,
                cwd=cwd,
                allowed_domains=allowed_domains,
                timeout_seconds=timeout_seconds,
                managed_proxy=managed_proxy,
            )
        except (SandboxPolicyError, ValueError) as exc:
            obs = SandboxObservation(
                status="denied",
                execution_id=execution_id,
                output=str(exc),
                denial_reason="policy_rejected",
                retryable=False,
            )
            self.observations.append(obs)
            return obs.to_dict()
        except Exception:
            obs = SandboxObservation(
                status="unavailable",
                execution_id=execution_id,
                output="Sandbox gateway unavailable.",
                denial_reason="gateway_error",
                retryable=False,
            )
            self.observations.append(obs)
            return obs.to_dict()

        obs = self._event_to_observation(event, execution_id=execution_id, receipt_resolved=False)
        self.observations.append(obs)
        return obs.to_dict()
