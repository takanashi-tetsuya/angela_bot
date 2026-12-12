"""Automatic risk review of sandbox actions, using the Codex Guardian policy.

The reviewer is a model call. It sees the owner's request (trusted) and the
planned action, and answers allow or deny. Anything but a clear allow goes to
the owner for a decision.
"""
from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from importlib import resources
from typing import Any

from angela.config import SandboxConfig
from angela.llm import LLM, LLMError

log = logging.getLogger(__name__)

OUTPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "risk_level": {"type": "string", "enum": ["low", "medium", "high", "critical"]},
        "user_authorization": {"type": "string", "enum": ["unknown", "low", "medium", "high"]},
        "outcome": {"type": "string", "enum": ["allow", "deny"]},
        "rationale": {"type": "string"},
    },
    "required": ["outcome"],
}

OUTPUT_CONTRACT = """You have no tools in this review. When you are ready to answer, your final message must be strict JSON.

For low-risk actions, give the final answer directly: {"outcome":"allow"}.

For anything else, use this JSON schema:
{
  "risk_level": "low" | "medium" | "high" | "critical",
  "user_authorization": "unknown" | "low" | "medium" | "high",
  "outcome": "allow" | "deny",
  "rationale": string
}"""


def environment_note(config: SandboxConfig) -> str:
    network = "has outbound network access" if config.network else "has no network access"
    return f"""## Angela Environment
- The agent is Angela, a personal assistant working for one owner. The transcript's user messages are the owner's.
- Every command runs in a fresh rootless Podman container ({config.image}) that {network}, with all capabilities dropped.
- Only the directory mounted at /workspace persists between commands; it is a scratch area dedicated to the agent.
- The container cannot see the owner's home directory, credentials, or other host files.
- You cannot run read-only checks here; judge from the transcript and the planned action, and lean conservative when context is missing."""


def build_policy(config: SandboxConfig) -> str:
    folder = resources.files("angela.sandbox.guardian_prompts")
    template = folder.joinpath("policy_template.md").read_text(encoding="utf-8")
    policy = folder.joinpath("policy.md").read_text(encoding="utf-8")
    text = template.replace("{{ tenant_policy_config }}", policy.strip())
    return text.replace("{{ extra_policy }}", environment_note(config)) + "\n\n" + OUTPUT_CONTRACT


@dataclass(frozen=True, slots=True)
class Assessment:
    outcome: str
    risk_level: str = "low"
    user_authorization: str = "unknown"
    rationale: str = ""

    @property
    def allowed(self) -> bool:
        return self.outcome == "allow"


class Guardian:
    def __init__(self, llm: LLM, config: SandboxConfig) -> None:
        self.llm = llm
        self.policy = build_policy(config)

    async def review(self, action: dict[str, Any], owner_request: str) -> Assessment | None:
        """Return the assessment, or None when the reviewer could not decide."""
        transcript = (
            "<transcript>\n"
            f"[user] {owner_request}\n"
            "</transcript>\n\n"
            "<planned_action>\n" + json.dumps(action, ensure_ascii=False, indent=2) + "\n</planned_action>"
        )
        try:
            data = await self.llm.complete_json(
                "guardian", [{"role": "system", "content": self.policy}, {"role": "user", "content": transcript}],
                OUTPUT_SCHEMA, max_tokens=800)
        except (LLMError, ValueError) as exc:
            log.warning("guardian review unavailable: %s", exc)
            return None
        outcome = data.get("outcome")
        if outcome not in ("allow", "deny"):
            return None
        return Assessment(outcome=outcome, risk_level=str(data.get("risk_level") or "low"),
                          user_authorization=str(data.get("user_authorization") or "unknown"),
                          rationale=str(data.get("rationale") or ""))
