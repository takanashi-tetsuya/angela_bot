"""Lifetime of a single bundled KWin script bound to the launched Godot process."""
import asyncio
from contextlib import suppress
from importlib.resources import files
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory


class BridgeUnavailable(RuntimeError):
    """The compositor could not provide the requested desktop integration."""


class KWinScript:
    script_name: str
    channel_variable: str | None = None

    def __init__(self):
        self.bus = None
        self._work = None
        self._script = None
        self._pid = None
        self._kwin = None

    @property
    def environment(self):
        return {self.channel_variable: str(self.directory)} if self.channel_variable else {}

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
            self._work = TemporaryDirectory(prefix=f"angela-{self.script_name}-", dir=os.getenv("XDG_RUNTIME_DIR"))
            self.directory = Path(self._work.name)
            if self.channel_variable:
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
        name = f"angela-{self.script_name}-" + self.bus.unique_name.removeprefix(":").replace(".", "-")
        try:
            template = files(__package__).joinpath("kwin", f"{self.script_name}.js").read_text(encoding="utf-8")
            source = template.replace("__GODOT_PID__", str(pid)).replace("__BRIDGE_ADDRESS__", json.dumps(self.bus.unique_name))
            path = self.directory / f"{self.script_name}.js"
            path.write_text(source, encoding="utf-8")
            index, = await self._call(self._kwin, "/Scripting", "org.kde.kwin.Scripting",
                                      "loadScript", "ss", [str(path), name])
            if index < 0:
                raise BridgeUnavailable(f"KWin refused to load Angela's {self.script_name} script")
            self._script = name
            await self._call(self._kwin, f"/Scripting/Script{index}", "org.kde.kwin.Script", "run")
        except (EOFError, OSError, TimeoutError) as error:
            raise BridgeUnavailable("Could not start Angela's KWin script") from error

    async def __aexit__(self, *_):
        if self.bus is not None:
            if self._script is not None:
                with suppress(BridgeUnavailable, EOFError, OSError, TimeoutError):
                    await self._call(self._kwin, "/Scripting", "org.kde.kwin.Scripting",
                                     "unloadScript", "s", [self._script])
            self.bus.disconnect()
        if self._work is not None:
            self._work.cleanup()


class KeepAbove(KWinScript):
    """Set the stacking layer of the launched pet inside KWin."""
    script_name = "keep_above"
