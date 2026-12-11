"""The lifetime of one bundled KWin script bound to the launched Godot process."""
from __future__ import annotations

import asyncio
import json
import os
from contextlib import suppress
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any


class BridgeUnavailable(RuntimeError):
    """The compositor could not provide this desktop integration."""


class KWinScript:
    script_name: str
    # Environment variable that tells Godot where this bridge's files live, if it has any.
    channel_variable: str | None = None
    # D-Bus object path and interface KWin calls back on, if any.
    callback: tuple[str, str, str] | None = None

    def __init__(self) -> None:
        self.bus: Any = None
        self.directory: Path | None = None
        self._work: TemporaryDirectory | None = None
        self._script: str | None = None
        self._kwin: str | None = None
        self.pid: int | None = None

    @property
    def environment(self) -> dict[str, str]:
        return {self.channel_variable: str(self.directory)} if self.channel_variable else {}

    async def _call(self, destination: str, path: str, interface: str, member: str,
                    signature: str = "", body: list | None = None) -> list:
        from dbus_next import Message, MessageType

        message = Message(destination=destination, path=path, interface=interface, member=member,
                          signature=signature, body=body or [])
        result = await asyncio.wait_for(self.bus.call(message), timeout=4)
        if result.message_type == MessageType.ERROR:
            raise BridgeUnavailable(f"KWin refused {member}: {result.error_name}")
        return result.body

    async def __aenter__(self) -> KWinScript:
        if not os.environ.get("WAYLAND_DISPLAY") or not os.environ.get("DBUS_SESSION_BUS_ADDRESS"):
            raise BridgeUnavailable("needs a Wayland session with a user D-Bus")
        try:
            from dbus_next.aio import MessageBus
            from dbus_next.errors import AuthError
        except ImportError as exc:
            raise BridgeUnavailable("needs the dbus-next package (pip install 'angela[desktop]')") from exc
        try:
            self.bus = await asyncio.wait_for(MessageBus().connect(), timeout=4)
            (self._kwin,) = await self._call("org.freedesktop.DBus", "/org/freedesktop/DBus",
                                             "org.freedesktop.DBus", "GetNameOwner", "s", ["org.kde.KWin"])
            self._work = TemporaryDirectory(prefix=f"angela-{self.script_name}-", dir=os.getenv("XDG_RUNTIME_DIR"))
            self.directory = Path(self._work.name)
            if self.callback is not None:
                self.bus.add_message_handler(self._on_message)
            return self
        except (AuthError, EOFError, OSError, ValueError, TimeoutError) as exc:
            await self.__aexit__(None, None, None)
            raise BridgeUnavailable("could not reach KWin on the session bus") from exc
        except BaseException:
            await self.__aexit__(None, None, None)
            raise

    async def bind_process(self, pid: int) -> None:
        """Load the script for the newly started Godot child."""
        if type(pid) is not int or pid <= 0 or self.pid is not None:
            raise ValueError("expected exactly one Godot process")
        self.pid = pid
        # A per-connection script name keeps two running desktops apart.
        name = f"angela-{self.script_name}-" + self.bus.unique_name.removeprefix(":").replace(".", "-")
        template = Path(__file__).with_name(f"{self.script_name}.js").read_text(encoding="utf-8")
        source = template.replace("__GODOT_PID__", str(pid)).replace("__BRIDGE_ADDRESS__",
                                                                      json.dumps(self.bus.unique_name))
        assert self.directory is not None
        path = self.directory / f"{self.script_name}.js"
        path.write_text(source, encoding="utf-8")
        try:
            (index,) = await self._call(self._kwin, "/Scripting", "org.kde.kwin.Scripting",
                                        "loadScript", "ss", [str(path), name])
            if index < 0:
                raise BridgeUnavailable(f"KWin refused to load the {self.script_name} script")
            self._script = name
            await self._call(self._kwin, f"/Scripting/Script{index}", "org.kde.kwin.Script", "run")
        except (EOFError, OSError, TimeoutError) as exc:
            raise BridgeUnavailable(f"could not start the {self.script_name} script") from exc

    def _on_message(self, message: Any) -> Any:
        from dbus_next import Message, MessageType

        assert self.callback is not None
        path, interface, member = self.callback
        if (message.message_type != MessageType.METHOD_CALL or message.path != path
                or message.interface != interface or message.member != member):
            return None
        if message.sender != self._kwin or self.pid is None:
            return Message.new_error(message, "org.angela.Denied", "only the bound KWin script may call")
        if message.signature != "s":
            return Message.new_error(message, "org.angela.Invalid", "expected one string")
        try:
            answer = self.receive(message.body[0])
        except (TypeError, ValueError, OSError, RecursionError):
            answer = self.rejected()
        return Message.new_method_return(message, "s", [answer]) if answer is not None \
            else Message.new_method_return(message)

    def receive(self, text: str) -> str | None:
        """Handle one callback from the KWin script; return the reply string, if any."""
        raise NotImplementedError

    def rejected(self) -> str | None:
        return ""

    async def __aexit__(self, *_: object) -> None:
        if self.bus is not None:
            if self._script is not None:
                with suppress(BridgeUnavailable, EOFError, OSError, TimeoutError):
                    await self._call(self._kwin, "/Scripting", "org.kde.kwin.Scripting",
                                     "unloadScript", "s", [self._script])
            self.bus.disconnect()
            self.bus = None
        if self._work is not None:
            self._work.cleanup()
            self._work = None


def publish(directory: Path, name: str, value: str) -> None:
    """Replace a small file atomically so Godot never reads half of it."""
    staging = directory / f"{name}.tmp"
    staging.write_text(value, encoding="utf-8")
    os.replace(staging, directory / name)
