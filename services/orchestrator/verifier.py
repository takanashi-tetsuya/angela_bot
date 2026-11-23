"""Verify the actual authorized operation and attach analysis with explicit provenance."""
from datetime import datetime, timezone
import json

from services.proactive.event_watcher import fingerprint, transition
from services.proactive.suggestion_engine import suggest
from services.tool_gateway.documentation_urls import RESOURCES
from services.workers import coding, monitoring, research
from .task_spec import validate_condition

_DEFAULT_WORKERS = {"coding": coding.analyze, "monitoring": monitoring.analyze, "research": research.analyze}


def verify_condition(condition: dict, receipt: dict) -> bool:
    """Test the original successful Gateway output, independent of the worker's summary."""
    if not isinstance(receipt, dict):
        return False
    if "type" in receipt and receipt["type"] != "tool.result":
        return False
    payload = receipt.get("payload", receipt)
    if not isinstance(payload, dict) or payload.get("status") != "ok" or type(payload.get("exit_code")) is not int:
        return False
    if payload["exit_code"] or not isinstance(payload.get("output"), str):
        return False
    try:
        checked = validate_condition(condition, payload.get("name"))
    except (TypeError, ValueError):
        return False
    if checked["kind"] == "contains":
        return checked["value"] in payload["output"]
    from services.tool_gateway.issue_urls import public_issue_path
    try:
        issue = json.loads(payload["output"])
        if not isinstance(issue, dict):
            return False
        path = public_issue_path(issue.get("html_url"))
        return (type(issue.get("number")) is int and issue["number"] == int(path.rsplit("/", 1)[1])
                and issue.get("state") == checked["value"])
    except (ValueError, RecursionError):
        return False


def _source(context) -> str:
    args = context.arguments
    if context.tool in {"fetch_url", "fetch_issue"}:
        return args.get("url") or RESOURCES[args["resource"]]
    if "path" in args:
        return "workspace:" + args["path"]
    return "gateway:" + context.tool


def verify_result(context, gateway_result: dict, *, previous_digest=None, workers=None, code_generator=None) -> dict:
    """Only the receipt and scoped inputs determine status, digest and memory eligibility."""
    if "type" in gateway_result:
        if gateway_result["type"] != "tool.result":
            raise ValueError("A final Gateway receipt is required")
        payload = gateway_result["payload"]
    else:
        payload = gateway_result
    if not isinstance(payload, dict) or payload.get("name") != context.tool:
        raise ValueError("Gateway result does not match the scheduled operation")
    output = payload.get("output")
    if not isinstance(output, str) or len(output.encode()) > 32768:
        raise ValueError("Invalid tool output")
    success = payload.get("status") == "ok" and type(payload.get("exit_code")) is int and payload["exit_code"] == 0
    if context.tool == "write_file":
        success = success and output == "Saved " + context.arguments["path"]

    if context.tool == "fetch_issue" and success:
        try:
            issue = json.loads(output)
        except (ValueError, RecursionError):
            issue = None
        success = (isinstance(issue, dict) and isinstance(issue.get("html_url"), str)
                   and issue["html_url"].casefold() == _source(context).casefold()
                   and issue.get("state") in ("open", "closed"))

    # Hash the approved write content as well as the receipt. Gateway output for
    # two different successful writes to the same path is otherwise identical.
    digest = fingerprint(output if context.tool != "write_file" else context.arguments["content"] + "\x00" + output)
    change = transition(previous_digest, digest)
    if success:
        analyze = (workers if workers is not None else _DEFAULT_WORKERS)[context.role]
        report = analyze(context, output)
        finding = report["finding"]
        patch = ""
        if context.role == "coding" and context.tool == "read_file":
            patch = (coding.propose_patch(context, output, code_generator) if code_generator
                     else coding.default_patch(context, output))
        if patch:
            report["proposal"] = patch
    else:
        finding = "test_failure" if context.tool == "run_tests" and payload.get("exit_code") == 1 else "failed"
        report = {"summary": "沙盒測試未通過。" if finding == "test_failure" else "未取得成功的工具回執。",
                  "finding": finding, "excerpts": output.splitlines()[-3:] if finding == "test_failure" else []}
    # A worker may only contribute prose. It cannot set verifier-owned fields or
    # serialize an additional tool invocation into the result.
    if not isinstance(report.get("summary"), str) or not isinstance(finding, str):
        raise ValueError("Worker returned an invalid analysis")
    excerpts = report.get("excerpts", [])
    if not isinstance(excerpts, list) or any(not isinstance(item, str) for item in excerpts):
        raise ValueError("Worker returned invalid evidence")
    allowed = {"summary": report["summary"][:1000], "finding": finding[:64], "excerpts": [s[:500] for s in excerpts[:8]]}
    if type(report.get("location")) is int:
        allowed["location"] = report["location"]
    if isinstance(report.get("proposal"), str):
        allowed["proposal"] = report["proposal"][:20000]
    if success and context.tool in {"read_file", "fetch_url", "fetch_issue"} and context.role != "coding":
        # Keep a bounded comparison window from the original evidence, independent of
        # a replaceable summarizer and of changes to the user's preferred summary style.
        if context.tool == "fetch_issue":
            allowed["sample_lines"] = [f"{k} = {issue[k]}"[:400] for k in ("title", "state", "updated_at", "comments")
                                       if k in issue]
        else:
            allowed["sample_lines"] = [line[:400] for line in output.splitlines()[:80]]
    return {**allowed, "verified": bool(success), "source": _source(context), "tool": context.tool,
            "step_id": context.step_id, "role": context.role,
            "digest": digest, "observed_at": datetime.now(timezone.utc).isoformat(),
            "trust": ("gateway_receipt" if context.tool in {"run_tests", "write_file", "system_name", "utc_time"}
                      else "untrusted_source"), "changed": change != "unchanged", "transition": change,
            "suggestion": suggest(finding, change), "goal": context.goal, "criteria": context.criteria,
            "exit_code": payload.get("exit_code"), "side_effect": "workspace_write" if success and
            context.tool == "write_file" else "https_read" if context.tool in {"fetch_url", "fetch_issue"} else "none"}
