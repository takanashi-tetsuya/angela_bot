"""A private Telegram conversation uses the canonical MindRuntime, never desktop private records.

No commands, tools, retrieval or network access are granted to idle thoughts.
The only optional effect is a Japanese conversational line to the explicitly
configured private owner, after opt-in.
"""
from __future__ import annotations

from collections import deque
import os
import re
from uuid import uuid4
from zoneinfo import ZoneInfo

from packages.protocol.contracts.delivery import exchange_turn_id, waking_time_at
from packages.protocol.contracts.identity import PlatformIdentity
from services.core.chatbot.checkin_preferences import asks_for_space, topic_preferences
from services.core.chatbot.reply_language import looks_like_japanese
from services.core.chatbot.utils.logger import setup_logger

LOG = setup_logger(__name__)


class TelegramCharacterLife:
    def __init__(self, runtime, user_id):
        self.runtime = runtime
        self.user_id = str(user_id)
        self.owner = f"telegram:{self.user_id}"
        self.session = f"telegram:{self.user_id}:root:{self.user_id}"
        self._sandbox_flow = None
        self._pending_sandbox_notices: deque[str] = deque(maxlen=16)
        if runtime.owner != self.owner:
            raise ValueError("Character scope mismatch")

    def attach_sandbox(self, sandbox_flow) -> None:
        """Share the verified owner's SandboxGateway and approval flow with background MindRuntime."""
        from services.core.chatbot.sandbox_chat import format_approval_preview_block, sandbox_shell_enabled

        if sandbox_flow is None or not sandbox_shell_enabled():
            return
        self._sandbox_flow = sandbox_flow
        self.runtime.sandbox_gateway = sandbox_flow.gateway
        if not hasattr(self, "_pending_sandbox_notices"):
            self._pending_sandbox_notices = deque(maxlen=16)

        def _on_approval(pending_item, reason: str) -> None:
            identity = PlatformIdentity("telegram", self.user_id)
            sandbox_flow.register_pending(identity, self.session, [pending_item])
            header = f"自律思考からサンドボックス実行を提案したわ。\n理由: {reason}\n\n" if reason else ""
            self._pending_sandbox_notices.append(header + format_approval_preview_block([pending_item]))

        self.runtime.on_sandbox_approval = _on_approval

    async def deliver_sandbox_notice(self, room, *, can_send, busy, send) -> bool:
        """Deliver queued background sandbox approval previews to the verified private owner."""
        notices = getattr(self, "_pending_sandbox_notices", None)
        if (not notices or str(room.user_id) != self.user_id or room.thread_id or not self.runtime.active
                or os.getenv("ANGELA_TELEGRAM_MIND_USER_ID", "") != self.user_id
                or not can_send(room) or busy(room)):
            return False
        text = notices.popleft()
        try:
            await send(room, text)
        except Exception:
            notices.appendleft(text)
            return False
        LOG.info("Private Telegram background sandbox approval notice delivered")
        return True

    @property
    def mode(self):
        return self.runtime.mode

    def allows(self, identity, session):
        return (identity.key == self.owner and session == self.session
                and os.getenv("ANGELA_TELEGRAM_MIND_USER_ID", "") == self.user_id)

    def writer_notes(self, identity, session):
        if not self.allows(identity, session) or not self.runtime.active:
            return ()
        snapshot = self.runtime.store.snapshot()
        return tuple(n.text for n in snapshot.notes
                     if n.audience == "shareable" and not n.feature_preference)[:2]

    def writer_previous_speech(self, identity, session):
        if not self.allows(identity, session) or not self.runtime.active:
            return None
        recent = self.runtime.store.recent_shared_speech()
        return recent["text"] if recent else None

    def writer_self_state(self, identity, session):
        return {}

    def project(self, memory, identity, session, delivery_id, store_identity):
        if not self.allows(identity, session):
            return
        if not store_identity or memory.storage_identity != store_identity:
            raise RuntimeError("Character source store mismatch")
        source = exchange_turn_id(delivery_id, "user")
        text = memory.delivered_source_text(identity, session, source)
        if text is None:
            self.forget(identity, session, source)
            return
        self.runtime.store.append_event("desktop.dialogue", source, "dialogue.delivered",
                                        text[:900], audience="local", foreground=True)
        self.runtime.wake()

    def forget(self, identity, session, source_id):
        if self.allows(identity, session):
            self.runtime.revoke_dialogue(source_id)

    def command(self, arguments):
        if not self.runtime.active:
            return "今は思考の記録を開けないわ。"
        settings = self.runtime.budget.get_settings(self.owner)
        if arguments == ["on"]:
            settings = self.runtime.budget.set_settings(self.owner, enabled=True, silent=False)
            self.runtime.settings_changed(settings)
            return "わかったわ。気になることがあったら、私からも声をかけるね。"
        if arguments == ["off"]:
            settings = self.runtime.budget.set_settings(self.owner, enabled=False, silent=True)
            self.runtime.settings_changed(settings)
            return "わかったわ。こちらからの思考と連絡は止めておくね。"
        state = "動作中" if settings["enabled"] else "停止中"
        speech = "停止中" if settings["silent"] else "許可済み"
        count = self.runtime.budget.decision_calls_today(self.owner)
        budget = settings["daily_llm_budget"]
        gw = getattr(self.runtime, "sandbox_gateway", None)
        sbx_desc = f"有効（モード: {gw.approval_mode.value}）" if gw is not None else "無効"
        return (
            f"思考: {state}。今日の思考回数: {count}/{budget}。手帳の記録: {len(self.runtime.store.snapshot().notes)}件。"
            f"自発的な連絡: {speech}。サンドボックス自律実行: {sbx_desc}。 /mind on・/mind off で切り替えられるわ。"
        )

    def pause_if_requested(self, text):
        if asks_for_space(text) or any(not x.allowed for x in topic_preferences(text)) or re.search(
                r"しばらく(?:連絡|話しかけ)|話しかけないで|そっとして|連絡しないで", text):
            settings = self.runtime.budget.set_settings(self.owner, silent=True)
            self.runtime.settings_changed(settings)

    def contact_enabled(self):
        return True

    def allows_outbound_note(self, note):
        return True

    async def deliver_work_notice(self, room, *, can_send, busy, send, permits_text=lambda text: True):
        """Notify only the opted-in private owner that an explicit draft is ready.
        No model-generated content or source text is sent automatically.
        """
        runtime = self.runtime
        if (str(room.user_id) != self.user_id or room.thread_id or not runtime.active
                or os.getenv("ANGELA_TELEGRAM_MIND_USER_ID", "") != self.user_id
                or not can_send(room) or busy(room) or not self.contact_enabled()
                or runtime.work is None):
            return False
        settings = runtime.budget.get_settings(self.owner)
        now = runtime.clock()
        if (not settings["enabled"] or settings["silent"] or settings["busy"]
                or waking_time_at(now, ZoneInfo("Asia/Tokyo")) != now):
            return False
        notice = runtime.work.claim_review_notice()
        if notice is None:
            return False
        text = (("リマインダーの時間になったわ。 /work show " if notice["kind"] == "reminder"
                 else "定期タスクの下書きが確認できる状態になったわ。未検証の結果よ。 /work show ")
                + notice["id"])
        if (not runtime.work.review_notice_current(notice) or not can_send(room)
                or busy(room) or not self.contact_enabled() or not permits_text(text)):
            runtime.work.finish_review_notice(notice, "suppressed")
            return False
        try:
            await send(room, text)
        except Exception:
            runtime.work.finish_review_notice(notice, "uncertain")
            return False
        runtime.work.finish_review_notice(notice, "delivered")
        return True

    async def deliver_thought(self, room, *, can_send, busy, send, permits_text=lambda text: True):
        runtime = self.runtime
        if (str(room.user_id) != self.user_id or room.thread_id or not runtime.active
                or os.getenv("ANGELA_TELEGRAM_MIND_USER_ID", "") != self.user_id
                or not can_send(room) or busy(room) or not self.contact_enabled()):
            return False
        settings = runtime.budget.get_settings(self.owner)
        now = runtime.clock()
        if (not settings["enabled"] or settings["silent"] or settings["busy"]
                or waking_time_at(now, ZoneInfo("Asia/Tokyo")) != now):
            return False
        last_attempt = runtime.home / "last-contact-at"
        try:
            cooldown = max(60.0, float(os.getenv("ANGELA_MIND_CONTACT_COOLDOWN_SECONDS", "86400")))
        except ValueError:
            cooldown = 86400.0
        if last_attempt.exists() and now - float(last_attempt.read_text()) < cooldown:
            return False
        note = runtime.store.speech_note()
        if not note or not note.utterance or not self.allows_outbound_note(note) or not looks_like_japanese(note.utterance):
            return False
        # The model can only propose a line of chat. No tools are available here.
        if len(note.utterance) > 240 or re.search(r"https?://|```", note.utterance) or not permits_text(note.utterance):
            return False
        execution = uuid4().hex
        if not runtime.store.claim_speech(note.id, execution):
            return False
        if not runtime.store.speech_current(note.id) or busy(room) or not can_send(room) or not self.contact_enabled() or not permits_text(note.utterance):
            runtime.store.record_execution_result(execution, "speak", "interrupted", channel="speech")
            return False
        # Reserve the daily contact before network I/O; never retry an uncertain send.
        temporary = last_attempt.with_suffix(".tmp")
        temporary.write_text(str(now))
        os.chmod(temporary, 0o600)
        temporary.replace(last_attempt)
        try:
            await send(room, note.utterance)
        except Exception:
            runtime.store.record_execution_result(execution, "speak", "failed", channel="speech")
            return False
        runtime.store.record_execution_result(execution, "speak", "completed", channel="speech")
        runtime.budget.log_event(self.owner, "speech.result", data={
            "status": "completed", "id": execution, "intent": "speak", "text": note.utterance})
        LOG.info("Private Telegram character thought delivered")
        return True


