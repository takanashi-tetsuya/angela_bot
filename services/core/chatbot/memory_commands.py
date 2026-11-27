"""Chat commands that inspect the authorized memory scope."""
from __future__ import annotations

import re

from services.core.chatbot.call_options import accepts_keyword
from packages.protocol.contracts.identity import PlatformIdentity
from packages.protocol.contracts.memory import MemoryRoute


async def memory_status(
    memory, identity: PlatformIdentity, *, conversation_key: str | None = None,
) -> str:
    try:
        options = {}
        if accepts_keyword(memory.stats, "session_id"):
            options["session_id"] = conversation_key or identity.key
        stats = await memory.stats(identity, **options)
        detail = stats["sennmem-dialog"]
        lines = [
            "記憶引擎：SENNMEM L2–L1 雙層聯想記憶",
            f"這段對話可讀取 {detail['events']} 則來源事件，有 {detail['active_boundaries']} 項追問界線。",
        ]
        for library in detail.get("document_libraries", []):
            if library["exists"]:
                lines.append(f"知識庫 {library['name']}：{library['episodes']} 個事件、{library['concepts']} 個概念。")
        return "\n".join(lines)
    except Exception as exc:
        return f"读取长期记忆状态失败：{type(exc).__name__}: {exc}"


async def memory_command(memory, identity: PlatformIdentity, command: str, args: list[str],
                         conversation_key: str | None, *, on_forget=None) -> str | None:
    documents = getattr(memory, "supports_documents", False)
    if command == "tei" and not documents:
        return "目前沒有啟用知識庫。"
    if command == "episodes" and getattr(memory, "backend_name", None) == "sennmem-dialog":
        session = conversation_key or identity.key
        if args:
            route = MemoryRoute(True, False, False, "explicit_dialog_search", knowledge_write_policy="none")
            result = await memory.recall(identity, " ".join(args), route, session_id=session)
            rows = [(e["id"], e["original"]) for e in result.raw_result["events"]]
        else:
            rows = memory.recent_sources(identity, session)
        return ("對話來源（使用 /forget_episode 來源ID 移除）：\n" + "\n".join(
            f"{sid}  {' '.join(value.split())[:50]}" for sid, value in rows)) if rows else "目前沒有符合的對話記憶來源。"
    if command == "forget_episode" and getattr(memory, "backend_name", None) == "sennmem-dialog":
        if len(args) != 1 or not re.fullmatch("[a-f0-9]{32}", args[0]):
            return "輸入 /forget_episode 加上對話記憶的來源 ID，可刪除該事件與衍生記憶。"
        session = conversation_key or identity.key
        if on_forget:
            # Tombstone first. A crash between stores may suppress an event early,
            # but can never leave a live mind note after a successful deletion.
            on_forget(identity, session, args[0])
        found = memory.forget_source(identity, session, args[0])
        if on_forget:
            return ("会話の記憶と、それに基づくメモや直近のやり取りを消したわ。配信記録は別に残るわ。"
                    if found else "この会話の記憶には、その記録は見当たらないわ。")
        return ("已從對話記憶庫刪除該事件及其衍生記憶。近期會話、交付帳本和平台紀錄另行保存。"
                if found else "本對話的記憶庫沒有這筆來源。")
    if command == "tei" and documents:
        if not args:
            return "輸入 /tei 問題或關鍵詞，可用中文、日文或原作角色名搜尋已啟用的 TEI 知識庫。"
        route = MemoryRoute(user=False, public=False, knowledge=True,
                            reason="explicit_tei_search", knowledge_write_policy="none")
        failure = "TEI 檢索失敗，請檢查 SENNMEM 知識庫。"
        try:
            result = await memory.recall(
                identity, " ".join(args), route=route, session_id=conversation_key or identity.key
            )
        except (ValueError, RuntimeError, OSError):
            return failure
        if result.error:
            return failure
        return result.context or "目前沒有符合的 TEI 來源片段。"
    return None
