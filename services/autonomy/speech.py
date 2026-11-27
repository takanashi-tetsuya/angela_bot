"""Local permission checks and playback receipts for unsolicited spoken performances."""

import asyncio
from contextlib import closing
from datetime import datetime
import math
import os
from pathlib import Path
import sqlite3

from services.core.desktop_voice import DesktopVoice, SpokenPassage

# Each line refers only to the event the caller has observed.
LINES = {
    "task_completed": "作業が終わったわ。",
    "welcome_back": "おかえりなさい。",
    "check_in": "ひと息つきましょうか。",
    "visual_chart": "ねえ、これって何のグラフ？",
    "visual_code": "ねえ、今は何を作っているの？",
    "visual_editor": "ねえ、そのコードのどのあたりを見ているの？",
    "visual_document": "ねえ、そのページのどこが気になったの？",
    "visual_image": "ねえ、その画像のどこに注目すればいい？",
    "touch_startled": "あっ、びっくりしたわ。",
}


async def system_do_not_disturb() -> bool | None:
    """Read only the KDE notification server's Inhibited flag; unknown is quiet."""
    if not os.environ.get("DBUS_SESSION_BUS_ADDRESS"):
        return None
    try:
        from dbus_next import Message, MessageFlag, MessageType, Variant
        from dbus_next.aio import MessageBus
        from dbus_next.errors import AuthError
    except ImportError:
        return None

    bus = None
    try:
        async with asyncio.timeout(1):
            bus = MessageBus()
            await bus.connect()
            service = "org.freedesktop.Notifications"
            response = await bus.call(Message(
                destination=service, path="/org/freedesktop/Notifications",
                interface="org.freedesktop.DBus.Properties", member="Get", signature="ss",
                body=[service, "Inhibited"], flags=MessageFlag.NO_AUTOSTART,
            ))
            if response.message_type == MessageType.METHOD_RETURN and len(response.body) == 1:
                value = response.body[0]
                if isinstance(value, Variant) and value.signature == "b" and isinstance(value.value, bool):
                    return value.value
    except (EOFError, OSError, TimeoutError, ValueError, AuthError):
        pass
    finally:
        if bus is not None:
            bus.disconnect()
    return None


class SpeechPolicy:
    """Lease the output during synthesis and rate-limit speech that the player starts."""

    LEASE_SECONDS = 160  # Longer than the renderer's 150-second performance deadline.

    def __init__(self, db_path: Path):
        self.path = Path(db_path)
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.path.touch(mode=0o600, exist_ok=True)
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("CREATE TABLE IF NOT EXISTS autonomy_speech_gate (id INTEGER PRIMARY KEY CHECK(id=1), last REAL NOT NULL)")
            db.execute("""CREATE TABLE IF NOT EXISTS autonomy_speech_lease (
                id INTEGER PRIMARY KEY CHECK(id=1), execution_id TEXT NOT NULL, expires REAL NOT NULL)""")

    @staticmethod
    def allowed_now(settings, *, busy=False, audio_allowed=False, system_dnd=None, now=None) -> tuple[bool, str]:
        """Recheck revocable permissions without consuming a time slot."""
        now = now or datetime.now().astimezone()
        if not settings["enabled"]:
            return False, "disabled"
        if busy or settings["busy"]:
            return False, "busy"
        if settings["silent"]:
            return False, "silent"
        if not audio_allowed:
            return False, "audio_disabled"
        if system_dnd is not False:
            return False, "system_dnd" if system_dnd is True else "dnd_unknown"
        minute = now.hour * 60 + now.minute
        start, end = settings["quiet_start"], settings["quiet_end"]
        in_quiet = start <= minute < end if end > start else minute >= start or minute < end
        if settings["quiet_enabled"] and in_quiet:
            return False, "quiet_hours"
        return True, "allowed"

    def status(self, settings, **conditions):
        """Inspect permission, cooldown and lease without reserving or acknowledging speech."""
        permitted, reason = self.allowed_now(settings, **conditions)
        if not permitted:
            return reason
        at = conditions["now"].timestamp()
        with closing(sqlite3.connect(self.path)) as db:
            row = db.execute("SELECT last FROM autonomy_speech_gate WHERE id=1").fetchone()
            lease = db.execute("SELECT expires FROM autonomy_speech_lease WHERE id=1").fetchone()
        if row and at < row[0] + settings["speech_interval_minutes"] * 60:
            return "cooldown"
        if lease and at < lease[0]:
            return "reserved"
        return "ready"

    def reserve(self, execution_id, intent, settings, *, importance, busy=False, audio_allowed=False,
                system_dnd=None, now=None) -> tuple[bool, str, float]:
        now = now or datetime.now().astimezone()
        if (intent not in LINES and intent != "mind_share") or not isinstance(importance, (float, int)) or not math.isfinite(importance) or importance < 0.65:
            return False, "low_importance", 60.
        permitted, reason = self.allowed_now(settings, busy=busy, audio_allowed=audio_allowed, system_dnd=system_dnd, now=now)
        if not permitted:
            if reason == "quiet_hours":
                minute = now.hour * 60 + now.minute
                remaining = ((settings["quiet_end"] - minute) % 1440) * 60 - now.second
                return False, reason, max(30., min(3600., remaining))
            return False, reason, 30.
        at = now.timestamp()
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT last FROM autonomy_speech_gate WHERE id=1").fetchone()
            if row:
                remaining = row[0] + settings["speech_interval_minutes"] * 60 - at
                if remaining > 0:
                    return False, "cooldown", remaining
            lease = db.execute("SELECT expires FROM autonomy_speech_lease WHERE id=1").fetchone()
            if lease and lease[0] > at:
                return False, "reserved", min(30., lease[0] - at)
            db.execute("INSERT OR REPLACE INTO autonomy_speech_lease VALUES (1, ?, ?)",
                       (execution_id, at + self.LEASE_SECONDS))
        return True, "allowed", 0.

    def heard(self, execution_id, at):
        """The first authenticated 'started' receipt commits the cross-session cooldown."""
        with closing(sqlite3.connect(self.path)) as db, db:
            cleared = db.execute("DELETE FROM autonomy_speech_lease WHERE execution_id=?", (execution_id,))
            if not cleared.rowcount:
                return False
            db.execute("INSERT OR REPLACE INTO autonomy_speech_gate VALUES (1, ?)", (at,))
        return True

    def release(self, execution_id):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("DELETE FROM autonomy_speech_lease WHERE execution_id=?", (execution_id,))


