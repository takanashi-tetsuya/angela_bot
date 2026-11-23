"""Serve fixed walk requests to a single KWin script pinned to one child PID."""
import asyncio
from contextlib import suppress
from importlib.resources import files
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic, time

from .motion import Rect, Walk


class BridgeUnavailable(RuntimeError):
    """Desktop remains usable when KWin movement is unavailable."""


class KWinBridge:
    def __init__(self):
        self.bus = None
        self._work = None
        self._script = None
        self._pid = None
        self._kwin = None
        self._walk = Walk()
        self._status = "idle"

    @property
    def environment(self):
        return {"ANGELA_MOTION_DIR": str(self.directory)}

    async def _call(self, destination, path, interface, member, signature="", body=None):
        from dbus_next import Message, MessageType
        message = Message(destination=destination, path=path, interface=interface,
                          member=member, signature=signature, body=body or [])
        result = await asyncio.wait_for(self.bus.call(message), timeout=4)
        if result.message_type == MessageType.ERROR:
            raise BridgeUnavailable(f"KWin integration failed at {member}: {result.error_name}")
        return result.body

    async def __aenter__(self):
        if not os.environ.get("WAYLAND_DISPLAY") or not os.environ.get("DBUS_SESSION_BUS_ADDRESS"):
            raise BridgeUnavailable("A native Wayland session with a user D-Bus is required")
        try:
            from dbus_next.aio import MessageBus
            from dbus_next.errors import AuthError
        except ImportError as error:
            raise BridgeUnavailable("The KWin bridge requires dbus-next") from error
        try:
            self.bus = await asyncio.wait_for(MessageBus().connect(), timeout=4)
            self._kwin, = await self._call("org.freedesktop.DBus", "/org/freedesktop/DBus",
                                          "org.freedesktop.DBus", "GetNameOwner", "s", ["org.kde.KWin"])
            self._work = TemporaryDirectory(prefix="angela-motion-")
            self.directory = Path(self._work.name)
            self.bus.add_message_handler(self._message)
            return self
        except (AuthError, EOFError, OSError, ValueError, TimeoutError) as error:
            await self.__aexit__(None, None, None)
            raise BridgeUnavailable("Could not connect to KWin on the session bus") from error
        except BaseException:
            await self.__aexit__(None, None, None)
            raise

    async def bind_process(self, pid):
        """Called by the launcher with the newly spawned Godot child's PID."""
        if type(pid) is not int or pid <= 0 or self._pid is not None:
            raise ValueError("Expected exactly one Godot child process")
        self._pid = pid
        # A unique bus connection and script ID keep simultaneous desktop pets isolated.
        name = "angela-motion-" + self.bus.unique_name.removeprefix(":").replace(".", "-")
        try:
            template = files(__package__).joinpath("kwin/motion.js").read_text(encoding="utf-8")
            source = template.replace("__GODOT_PID__", str(pid)).replace("__BRIDGE_ADDRESS__", json.dumps(self.bus.unique_name))
            path = self.directory / "motion.js"
            path.write_text(source, encoding="utf-8")
            index, = await self._call(self._kwin, "/Scripting", "org.kde.kwin.Scripting",
                                      "loadScript", "ss", [str(path), name])
            if index < 0:
                raise BridgeUnavailable("KWin refused to load Angela's movement script")
            self._script = name
            await self._call(self._kwin, f"/Scripting/Script{index}", "org.kde.kwin.Script", "run")
        except (EOFError, OSError, TimeoutError) as error:
            raise BridgeUnavailable("Could not start Angela's KWin script") from error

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

    async def __aexit__(self, *_):
        if self.bus is not None:
            if self._script is not None:
                with suppress(BridgeUnavailable, EOFError, OSError, TimeoutError):
                    await self._call(self._kwin, "/Scripting", "org.kde.kwin.Scripting",
                                     "unloadScript", "s", [self._script])
            self.bus.disconnect()
        if self._work is not None:
            self._work.cleanup()
