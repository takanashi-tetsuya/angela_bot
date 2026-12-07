"""Explicit, read-only local diagnostics. Chat text never becomes an executable."""
from __future__ import annotations

import asyncio
import csv
import os
import re
from typing import Literal

from pydantic import BaseModel, ConfigDict

from services.mind.local_text import LocalThoughtText

from services.core.chatbot.access import whitelist_enabled, whitelist_values
from services.tool_gateway.client import GatewayClient

TOOLS = {
    "os": "system_name",
    "time": "utc_time",
    "cpu": "cpu_load",
    "ram": "memory_usage",
    "disk": "disk_usage",
    "gpu": "gpu_usage",
}
# Only full, direct requests from the current speaker. No quoted commands, free
# arguments, URL, path, pipe, shell syntax or background trigger.
_REQUESTS = {
    "gpu": r"(?:請|请)?(?:幫我|帮我)?(?:查(?:一下|詢|询|看)?|看看|檢查|检查|顯示|显示)(?:現在|现在|目前)?(?:的)?(?:GPU|顯存|显存)(?:使用情況|使用情况|狀況|状况|占用|佔用|用量)?|(?:現在|现在|目前)(?:的)?(?:GPU|顯存|显存)(?:使用情況|使用情况|占用|佔用|用量)?(?:是多少|多少)?|(?:check|show)(?: my| the)? (?:gpu|vram)(?: usage)?|(?:GPU|VRAM)(?:の)?(?:メモリ)?(?:使用量|使用状況)(?:を)?(?:確認して|教えて|見て)",
    "ram": r"(?:請|请)?(?:幫我|帮我)?(?:查(?:一下|詢|询|看)?|看看|檢查|检查|顯示|显示)(?:現在|现在|目前)?(?:的)?(?:RAM|記憶體|内存|內存)(?:使用情況|使用情况|占用|佔用|用量)?|(?:check|show)(?: my| the)? (?:ram|memory)(?: usage)?|メモリ(?:の)?使用量(?:を)?(?:教えて|確認して)",
    "cpu": r"(?:請|请)?(?:幫我|帮我)?(?:查(?:一下|詢|询|看)?|看看|檢查|检查|顯示|显示)(?:現在|现在|目前)?(?:的)?CPU(?:負載|负载|使用情況|使用情况)?|(?:check|show)(?: my| the)? cpu(?: load)?|CPU(?:の)?負荷(?:を)?(?:教えて|確認して)",
    "disk": r"(?:請|请)?(?:幫我|帮我)?(?:查(?:一下|詢|询|看)?|看看|檢查|检查|顯示|显示)(?:現在|现在|目前)?(?:的)?(?:磁碟|磁盤|磁盘|硬碟|硬盘)(?:空間|空间|使用情況|使用情况|用量)?|(?:check|show)(?: my| the)? disk(?: usage| space)?|ディスク(?:の)?空き容量(?:を)?(?:教えて|確認して)",
    "os": r"(?:請|请)?(?:幫我|帮我)?(?:查(?:一下|詢|询|看)?|顯示|显示)(?:作業系統|操作系统|操作系統|系統名稱|系统名称)|(?:check|show)(?: my| the)? os",
    "time": r"(?:請|请)?(?:幫我|帮我)?(?:查(?:一下|詢|询|看)?|顯示|显示)UTC(?:時間|时间)|(?:check|show) utc time",
}
_PATTERNS = {key: re.compile(pattern, re.I) for key, pattern in _REQUESTS.items()}
_CAPABILITY = re.compile(r"(?:你|妳)(?:現在|现在|目前)?(?:能不能|可不可以|能夠|能够|可以|能|會|会)(?:在我(?:的)?電腦上|在我(?:的)?电脑上)?(?:執行|执行|運行|运行)(?:命令|指令)(?:嗎|吗|呢)?|can you (?:run|execute) commands|コマンドを実行できる(?:の)?", re.I)
_USAGE = "私が確認できるのは、OS、UTC時刻、CPU負荷、メモリ、ディスク容量、GPUの使用状況よ。たとえば「今のGPUメモリの使用量を確認して」と普通に頼んでね。任意のシェルコマンドやシステムの変更はできないわ。"


