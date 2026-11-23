"""Serve fixed walk requests to a single KWin script pinned to one child PID."""
import json
import os
from time import monotonic, time

from .kwin_script import BridgeUnavailable as BridgeUnavailable, KWinScript
from .motion import Rect, Walk


class KWinBridge(KWinScript):
    script_name = "motion"
    channel_variable = "ANGELA_MOTION_DIR"

    def __init__(self):
        super().__init__()
        self._walk = Walk()
        self._status = "idle"

    def _publish(self, value):
        if self._status != value:
            tmp = self.directory / "status.tmp"
            tmp.write_text(value, encoding="ascii")
            os.replace(tmp, self.directory / "status")
            self._status = value

    def _next(self, raw):
        if len(raw) > 600:
            raise ValueError("Invalid motion observation")
        data = json.loads(raw)
        if (not isinstance(data, dict) or data.keys() != {"pid", "frame", "area"}
                or type(data["pid"]) is not int or data["pid"] != self._pid):
            raise ValueError("Mismatched window observation")
        frame, area = Rect.parse(data["frame"]), Rect.parse(data["area"])
        now = monotonic()
        cancel = self.directory / "cancel"
        request = self.directory / "walk"
        if cancel.exists():
            cancel.unlink()
            request.unlink(missing_ok=True)
            self._walk.stop()
        elif request.exists():
            # The client can request only one literal action. It never supplies screen coordinates.
            st = request.stat()
            fresh = 0 <= time() - st.st_mtime <= 2
            valid = fresh and st.st_size == 4 and request.read_bytes() == b"walk"
            request.unlink(missing_ok=True)
            if valid:
                self._walk.begin(frame, area, now)
        x = self._walk.advance(frame, area, now)
        self._publish("walking" if self._walk.confirmed else "idle")
        return "" if x is None else json.dumps(x, allow_nan=False)

    def _message(self, msg):
        from dbus_next import Message, MessageType
        if (msg.message_type != MessageType.METHOD_CALL or msg.path != "/Motion" or
                msg.interface != "org.angela.DesktopMotion" or msg.member != "Step"):
            return None
        if msg.sender != self._kwin or self._pid is None:
            return Message.new_error(msg, "org.angela.Denied", "Only this KWin session may request a step")
        try:
            if msg.signature != "s":
                raise ValueError("Unexpected signature")
            x = self._next(msg.body[0])
        except (TypeError, ValueError, OSError, RecursionError):
            self._walk.stop()
            x = ""
        return Message.new_method_return(msg, "s", [x])
