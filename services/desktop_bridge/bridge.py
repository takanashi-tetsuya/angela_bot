"""Serve fixed walk requests to a single KWin script pinned to one child PID."""
import json
import os
import re
from time import monotonic, time

from .kwin_script import BridgeUnavailable as BridgeUnavailable, KWinScript
from .motion import Rect, Walk


def _resolve_target(target, display, geometry):
    """Translate only a normalized, same-output point and its optional enclosing box."""
    def normalized(value):
        return type(value) in (int, float) and 0 <= value <= 1

    if geometry is None or target["display"] != display or not all(normalized(target[k]) for k in ("x", "y")):
        return None
    x, y = target["x"], target["y"]
    bounds = None
    if "box" in target:
        box = target["box"]
        if not isinstance(box, list) or len(box) != 4 or not all(normalized(v) for v in box):
            return None
        x0, y0, x1, y1 = box
        if not (x0 < x1 and y0 < y1 and x0 <= x <= x1 and y0 <= y <= y1):
            return None
        bounds = (geometry.x + x0 * geometry.w, geometry.y + y0 * geometry.h,
                  geometry.x + x1 * geometry.w, geometry.y + y1 * geometry.h)
    return (geometry.x + x * geometry.w, geometry.y + y * geometry.h), bounds


class KWinBridge(KWinScript):
    script_name = "motion"
    channel_variable = "ANGELA_MOTION_DIR"

    def __init__(self):
        super().__init__()
        self._walk = Walk()
        self._status = "idle"
        self._ticket = ""
        self._presence = None
        self._presence_at = float("-inf")
        self._progress = None
        self._surface = None
        self._masks = {}
        self._approach_output = None

    def observed_surface(self):
        """Read a recent, validated observation of Angela's own toplevel."""
        if self._surface and monotonic() - self._presence_at <= 4:
            return dict(self._surface, masks=self._masks.copy())
        return None

    def _publish(self, value):
        if self._status != value:
            tmp = self.directory / "status.tmp"
            tmp.write_text(value, encoding="ascii")
            os.replace(tmp, self.directory / "status")
            self._status = value

    def _next(self, raw):
        if len(raw) > 8192:
            raise ValueError("Invalid motion observation")
        data = json.loads(raw)
        if (not isinstance(data, dict) or not {"pid", "frame", "area"} <= data.keys() <= {"pid", "frame", "area", "dragging", "output", "masks"}
                or type(data.get("dragging", False)) is not bool
                or type(data["pid"]) is not int or data["pid"] != self._pid):
            raise ValueError("Mismatched window observation")
        frame, area = Rect.parse(data["frame"]), Rect.parse(data["area"])
        output = data.get("output", {})
        display = output.get("name") if isinstance(output, dict) else None
        display_rect = None
        masks = {}
        entries = data.get("masks", [])
        if not isinstance(entries, list) or len(entries) > 32:
            raise ValueError("Invalid output intersections")
        for entry in entries:
            if not isinstance(entry, list) or len(entry) != 5:
                raise ValueError("Invalid output intersection")
            name, *bounds = entry
            if (not isinstance(name, str) or not 0 < len(name) <= 100 or not name.isprintable() or name == display
                    or name in masks or any(type(v) not in (int, float) or not 0 <= v <= 1 for v in bounds)
                    or bounds[0] >= bounds[2] or bounds[1] >= bounds[3]):
                raise ValueError("Invalid output intersection")
            masks[name] = tuple(bounds)
        self._masks = masks
        if isinstance(display, str) and 0 < len(display) <= 100 and display.isprintable():
            display_rect = Rect.parse(output.get("geometry"))
            surface = {"display": display, "x": (frame.x - display_rect.x) / display_rect.w,
                       "y": (frame.y - display_rect.y) / display_rect.h,
                       "width": frame.w / display_rect.w, "height": frame.h / display_rect.h}
            if self._surface != surface:
                tmp = self.directory / "surface.tmp"
                tmp.write_text(json.dumps(surface), encoding="utf-8")
                os.replace(tmp, self.directory / "surface")
                self._surface = surface
        elif self._surface is not None:
            (self.directory / "surface").unlink(missing_ok=True)
            self._surface = None
        now = monotonic()
        presence = "dragging" if data.get("dragging") else "ready"
        if self._presence != presence or now - self._presence_at > 1:
            tmp = self.directory / "presence.tmp"
            tmp.write_text(presence, encoding="ascii")
            os.replace(tmp, self.directory / "presence")
            self._presence, self._presence_at = presence, now
        cancel = self.directory / "cancel"
        request = self.directory / "walk"
        approach = self.directory / "approach"
        if self._walk.goal is not None and self._walk.planar and self._approach_output != (display, display_rect):
            self._walk.stop()
        if cancel.exists() or presence == "dragging":
            cancel.unlink(missing_ok=True)
            request.unlink(missing_ok=True)
            approach.unlink(missing_ok=True)
            self._walk.stop()
        elif approach.exists():
            st = approach.stat()
            raw_target = approach.read_bytes() if 0 <= time() - st.st_mtime <= 2 and st.st_size <= 512 else b"{}"
            approach.unlink(missing_ok=True)
            target = json.loads(raw_target)
            required = {"ticket", "display", "x", "y"}
            if (isinstance(target, dict) and required <= target.keys() <= required | {"box"}
                    and type(target["ticket"]) is int and 0 < target["ticket"] < 10**18):
                self._ticket = str(target["ticket"])
                self._approach_output = (display, display_rect)
                resolved = _resolve_target(target, display, display_rect)
                if resolved is None or not display_rect.contains(area) or not self._walk.begin(frame, area, now, *resolved):
                    self._walk.stop("unavailable")
        elif request.exists():
            # The client can request only one literal action. It never supplies screen coordinates.
            st = request.stat()
            fresh = 0 <= time() - st.st_mtime <= 2
            contents = request.read_bytes() if fresh and 4 <= st.st_size <= 25 else b""
            valid = re.fullmatch(rb"walk(?: ([0-9]{1,18}))?", contents)
            request.unlink(missing_ok=True)
            if valid:
                self._ticket = (valid[1] or b"").decode("ascii")
                if not self._walk.begin(frame, area, now):
                    self._walk.stop("unavailable")
        x = self._walk.advance(frame, area, now)
        if x is not None and self._walk.planar and not area.contains(frame):
            # KWin accepts this narrow instruction only while recovering inward.
            x = {"reentry":x}
        status = "walking" if self._walk.confirmed else self._walk.outcome
        if self._ticket:
            progress = (self._ticket, self._walk.dx, self._walk.dy, self._walk.elapsed)
            if status in {"walking", "completed"} and progress != self._progress:
                tmp = self.directory / "progress.tmp"
                tmp.write_text(f"{self._ticket} {self._walk.dx:.6f} {self._walk.dy:.6f} {self._walk.elapsed:.6f}", encoding="ascii")
                os.replace(tmp, self.directory / "progress")
                self._progress = progress
            if status in {"completed", "already_near"} and self._walk.clears_box is not None:
                status += "_box" if self._walk.clears_box else "_point"
            self._publish(f"{self._ticket} {status}")
        else:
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