def _authorized(identity, conversation_key):
    if os.getenv("ANGELA_HOST_DIAGNOSTICS") != "1":
        return False
    user = identity.platform_user_id
    if identity.platform in {"desktop", "console"}:
        return user == "local" and conversation_key == identity.key + ":session:default"
    if identity.platform != "telegram":
        return False
    owner = os.getenv("ANGELA_HOST_DIAGNOSTICS_TELEGRAM_USER_ID", "").strip()
    return bool(owner and owner.isascii() and owner.isdecimal() and user == owner
                and conversation_key == f"telegram:{owner}:root:{owner}"
                and whitelist_enabled("telegram")
                and owner in whitelist_values("telegram", "TELEGRAM_ALLOWED_USERS"))


def _intent(text):
    if not isinstance(text, str) or len(text) > 160 or "\n" in text or "\r" in text:
        return None
    clean = text.strip().rstrip("。！？!?").strip()
    if clean == "/diag":
        return "help"
    if clean.startswith("/diag "):
        requested = clean[6:].strip()
        return requested if requested in TOOLS else "help"
    if _CAPABILITY.fullmatch(clean):
        return "help"
    for name, pattern in _PATTERNS.items():
        if pattern.fullmatch(clean):
            return name
    return None


# A model may classify a user request into one already-defined operation; it never
# returns an executable or its arguments. Do not send conversation history to it.
_DIRECT = re.compile(
    r"^(?:(?:請|请)(?:你|妳)?(?:幫我|帮我)?|(?:你|妳)?(?:能不能|可不可以|能否|可以)?(?:幫我|帮我)|"
    r"(?:你|妳)(?:能不能|可不可以|能否)\s*|(?:我想(?:知道|看|查)|想知道|告訴我|告诉我|查看|查詢|查询|檢查|检查|看看|看一下|目前|現在|现在)|"
    r"(?:check|show|please check|please show|could you|can you|tell me|what is|how much)\b|(?:調べて|確認して))", re.I)
_READ = re.compile(r"查|檢查|检查|看|確認|确认|顯示|显示|知道|告訴|告诉|多少|使用量|使用情況|使用情况|占用|佔用|負載|负载|容量|溫度|温度|check|show|tell me|how much|usage|load|調べ|教えて|残り|空き", re.I)
_DOMAINS = {
    "gpu": re.compile(r"GPU|顯存|显存|VRAM|グラフィック", re.I),
    "ram": re.compile(r"(?<![A-Za-z0-9])RAM(?![A-Za-z0-9])|記憶體|内存|內存|メモリ|system memory", re.I),
    "cpu": re.compile(r"CPU|處理器|处理器|プロセッサ", re.I),
    "disk": re.compile(r"磁碟|磁盤|磁盘|硬碟|硬盘|disk|ディスク", re.I),
    "os": re.compile(r"作業系統|操作系统|操作系統|系統名稱|系统名称|operating system", re.I),
    "time": re.compile(r"UTC", re.I),
}
_GENERIC_HOST = re.compile(r"(?:我(?:的|這台|这台)?電腦|我(?:的|這台|这台)?电脑|my computer|my PC|私の(?:PC|パソコン))", re.I)
_FORBIDDEN = re.compile(r"""[\r\n\x00;|&<>/\\`"'「」『』“”‘’$]|https?:|(?:執行|执行|運行|运行|刪除|删除|安裝|安装|修改|下載|下载|上傳|上传|或者|或是|然後|然后|順便)|\b(?:sudo|bash|sh|run|execute|delete|install|write|upload|download)\b""", re.I)


class DiagnosticChoice(BaseModel):
    model_config = ConfigDict(extra="forbid")
    operation: Literal["os", "time", "cpu", "ram", "disk", "gpu", "none"]


def _candidates(text):
    if not isinstance(text, str) or len(text) > 160 or _FORBIDDEN.search(text):
        return ()
    clean = text.strip()
    japanese_request = bool(re.search(r"(?:教えて|確認して|調べて)(?:ください)?[。！？!?]*$", clean))
    if not (_DIRECT.search(clean) or japanese_request) or not _READ.search(clean):
        return ()
    # GPU memory is one domain, not an independent RAM request.
    domain_text = re.sub(r"GPU\s*(?:の\s*)?(?:メモリ|memory|記憶體|內存|内存)", "GPU", text, flags=re.I)
    domains = tuple(key for key, pattern in _DOMAINS.items() if pattern.search(domain_text))
    # One independent request, one action. Reject explicit multi-domain requests.
    if len(domains) == 1:
        return domains
    if not domains and _GENERIC_HOST.search(text):
        return ("cpu", "ram", "gpu", "disk")
    return ()


