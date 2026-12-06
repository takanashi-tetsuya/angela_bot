"""Explicit, read-only local diagnostics. Chat text never becomes an executable."""
from __future__ import annotations

import asyncio
import os
import re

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
# arguments, URL, path, pipe, shell syntax, model proposal or background trigger.
_REQUESTS = {
    "gpu": r"(?:請|请)?(?:幫我|帮我)?(?:查(?:一下|詢|询|看)?|看看|檢查|检查|顯示|显示)(?:現在|现在|目前)?(?:的)?(?:GPU|顯存|显存)(?:使用情況|使用情况|占用|佔用|用量)?|(?:現在|现在|目前)(?:的)?(?:GPU|顯存|显存)(?:使用情況|使用情况|占用|佔用|用量)?(?:是多少|多少)?|(?:check|show)(?: my| the)? (?:gpu|vram)(?: usage)?|(?:GPU|VRAM)(?:の)?(?:使用量|使用状況)(?:を)?(?:確認して|教えて)",
    "ram": r"(?:請|请)?(?:幫我|帮我)?(?:查(?:一下|詢|询|看)?|看看|檢查|检查|顯示|显示)(?:現在|现在|目前)?(?:的)?(?:RAM|記憶體|内存|內存)(?:使用情況|使用情况|占用|佔用|用量)?|(?:check|show)(?: my| the)? (?:ram|memory)(?: usage)?|メモリ(?:の)?使用量(?:を)?(?:教えて|確認して)",
    "cpu": r"(?:請|请)?(?:幫我|帮我)?(?:查(?:一下|詢|询|看)?|看看|檢查|检查|顯示|显示)(?:現在|现在|目前)?(?:的)?CPU(?:負載|负载|使用情況|使用情况)?|(?:check|show)(?: my| the)? cpu(?: load)?|CPU(?:の)?負荷(?:を)?(?:教えて|確認して)",
    "disk": r"(?:請|请)?(?:幫我|帮我)?(?:查(?:一下|詢|询|看)?|看看|檢查|检查|顯示|显示)(?:現在|现在|目前)?(?:的)?(?:磁碟|磁盤|磁盘|硬碟|硬盘)(?:空間|空间|使用情況|使用情况|用量)?|(?:check|show)(?: my| the)? disk(?: usage| space)?|ディスク(?:の)?空き容量(?:を)?(?:教えて|確認して)",
    "os": r"(?:請|请)?(?:幫我|帮我)?(?:查(?:一下|詢|询|看)?|顯示|显示)(?:作業系統|操作系统|操作系統|系統名稱|系统名称)|(?:check|show)(?: my| the)? os",
    "time": r"(?:請|请)?(?:幫我|帮我)?(?:查(?:一下|詢|询|看)?|顯示|显示)UTC(?:時間|时间)|(?:check|show) utc time",
}
_PATTERNS = {key: re.compile(pattern, re.I) for key, pattern in _REQUESTS.items()}
_CAPABILITY = re.compile(r"(?:你|妳)(?:現在|现在|目前)?(?:能不能|可不可以|能夠|能够|可以|能|會|会)(?:在我(?:的)?電腦上|在我(?:的)?电脑上)?(?:執行|执行|運行|运行)(?:命令|指令)(?:嗎|吗|呢)?|can you (?:run|execute) commands|コマンドを実行できる(?:の)?", re.I)
_USAGE = "可用的唯讀診斷：/diag os、/diag time、/diag cpu、/diag ram、/diag disk、/diag gpu。不能執行任意 Shell 或修改系統。"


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
        return "診斷沒有成功執行，請在本機檢查工具服務和 Codex 沙盒配置。"
    return "本機唯讀診斷結果：\n" + str(payload.get("output", ""))[:3000]


async def diagnostic_reply(identity, text, conversation_key=None):
    intent = _intent(text)
    if intent is None:
        return None
    try:
        enabled = _authorized(identity, conversation_key)
    except ValueError:
        enabled = False
    if not enabled:
        return "此會話未獲授權執行本機診斷。"
    if intent == "help":
        return _USAGE
    try:
        return await asyncio.to_thread(_execute, TOOLS[intent])
    except (OSError, ValueError, RuntimeError):
        return "診斷工具暫時無法使用，沒有執行其他命令。"