class AutonomousSpeech:
    """Render through DesktopVoice, then wait for the actual player to drain."""

    def __init__(self, voice: DesktopVoice):
        self.voice = voice
        self.active_id = None
        self._receipt = None
        self.audible = False

    def result(self, payload) -> bool:
        if self.active_id is None or payload["id"] != self.active_id:
            return False
        if self._receipt.done():
            return True  # Delayed receipts cannot revive a cancelled or drained player.
        status = payload["status"]
        if status == "started":
            self.audible = True
        if status == "completed" and not self.audible:
            return True
        if status in {"completed", "interrupted", "failed", "unavailable"}:
            self._receipt.set_result(status)
        return True

    async def cancel(self) -> None:
        if self.active_id:
            self.result({"id": self.active_id, "status": "interrupted"})
            await self.voice.bus.publish("autonomy.cancel", id=self.active_id)

    async def speak(self, execution_id, intent, *, emotion="neutral", intensity=0.3, before_playback=None,
                    shared_text=None) -> str:
        from services.core.chatbot.reply_language import looks_like_japanese
        text = LINES.get(intent)
        if intent == "mind_share" and isinstance(shared_text, str) and 0 < len(shared_text) <= 480 and looks_like_japanese(shared_text):
            text = shared_text
        if self.active_id or not text or not self.voice.available_for_performance():
            return "unavailable"
        self.active_id = execution_id
        self._receipt = asyncio.get_running_loop().create_future()
        self.audible = False
        render = None
        try:
            async with asyncio.timeout(150):
                await self.voice.bus.publish("autonomy.speech", id=execution_id, epoch=self.voice.epoch)
                render = self.voice.start_performance(SpokenPassage(text, emotion, intensity,
                                                                    visual_question=intent.startswith("visual_")),
                                                      before_playback=before_playback)
                if render is None:
                    await self.voice.bus.publish("autonomy.cancel", id=execution_id)
                    return "unavailable"
                done, _ = await asyncio.wait([render, self._receipt], return_when=asyncio.FIRST_COMPLETED)
                if render in done:
                    if render.cancelled():
                        return "interrupted"
                    if not render.result():
                        await self.voice.bus.publish("autonomy.cancel", id=execution_id)
                        return "failed"
                status = await self._receipt
                if status == "completed" and not await render:
                    return "failed"
                return status
        except TimeoutError:
            await self.voice.bus.publish("autonomy.cancel", id=execution_id)
            return "failed"
        finally:
            if render is not None and not render.done():
                render.cancel()
                await asyncio.gather(render, return_exceptions=True)
            self._receipt.cancel()
            self.active_id = self._receipt = None
