"""Rebuild a bounded worker view from explicit task fields, never a conversation dump."""
from dataclasses import dataclass
import json

PREFERENCES = frozenset({"brief", "detailed", "changes_only", "evidence_first"})


@dataclass(frozen=True, slots=True)
class DependencyReceipt:
    step_id: str
    digest: str


@dataclass(frozen=True, slots=True)
class WorkingContext:
    task_id: str
    step_id: str
    role: str
    goal: str
    criteria: str
    tool: str
    arguments_json: str
    preferences: tuple[str, ...]
    expires_at: float
    time_budget: float
    token_budget: int
    prerequisites: tuple[DependencyReceipt, ...]

    @property
    def arguments(self) -> dict:
        return json.loads(self.arguments_json)


def build_context(task: dict, step: dict, *, preferences=()) -> WorkingContext:
    """Caller obtains task and step from the same authorized claim in the task store."""
    dependencies = set(step.get("depends_on", ()))
    receipts = []
    for predecessor in task.get("steps", ()):
        result = predecessor.get("result") or {}
        if predecessor["id"] in dependencies and result.get("verified") is True:
            receipts.append(DependencyReceipt(predecessor["id"], result["digest"]))
    return WorkingContext(
        task_id=str(task["id"]), step_id=str(step["id"]), role=step["role"], goal=step["goal"][:2000],
        criteria=step["criteria"][:512], tool=step["tool"],
        arguments_json=json.dumps(step["arguments"], ensure_ascii=False, allow_nan=False),
        preferences=tuple(p for p in preferences if p in PREFERENCES),
        expires_at=task.get("expires_at", 0), time_budget=max(0, task.get("deadline_seconds", 0) - task.get("seconds_used", 0)),
        token_budget=max(0, task.get("max_tokens", 0) - task.get("tokens_used", 0)),
        prerequisites=tuple(receipts),
    )


async def presentation_context(runtime, identity, session_id: str) -> dict:
    """Read only presentation metadata in the Core that already holds the two plugins.

    Nothing returned here is a Worker input, part of a tool request, or a task grant.
    """
    from packages.protocol.contracts.memory import MemoryRoute
    from services.core.adapters.desktop import desktop_profile
    from services.core.chatbot.persona import get_dynamic_persona_prompt, get_persona_names, use_persona

    with use_persona(desktop_profile()):
        name = get_persona_names()[0]
        persona = get_dynamic_persona_prompt()
    profile = {"name": name, "address": "", "relationship_revision": 0}
    if runtime is None or getattr(runtime, "memory", None) is None:
        return profile
    memory = await runtime.memory.recall(identity, "我的稱呼", MemoryRoute(True, False, False, "agent_presentation"),
                                         session_id=session_id, knowledge_bases=())
    address = memory.raw_result.get("current_address", {})
    if address.get("status") == "active" and isinstance(address.get("value"), str):
        profile["address"] = "".join(c for c in address["value"] if c.isprintable())[:32]
    psychology = getattr(runtime, "psychology_plugin", None)
    if psychology is not None:
        snapshot = psychology.store.read(identity, persona)
        profile["relationship_revision"] = snapshot.revision
    return profile
