"""Map an explicit /dev request to a single typed proposal for the Tool Gateway."""

import asyncio
import json
import re

from packages.protocol.contracts.tool_limits import WORKSPACE_FILE_BYTES
from services.tool_gateway.policy_engine import load_policy
from .chatbot.llm.engine import EngineFactory, Message

_PROMPT = """Turn one explicit development request into ONE JSON proposal for the desktop Tool Gateway.
Send exactly {"name":"tool_name","arguments":{...}}. If unsupported, ambiguous, or requiring
multiple operations, return {"name":"unsupported","arguments":{}}. Do not invoke tools.
Available operations:
system_name {} or utc_time {} to report the OS or UTC clock.
read_file {"path":"..."} to read one authorized workspace text file.
run_tests {"path":"test_name.py","files":["dep.py"]} to run a Python unittest in the sandbox.
Additional files are optional. All file paths must appear literally in the user's request.
write_file {"path":"...","content":"..."} proposes a complete UTF-8 file for human approval.
The Gateway accepts up to %d UTF-8 bytes per file. For long documents, use the desktop write-file form to supply the full text.
fetch_url {"url":"..."} proposes an HTTPS GET for human approval. Copy the single URL verbatim from
the request. Only Python 3 and Godot stable static documentation URLs, including their localized
editions, are supported. Never infer a URL from a page title or choose between multiple destinations.
fetch_url {"resource":"python_docs"} is the named shortcut for a request for the Python unittest
documentation without a URL. When the request contains a URL, use the url form exclusively.
Never return shell strings, arbitrary URLs, private directories, permissions or approval decisions.
Do not derive workspace file contents, prior conversations, credentials, or commands from context.
Only the current user request is provided. Return JSON without markdown or commentary.""" % WORKSPACE_FILE_BYTES
_PATH_TOKEN = re.compile(r"[A-Za-z0-9_./~\\-]+")
_URL_TOKEN = re.compile(r"""(?P<open>^|[\s`"'(<「『（：])(?P<url>https?://\S+)""", re.I)
_CLOSERS = {"`": "`", '"': '"', "'": "'", "(": ")", "<": ">", "「": "」", "『": "』", "（": "）"}
_INVALID = "無法將需求對應到一項已授權工具。請指定單一操作，並在需要時附上工作區相對檔名或完整文件網址。"


def _fields(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError(_INVALID)
    return result


def _mock(request):
    if request in {"UTC 時間", "UTC time"}:
        return {"name": "utc_time", "arguments": {}}
    if request in {"系統名稱", "system name"}:
        return {"name": "system_name", "arguments": {}}
    if request in {"下載 Python unittest 文件", "fetch Python unittest docs"}:
        return {"name": "fetch_url", "arguments": {"resource": "python_docs"}}
    if match := re.fullmatch(r"(?:讀取|下載|fetch|read)\s+(https?://\S+)", request):
        return {"name": "fetch_url", "arguments": {"url": match[1]}}
    if match := re.fullmatch(r"(讀取|read|執行測試|test)\s+(\S+)", request):
        tool = "read_file" if match[1] in {"讀取", "read"} else "run_tests"
        return {"name": tool, "arguments": {"path": match[2]}}
    if match := re.fullmatch(r"(?:寫入|write)\s+(\S+)[ \t]+(.+)", request, re.DOTALL):
        return {"name": "write_file", "arguments": {"path": match[1], "content": match[2]}}
    raise ValueError(_INVALID)


def _fetch_target_matches(request, arguments):
    if "url" not in arguments:
        lower = request.lower()
        named_resource = "python_docs" in lower or (
            "python" in lower and any(word in lower for word in ("unittest", "單元測試", "单元测试"))
        )
        return "://" not in request and named_resource
    urls = []
    for match in _URL_TOKEN.finditer(request):
        url = match["url"].removesuffix("。")
        if closer := _CLOSERS.get(match["open"]):
            url = url.removesuffix(closer)
        urls.append(url)
    # A nested URL or one embedded in another token must not become a standalone destination.
    return len(urls) == request.count("://") and set(urls) == {arguments["url"]}


async def plan_development(text: str, *, mock: bool = False) -> dict:
    if not isinstance(text, str) or len(text) > 8192 or "\x00" in text:
        raise ValueError(_INVALID)
    request = text.strip()
    if request.startswith("/dev ") or request == "/dev":
        request = request[4:].lstrip()
    if not request:
        raise ValueError(_INVALID)
    if mock:
        proposal = _mock(request)
    else:
        try:
            async with asyncio.timeout(35):
                reply = await EngineFactory.create("chat_fast").generate_response(
                    [Message(role="user", content=request)], system_prompt=_PROMPT,
                    task_context="desktop_development", max_retries=1, deadline_seconds=30,
                    request_options={"max_tokens": 2048, "response_format": {"type": "json_object"}},
                )
            if (not isinstance(reply, str) or len(reply.encode("utf-8")) > 16_384 or
                    getattr(reply, "finish_reason", "stop") not in {None, "stop", "STOP", "end_turn"}):
                raise ValueError(_INVALID)
            proposal = json.loads(reply, object_pairs_hook=_fields)
        except Exception:
            # Provider diagnostics and tokens do not belong in the desktop chat or the audit output.
            raise ValueError(_INVALID) from None
    if not isinstance(proposal, dict) or proposal.keys() != {"name", "arguments"}:
        raise ValueError(_INVALID)
    name, arguments = proposal["name"], proposal["arguments"]
    if not isinstance(arguments, dict):
        raise ValueError(_INVALID)
    try:
        # Pure validation. The independent service rechecks its own policy and binds any L2 approval.
        load_policy().command(name, arguments)
    except (TypeError, ValueError, OSError):
        raise ValueError(_INVALID) from None
    if name == "fetch_url" and not _fetch_target_matches(request, arguments):
        raise ValueError(_INVALID)
    mentioned = {token.rstrip(".") for token in _PATH_TOKEN.findall(request)}
    paths = [arguments["path"], *arguments.get("files", [])] if "path" in arguments else []
    if any(path not in mentioned for path in paths):
        raise ValueError(_INVALID)
    return proposal
