"""Compile an operator's goal and exact grants into a bounded, reproducible plan."""
from copy import deepcopy
import re

from services.tool_gateway.policy_engine import load_policy
from .task_spec import ROLE_TOOLS

_MONITOR = re.compile(r"追[蹤踪]|監[測控]|监[测控]|定期|watch|monitor|track|periodic|変更を追", re.I)
_CODING = re.compile(r"修改|重[構构]|代[碼码]|程式|改善|改[進进]|code|implement|refactor|review|コード", re.I)
_CRITERIA = {
    "research": "從指定來源取得有出處的證據，列出與目標相關的段落。",
    "monitoring": "取得此來源的觀測值，與上一個成功的觀測比較。",
    "coding": "檢查指定工作檔案或取得已授權寫入、測試的執行回執。",
}


def plan(goal: str, grants: list[dict]) -> list[dict]:
    """Each concrete grant produces at most one step. Evidence cannot introduce grants."""
    if not isinstance(goal, str) or not goal.strip() or len(goal) > 2000:
        raise ValueError("Provide a goal of 1–2000 characters")
    if not isinstance(grants, list) or not 1 <= len(grants) <= 32:
        raise ValueError("Provide 1–32 explicit tool grants")
    policy = load_policy()
    steps = []
    for grant in grants:
        if not isinstance(grant, dict) or not {"tool", "arguments"} <= grant.keys() or (
                grant.keys() - {"tool", "arguments", "role", "standing"}):
            raise ValueError("Expected a named tool with exact arguments")
        name, args = grant["tool"], grant["arguments"]
        if not isinstance(name, str) or not isinstance(args, dict):
            raise ValueError("Invalid grant")
        policy.command(name, args)
        role = grant.get("role")
        if role is None:
            if name in {"write_file", "run_tests"} or (name == "read_file" and _CODING.search(goal)
                                                        and not _MONITOR.search(goal)):
                role = "coding"
            elif _MONITOR.search(goal):
                role = "monitoring"
            else:
                role = "research"
        if not isinstance(role, str) or name not in ROLE_TOOLS.get(role, ()):
            raise ValueError("Tool is outside this worker's role")
        standing = grant.get("standing", False)
        if type(standing) is not bool or (standing and name not in {"fetch_url", "fetch_issue"}):
            raise ValueError("Standing authority is limited to read-only sources")
        steps.append({"id": f"step-{len(steps) + 1}", "role": role, "goal": goal.strip(),
                      "criteria": _CRITERIA[role], "tool": name, "arguments": deepcopy(args), "depends_on": []})

    # A producer may be listed after its consumer. Order by the author's data
    # dependencies, independent of input order; unrelated reads can proceed together.
    for step in steps:
        args = step["arguments"]
        if step["tool"] == "write_file":
            step["depends_on"] = [s["id"] for s in steps if s["tool"] == "read_file"
                                  and s["arguments"]["path"] == args["path"]]
        elif step["tool"] == "run_tests":
            inputs = {args["path"], *args.get("files", [])}
            step["depends_on"] = [s["id"] for s in steps if s["tool"] == "write_file"
                                  and s["arguments"]["path"] in inputs]
    return steps
