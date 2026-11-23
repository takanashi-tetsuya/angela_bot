"""Validate bounded task specifications before granting a worker any authority."""
from collections.abc import Mapping
from dataclasses import dataclass
from graphlib import CycleError, TopologicalSorter
import json
import math
import re

from services.tool_gateway.policy_engine import load_policy


def encode(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":"))


def text(value, name, limit):
    if not isinstance(value, str) or not value.strip() or len(value.encode()) > limit or "\0" in value:
        raise ValueError(f"Invalid {name}")
    return value


def number(value, name, minimum, maximum, *, integer=False):
    if type(value) not in ((int,) if integer else (int, float)) or not math.isfinite(value) or not minimum <= value <= maximum:
        raise ValueError(f"Invalid {name}")
    return value


READ_TOOLS = frozenset({"system_name", "utc_time", "read_file", "fetch_url", "fetch_issue"})
ROLE_TOOLS = {"research": READ_TOOLS, "monitoring": READ_TOOLS, "coding": {"read_file", "write_file", "run_tests"}}
STEP_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}\Z")


def validate_condition(condition: dict, tool: str) -> dict:
    """Bind the operator's observable completion condition to one source."""
    if not isinstance(condition, dict) or set(condition) != {"kind", "value"}:
        raise ValueError("Expected a condition with kind and value")
    kind, value = condition["kind"], text(condition["value"], "goal condition", 512)
    if kind == "contains" and tool in READ_TOOLS:
        return {"kind": kind, "value": value}
    if kind == "issue_state" and tool == "fetch_issue" and value in {"open", "closed"}:
        return {"kind": kind, "value": value}
    raise ValueError("Condition does not apply to this read operation")


def validate_steps(steps, scope):
    if not isinstance(steps, (list, tuple)) or not 1 <= len(steps) <= 32:
        raise ValueError("A plan requires 1–32 steps")
    policy = load_policy()
    ordered = {}
    for row in steps:
        if not isinstance(row, Mapping) or set(row) - {"id", "role", "goal", "criteria", "tool", "arguments", "depends_on"}:
            raise ValueError("Unknown step fields")
        step = dict(row)
        identifier = text(step.get("id"), "step ID", 64)
        if not STEP_ID.fullmatch(identifier) or identifier in ordered:
            raise ValueError("Invalid or duplicate step ID")
        text(step.get("goal"), "step goal", 2048)
        text(step.get("criteria"), "completion criteria", 2048)
        role, tool, args = step.get("role"), step.get("tool"), step.get("arguments")
        if not isinstance(role, str) or not isinstance(tool, str) or tool not in ROLE_TOOLS.get(role, ()) or not isinstance(args, dict):
            raise ValueError("Tool exceeds the worker's role")
        policy.command(tool, args)
        deps = step.get("depends_on", [])
        if not isinstance(deps, (tuple, list)) or not all(isinstance(dep, str) for dep in deps) or len(set(deps)) != len(deps):
            raise ValueError("Invalid step dependencies")
        step["depends_on"] = list(deps)
        ordered[identifier] = step
    if any(dep not in ordered for row in ordered.values() for dep in row["depends_on"]):
        raise ValueError("Unknown step dependency")
    try:
        order = TopologicalSorter({key: row["depends_on"] for key, row in ordered.items()}).static_order()
        plan = [ordered[key] for key in order]
    except CycleError as exc:
        raise ValueError("Cyclic task plan") from exc

    original = scope if scope is not None else [
        {"role": row["role"], "tool": row["tool"], "arguments": row["arguments"], "standing": False} for row in plan
    ]
    if not isinstance(original, (tuple, list)) or len(original) > 32:
        raise ValueError("Invalid task scope")
    grants = []
    unused_steps = list(plan)
    standing_by_action = {}
    for grant in original:
        if (not isinstance(grant, dict) or grant.keys() - {"tool", "arguments", "role", "standing"}
                or type(grant.get("standing", False)) is not bool
                or (grant.get("standing") and grant.get("tool") not in {"fetch_issue", "fetch_url"})):
            raise ValueError("Invalid task grant")
        # Each operator grant funds at most one planned invocation per cycle.
        # A substituted planner cannot multiply an authorized write into several steps.
        row = next((s for s in unused_steps if s["tool"] == grant.get("tool") and s["arguments"] == grant.get("arguments")
                    and s["role"] == grant.get("role", s["role"])), None)
        if row is None:
            raise ValueError("Grant does not identify a planned operation")
        unused_steps.remove(row)
        standing = grant.get("standing", False)
        action = encode([row["tool"], row["arguments"]])
        if standing_by_action.setdefault(action, standing) != standing:
            raise ValueError("Conflicting standing grants for the same operation")
        item = {"role": row["role"], "tool": row["tool"], "arguments": row["arguments"], "standing": standing}
        if item not in grants:
            grants.append(item)
    if unused_steps:
        raise ValueError("Plan requests authority outside its grants")
    if len(encode(grants).encode()) > 128_000:
        raise ValueError("Task scope is too large")
    return plan, grants


@dataclass(frozen=True, slots=True)
class Claim:
    task_id: str
    owner: str
    step_id: str
    execution_id: str
    role: str
    tool: str
    arguments: dict
    goal: str
    criteria: str
    run: int
    expires_at: float
    deadline_at: float
    remaining_tokens: int
    lease: str
    preview: dict | None
    approved: bool | None
