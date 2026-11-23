"""Source-grounded model planning for the character's current turn."""
from __future__ import annotations

import asyncio
from collections.abc import Sequence
import json

from pydantic import ValidationError

from .contracts import PlannerEngine, PlannerMessage, Recall, Turn
from .plan import DesktopPlanPayload, PlanPayload, SocialPlan
from .prompt import DESKTOP_PRESENTATION, PROMPT
from .sources import SocialPacketError, build_packet


class SocialReasoner:
    """One logical model call per turn; transport is configured without retries.

    Invalid planning degrades to the existing writer, while task cancellation
    propagates. Persistent state belongs to the caller's delivery-aware store;
    this model adapter holds no mutable cross-user state.
    """

    def __init__(self, engine: PlannerEngine, *, message_factory=PlannerMessage):
        if getattr(engine, "progress_streaming", False) is not True:
            raise ValueError("social planning requires a progress-aware streaming engine")
        self.engine = engine
        self._message_factory = message_factory

    async def plan(self, *, messages: Sequence[Turn], memory: Recall, persona: str = "",
                   previous_role_state: dict | None = None, present_avatar: bool = False) -> SocialPlan:
        omitted = 0
        try:
            packet, source_map, omitted = build_packet(messages, memory, persona, previous_role_state)
            # The transport bounds first output and periods of silence. There
            # is deliberately no total deadline while new text keeps arriving.
            raw = await self.engine.generate_response(
                messages=[self._message_factory(role="user", content=json.dumps(packet, ensure_ascii=False))],
                system_prompt=(PROMPT + DESKTOP_PRESENTATION if present_avatar else PROMPT),
                task_context="social:roleplay-state",
                # Explicit None removes the transport cap instead of inheriting
                # the configured fast writer's token limit.
                request_options={"temperature": 0.2, "max_tokens": None,
                                 "response_format": {"type": "json_object"}},
            )
            current = asyncio.current_task()
            if current is not None and current.cancelling():
                raise asyncio.CancelledError
            if hasattr(raw, "finish_reason") and raw.finish_reason != "stop":
                return SocialPlan("invalid_or_unavailable", omitted_sources=omitted,
                                  failure_reason="incomplete_output")
            # Strict parse: no code-fence repair, semantic retries or silent edits.
            schema = DesktopPlanPayload if present_avatar else PlanPayload
            payload = schema.model_validate_json(str(raw))
            if not set(payload.refs) <= source_map.keys():
                return SocialPlan("invalid_or_unavailable", omitted_sources=omitted,
                                  failure_reason="unknown_source_reference")
            if payload.relationship_update:
                current_source = f"turn:{messages[-1].message_id}"
                grounded = any(
                    s["id"] in payload.refs and source_map[s["id"]] == current_source
                    and s["role"] == "user" and s["content"].strip()
                    for s in packet["sources"]
                )
                if not grounded:
                    return SocialPlan("invalid_or_unavailable", omitted_sources=omitted,
                                      failure_reason="ungrounded_relationship_update")
            return SocialPlan("ready", payload, omitted, source_map)
        except asyncio.CancelledError:
            raise
        except SocialPacketError as exc:
            return SocialPlan("invalid_or_unavailable", omitted_sources=len(messages),
                              failure_reason=str(exc))
        except TimeoutError as exc:
            reason = getattr(exc, "kind", "timeout")
            if reason not in {"first_output_timeout", "idle_timeout"}:
                reason = "timeout"
            return SocialPlan("timeout", omitted_sources=omitted, failure_reason=reason)
        except ValidationError:
            return SocialPlan("invalid_or_unavailable", omitted_sources=omitted,
                              failure_reason="invalid_schema")
        except Exception:
            # Do not leak provider exceptions/credentials or raw private plans.
            return SocialPlan("invalid_or_unavailable", omitted_sources=omitted)
