"""Slash commands the owner can type on any surface. Replies are in Japanese."""
from __future__ import annotations

from typing import TYPE_CHECKING

from angela.perception import screen

if TYPE_CHECKING:
    from .assistant import Assistant

HELP = """使えるコマンド:
/clear 会話の流れをリセット（記憶は残るよ）
/memory [検索語] 覚えていることを見る
/forget <ID> 記憶を消す
/notes メモを見る ・ /notes delete <番号> メモを消す
/tasks 予定とリマインダー
/cancel <ID> 予定を取り消す
/approvals 確認待ちの操作
/approve <ID> ・ /deny <ID> 操作を許可・拒否
/mind on|off 自分から話しかけるかどうか
/screen on|off ときどき画面をのぞくかどうか
/status 状態"""


async def run(assistant: Assistant, line: str, platform: str) -> str:
    name, _, rest = line.strip().partition(" ")
    name = name.split("@", 1)[0].casefold()
    arg = rest.strip()
    s = assistant.s
    if name in ("/help", "/start"):
        return HELP
    if name == "/clear":
        s.history.clear_context()
        return "会話の流れをリセットしたよ。覚えていることはそのままだからね。"
    if name == "/memory":
        try:
            items = await (s.memory.search(arg, 10) if arg else s.memory.list(30))
        except Exception:  # noqa: BLE001
            return "ごめん、今は記憶を開けないみたい。"
        if not items:
            return "まだ何も覚えていないよ。" if not arg else "それに関することは覚えていないみたい。"
        return "\n".join(f"{item.id[:8]}  {item.text}" for item in items)
    if name == "/forget":
        if not arg:
            return "消したい記憶の ID を教えてね（/memory で見られるよ）。"
        try:
            items = await s.memory.list(500)
        except Exception:  # noqa: BLE001
            return "ごめん、今は記憶を開けないみたい。"
        matches = [item for item in items if item.id.startswith(arg)]
        if len(matches) != 1:
            return "その ID の記憶が見つからないよ。" if not matches else "ID が短すぎて一つに絞れないよ。"
        await s.memory.forget(matches[0].id)
        return f"忘れたよ：{matches[0].text}"
    if name == "/notes":
        sub, _, number = arg.partition(" ")
        if sub in ("delete", "del", "rm"):
            if not number.lstrip("#").isdigit():
                return "消したいメモの番号を付けてね。例：/notes delete 3"
            return "消したよ。" if s.notes.delete(int(number.lstrip("#")), by="owner") else "その番号のメモはないよ。"
        notes = s.notes.active()
        if not notes:
            return "メモはまだないよ。"
        return "\n".join(f"#{n.id} {'（あなたが言ったこと）' if n.source == 'owner' else '（わたしの推測）'} {n.text}"
                         for n in notes)
    if name == "/tasks":
        tasks = s.mind.active_tasks()
        if not tasks:
            return "予定もリマインダーもないよ。"
        return "\n".join(task.describe(s.config.owner.zone) for task in tasks)
    if name == "/cancel":
        if not arg.lstrip("#").isdigit():
            return "取り消す予定の番号を教えてね（/tasks で見られるよ）。"
        return "取り消したよ。" if s.mind.cancel_task(int(arg.lstrip("#"))) else "その番号の予定は見つからないよ。"
    if name == "/approvals":
        if s.sandbox is None:
            return "サンドボックスは今使っていないよ。"
        pending = s.sandbox.approvals.pending()
        if not pending:
            return "確認待ちの操作はないよ。"
        return "\n\n".join(_describe(a) for a in pending)
    if name in ("/approve", "/deny"):
        if not arg:
            return f"ID を付けてね。例：{name} abc123"
        decided = await assistant.decide_approval(arg, name == "/approve")
        if decided is None:
            return "その ID の確認待ちは見つからないよ（もう決まったか、期限切れかも）。"
        approval, outcome = decided
        if outcome.status == "denied":
            return f"わかった、{approval.id} はやめておくね。"
        label = "できたよ" if outcome.status == "ok" else "うまくいかなかった"
        return f"{label}（{approval.id}）\n{outcome.output[:3000]}"
    if name == "/mind":
        if arg in ("on", "off"):
            s.mind.set_setting("mind_enabled", "1" if arg == "on" else "0")
            return "自分からも話しかけるね。" if arg == "on" else "しばらく自分からは話しかけないでおくね。"
        state = "オン" if mind_enabled(assistant) else "オフ"
        return f"今は{state}だよ。/mind on か /mind off で切り替えられるよ。"
    if name == "/screen":
        if s.screen is None or not s.config.perception.watch_minutes:
            return "画面をのぞく機能は今使っていないよ（config.toml の [perception]）。"
        if arg in ("on", "off"):
            s.mind.set_setting(screen.WATCH_KEY, "1" if arg == "on" else "0")
            if arg == "off":
                s.mind.set_setting(screen.NOTE_KEY, "")
            return "ときどき画面をのぞくね。" if arg == "on" else "画面はのぞかないでおくね。前に見たメモも消したよ。"
        state = "オン" if screen.watching(s.mind) else "オフ"
        return f"今は{state}だよ。/screen on か /screen off で切り替えられるよ。"
    if name == "/status":
        models = ", ".join(route.model for route in s.config.models.chain("chat"))
        sandbox = "オン" if s.sandbox is not None else "オフ"
        pending = len(s.sandbox.approvals.pending()) if s.sandbox else 0
        return (f"モデル: {models}\n自分から話しかける: {'オン' if mind_enabled(assistant) else 'オフ'}\n"
                f"サンドボックス: {sandbox}（確認待ち {pending} 件）\n予定: {len(s.mind.active_tasks())} 件")
    return "そのコマンドは知らないなあ。/help で一覧が見られるよ。"


def mind_enabled(assistant: Assistant) -> bool:
    s = assistant.s
    return s.config.mind.enabled and s.mind.setting("mind_enabled", "1") == "1"


def _describe(approval) -> str:
    detail = approval.arguments.get("command") or approval.arguments.get("path", "")
    return f"{approval.id}  {approval.tool}: {detail}\n理由: {approval.reason or '—'}\n審査: {approval.review}"