class SharedPersonalLife(TelegramCharacterLife):
    """One Core journal, one memory owner, two authenticated transport surfaces."""

    def __init__(self, runtime, personal_owner):
        if runtime.owner != "desktop:local":
            raise ValueError("Personal Core owner mismatch")
        self.runtime = runtime
        self.personal_owner = personal_owner
        self.user_id = personal_owner.telegram_id
        self.owner = runtime.owner
        self.session = personal_owner.telegram_session
        self._desktop_life = None
        self._sandbox_flow = None
        self._pending_sandbox_notices: deque[str] = deque(maxlen=16)

    @property
    def desktop_life(self):
        if self._desktop_life is None:
            from services.core.chatbot.character_life import CharacterLife
            self._desktop_life = CharacterLife(self.runtime)
        return self._desktop_life

    def allows(self, identity, session):
        return self.personal_owner.allows(identity, session)

    def writer_notes(self, identity, session):
        if self.personal_owner.desktop(identity, session):
            return self.desktop_life.writer_notes(identity, session)
        return super().writer_notes(identity, session)

    def writer_previous_speech(self, identity, session):
        if self.personal_owner.desktop(identity, session):
            return self.desktop_life.writer_previous_speech(identity, session)
        # Desktop playback may contain screen observations; do not reuse remotely.
        return None

    def writer_self_state(self, identity, session):
        return self.desktop_life.writer_self_state(identity, session)

    async def local_feature_reply(self, text, previous=None):
        return await self.desktop_life.local_feature_reply(text, previous)

    def local_focus_reply(self, text):
        return self.desktop_life.local_focus_reply(text)

    def _contact_marker(self):
        return self.runtime.home / ("telegram-contact-" + self.user_id)

    def contact_enabled(self):
        return self._contact_marker().is_file()

    def allows_outbound_note(self, note):
        return self.runtime.store.remote_text_allowed(note.id)

    def command(self, arguments):
        if not self.runtime.active:
            return "今は思考の記録を開けないわ。"
        if arguments == ["on"]:
            self._contact_marker().touch(mode=0o600)
        elif arguments == ["off"]:
            self._contact_marker().unlink(missing_ok=True)
        response = super().command(arguments)
        if arguments not in (["on"], ["off"]):
            response += " Telegramへの連絡: " + ("許可済み" if self.contact_enabled() else "停止中")
        return response

    def pause_if_requested(self, text):
        super().pause_if_requested(text)
        if self.runtime.budget.get_settings(self.owner)["silent"]:
            self._contact_marker().unlink(missing_ok=True)


