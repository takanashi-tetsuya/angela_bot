"""The three KWin scripts Angela uses, and the files they share with Godot."""
from __future__ import annotations

import json
import re
from time import monotonic, time

from .motion import Rect, Walk
from .script import KWinScript, publish

_WALK_REQUEST = re.compile(rb"walk(?: ([0-9]{1,18}))?")
_GAZE_SAMPLE = re.compile(r"(\d{1,10}) (-?\d{1,5}) (-?\d{1,5})", re.ASCII)


class KeepAbove(KWinScript):
    script_name = "keep_above"


class MotionBridge(KWinScript):
    """Files in the channel directory (all written atomically):

    Godot writes ``walk`` ("walk TICKET") or ``cancel``. The bridge writes ``presence``
    ("ready" or "dragging", refreshed every second), ``status`` ("TICKET walking|completed|
    already_near|interrupted|unavailable") and ``progress`` ("TICKET DX 0 SECONDS").
    """

    script_name = "motion"
    channel_variable = "ANGELA_MOTION_DIR"
    callback = ("/Motion", "org.angela.DesktopMotion", "Step")

    def __init__(self) -> None:
        super().__init__()
        self.walk = Walk()
        self._ticket = ""
        self._status = ""
        self._presence: str | None = None
        self._presence_at = float("-inf")
        self._progress: tuple | None = None

    def rejected(self) -> str:
        self.walk.stop()
        return ""

    def receive(self, text: str) -> str:
        return self.step(text, monotonic(), time())

    def step(self, text: str, now: float, wall: float) -> str:
        """One observation from KWin: {pid, frame, area, dragging}. Returns the next x or ""."""
        assert self.directory is not None
        if len(text) > 4096:
            raise ValueError("observation too large")
        data = json.loads(text)
        if (not isinstance(data, dict) or not {"pid", "frame", "area"} <= data.keys() <= {"pid", "frame", "area", "dragging"}
                or data["pid"] != self.pid or type(data.get("dragging", False)) is not bool):
            raise ValueError("observation for another window")
        frame, area = Rect.parse(data["frame"]), Rect.parse(data["area"])
        presence = "dragging" if data.get("dragging") else "ready"
        if presence != self._presence or now - self._presence_at > 1:
            publish(self.directory, "presence", presence)
            self._presence, self._presence_at = presence, now
        request, cancel = self.directory / "walk", self.directory / "cancel"
        if cancel.exists() or presence == "dragging":
            cancel.unlink(missing_ok=True)
            request.unlink(missing_ok=True)
            self.walk.stop()
        elif request.exists():
            # Godot can ask for a walk, never for a place: the bridge picks every coordinate.
            info = request.stat()
            fresh = 0 <= wall - info.st_mtime <= 2 and info.st_size <= 25
            match = _WALK_REQUEST.fullmatch(request.read_bytes()) if fresh else None
            request.unlink(missing_ok=True)
            if match:
                self._ticket = (match[1] or b"").decode("ascii")
                if not self.walk.begin(frame, area, now):
                    self.walk.stop("unavailable")
        x = self.walk.advance(frame, area, now)
        status = "walking" if self.walk.confirmed else self.walk.outcome
        if self._ticket:
            progress = (self._ticket, self.walk.dx, self.walk.elapsed)
            if status in ("walking", "completed") and progress != self._progress:
                publish(self.directory, "progress", f"{self._ticket} {self.walk.dx:.6f} 0 {self.walk.elapsed:.6f}")
                self._progress = progress
            self._set_status(f"{self._ticket} {status}")
        return "" if x is None else json.dumps(x)

    def _set_status(self, value: str) -> None:
        if value != self._status:
            assert self.directory is not None
            publish(self.directory, "status", value)
            self._status = value


class GazeBridge(KWinScript):
    """Writes ``sample`` ("SEQUENCE X Y", pointer position relative to the window in 1/256ths)."""

    script_name = "gaze"
    channel_variable = "ANGELA_GAZE_DIR"
    callback = ("/Gaze", "org.angela.DesktopGaze", "Observe")

    def __init__(self) -> None:
        super().__init__()
        self._sequence = 0
        self._written_at = float("-inf")

    def rejected(self) -> None:
        return None

    def receive(self, text: str) -> None:
        sample = _GAZE_SAMPLE.fullmatch(text)
        if sample is None:
            raise ValueError("invalid gaze sample")
        pid, x, y = map(int, sample.groups())
        if pid != self.pid or abs(x) > 32767 or abs(y) > 32767:
            raise ValueError("invalid gaze sample")
        now = monotonic()
        if now - self._written_at >= 0.032:
            assert self.directory is not None
            self._sequence += 1
            publish(self.directory, "sample", f"{self._sequence} {x} {y}")
            self._written_at = now
        return None
