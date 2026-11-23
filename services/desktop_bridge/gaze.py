"""Send the latest relative pointer sample to the avatar's private runtime directory."""
import os
import re
from time import monotonic

from .kwin_script import KWinScript

_SAMPLE = re.compile(r"(\d{1,10}) (-?\d{1,5}) (-?\d{1,5})", re.ASCII)


class GazeBridge(KWinScript):
    script_name = "gaze"
    channel_variable = "ANGELA_GAZE_DIR"

    def __init__(self):
        super().__init__()
        self._last_write = float("-inf")
        self._sequence = 0

    def _message(self, msg):
        from dbus_next import Message, MessageType
        if (msg.message_type != MessageType.METHOD_CALL or msg.path != "/Gaze" or
                msg.interface != "org.angela.DesktopGaze" or msg.member != "Observe"):
            return None
        if msg.sender != self._kwin or not self._pid:
            return Message.new_error(msg, "org.angela.Denied", "Only the bound KWin session may publish gaze")
        sample = _SAMPLE.fullmatch(msg.body[0]) if msg.signature == "s" else None
        if sample is None:
            return Message.new_error(msg, "org.angela.Invalid", "Invalid window-relative gaze sample")
        pid, x, y = map(int, sample.groups())
        if pid != self._pid or abs(x) > 32767 or abs(y) > 32767:
            return Message.new_error(msg, "org.angela.Invalid", "Invalid window-relative gaze sample")
        now = monotonic()
        if now - self._last_write >= 0.032:
            self._sequence += 1
            temp = self.directory / "sample.tmp"
            temp.write_text(f"{self._sequence} {x} {y}", encoding="ascii")
            os.replace(temp, self.directory / "sample")
            self._last_write = now
        return Message.new_method_return(msg)