async def start_telegram_life(home, user_id):
    from services.mind.deliberation import LocalThoughtModel
    from services.mind.runtime import MindRuntime

    if not re.fullmatch(r"[1-9][0-9]{0,18}", user_id):
        raise ValueError("ANGELA_TELEGRAM_MIND_USER_ID must identify a numeric private owner")
    # Headless and desktop launches acquire the same writer lease and journal.
    directory = home / "data" / "autonomy"
    provider = LocalThoughtModel()

    async def text_only(data):
        # Remove experiments and the board from the idle inference path.
        data = {k: v for k, v in data.items() if k != "board"}
        data["self_capabilities"] = {}
        omitted = {r["id"] for r in data["sources"] if r["evidence_type"] in
                   {"initial_configuration", "user_edit_receipt", "angela_edit_receipt"}}
        data["sources"] = [dict(r, links=[link for link in r.get("links", []) if link not in omitted])
                           for r in data["sources"] if r["id"] not in omitted]
        data["recent_inputs"] = [r for r in data["recent_inputs"] if r not in omitted]
        result = await provider(data)
        note = result.note
        if note:
            note = note.model_copy(update={"activity": None, "feature_preference": None})
        return result.model_copy(update={"note": note, "intent": None, "board_receipt": None})

    runtime = MindRuntime(directory, owner="desktop:local", provider=text_only)
    if not await runtime.start(background=False):
        await runtime.close()
        raise RuntimeError("Telegram character journal already has a writer")
    # Consent starts disabled for new journals; persisted explicit on/off survives restart.
    try:
        from packages.protocol.contracts.personal_owner import PersonalOwner
        runtime.start_background()
        return SharedPersonalLife(runtime, PersonalOwner(user_id))
    except BaseException:
        await runtime.close()
        raise