async def _model_choice(text, candidates, provider=None):
    model = provider if provider is not None else LocalThoughtText()
    messages = [
        {"role": "system", "content": "Classify this single explicit read-only computer-status request. "
         "Select exactly one operation from the listed options, or none for ambiguity, unrelated, or "
         "unsupported requests. Never produce shell commands, arguments, file paths, or additional actions. "
         "cpu = load average; ram = system memory usage; disk = root filesystem capacity; "
         "gpu = GPU memory and utilization; os = OS name; time = UTC clock. "
         "Operator-allowed choices for this request: " + ", ".join(candidates)},
        {"role": "user", "content": text},
    ]
    result = await model.complete_local_text(messages, DiagnosticChoice, 48)
    chosen = DiagnosticChoice.model_validate(result).operation
    return chosen if chosen in candidates else None


def _execute(tool):
    gateway = GatewayClient()
    try:
        event = gateway.request(tool, {})
    finally:
        gateway.close()
    payload = event.get("payload", {})
    if (event.get("type") != "tool.result" or payload.get("name") != tool
            or payload.get("level") != "L0" or payload.get("status") != "ok"
            or payload.get("exit_code") != 0):
        return "診断を実行できなかったわ。ローカルのツールサービスと診断用サンドボックスの設定を確認してね。"
    return _format_result(tool, str(payload.get("output", ""))[:3000])


def _format_result(tool, output):
    # Parse only fixed diagnostic formats; do not send tool output to a model or
    # treat it as instructions. Preserve literal technical data when necessary.
    lines = output.splitlines()
    try:
        if tool == "gpu_usage":
            rows = list(csv.reader(lines, skipinitialspace=True))
            if len(rows) >= 2 and all(len(row) == 5 for row in rows):
                details = ["{} のVRAMは {} / {}、GPU使用率は {}、温度は {} °C ね。".format(
                    row[0], row[2], row[1], row[3], row[4]) for row in rows[1:]]
                return "GPUの状態を確認したわ。\n" + "\n".join(details)
        if tool == "memory_usage":
            row = next(line.split() for line in lines if line.startswith("Mem:"))
            if len(row) >= 7:
                return f"メモリの使用状況を確認したわ。合計 {row[1]} MiB、使用中 {row[2]} MiB、利用可能 {row[6]} MiB ね。"
        if tool == "cpu_load":
            loads = output.split()
            if len(loads) == 5 and all(re.fullmatch(r"\d+(?:\.\d+)?", n) for n in loads[:3]):
                return f"CPUのロードアベレージは、直近1分 {loads[0]}、5分 {loads[1]}、15分 {loads[2]} ね。"
        if tool == "disk_usage" and len(lines) >= 2:
            row = lines[-1].split()
            if len(row) >= 6:
                return f"ルートファイルシステムの容量は {row[-5]}、使用中 {row[-4]}、空き {row[-3]}、使用率 {row[-2]} ね。"
        if tool == "system_name":
            return f"OSを確認したわ。{output} ね。"
        if tool == "utc_time":
            return f"現在のUTC時刻は {output} よ。"
    except (StopIteration, ValueError, IndexError, csv.Error):
        pass
    return "読み取り専用の診断結果よ。\n" + output


async def diagnostic_reply(identity, text, conversation_key=None):
    intent = _intent(text)
    candidates = _candidates(text) if intent is None else ()
    if intent is None and not candidates:
        return None
    try:
        enabled = _authorized(identity, conversation_key)
    except ValueError:
        enabled = False
    if not enabled:
        return "この会話ではローカル診断の実行が許可されていないわ。"
    if intent == "help":
        return _USAGE
    if intent is None:
        try:
            intent = await asyncio.wait_for(_model_choice(text, candidates), timeout=35)
        except Exception:
            return "ローカルモデルで診断内容を確認できなかったわ。コマンドは実行していないよ。"
        if intent is None:
            return "一度に確認できるのは登録済みの読み取り専用診断一つよ。どの状態を確認してほしいか教えてね。"
    try:
        return await asyncio.to_thread(_execute, TOOLS[intent])
    except (OSError, ValueError, RuntimeError):
        return "診断ツールが利用できなかったわ。他のコマンドは実行していないよ。"
