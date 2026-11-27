"""XDG ScreenCast portal requests on one private bus connection, with revocation."""
import asyncio
from contextlib import suppress
import os
from uuid import uuid4

from dbus_next import Message, MessageType, Variant
from dbus_next.aio import MessageBus


SERVICE = "org.freedesktop.portal.Desktop"
ROOT = "/org/freedesktop/portal/desktop"
CAST = "org.freedesktop.portal.ScreenCast"
LOCK = "org.freedesktop.ScreenSaver"
LOCK_PATH = "/org/freedesktop/ScreenSaver"
DBUS = "org.freedesktop.DBus"


class PortalUnavailable(RuntimeError):
    pass


class Locked(PortalUnavailable):
    pass


class Remote:
    def __init__(self, loss=None):
        self.bus = None
        self.loss = loss
        self.portal_owner = self.lock_owner = ""
        self.session = self.pending = None
        self.response = None
        self.disconnected = None

    async def _call(self, destination, path, interface, member, signature="", body=()):
        msg = Message(destination=destination, path=path, interface=interface, member=member,
                      signature=signature, body=list(body))
        async with asyncio.timeout(4):
            result = await self.bus.call(msg)
        if not result or result.message_type != MessageType.METHOD_RETURN:
            raise PortalUnavailable(f"{interface}.{member} unavailable")
        return result

    async def _dbus(self, method, arg):
        return await self._call(DBUS, "/org/freedesktop/DBus", DBUS, method, "s", [arg])

    async def connect(self):
        self.bus = MessageBus(negotiate_unix_fd=True)
        async with asyncio.timeout(4):
            await self.bus.connect()
        # The properties call can activate the portal. It neither opens a session nor reads pixels.
        raw = await self._call(SERVICE, ROOT, "org.freedesktop.DBus.Properties", "GetAll", "s", [CAST])
        self.properties = {k: v.value for k, v in raw.body[0].items()}
        self.portal_owner = (await self._dbus("GetNameOwner", SERVICE)).body[0]
        self.lock_owner = (await self._dbus("GetNameOwner", LOCK)).body[0]
        if raw.sender != self.portal_owner:
            raise PortalUnavailable("Portal changed during initialization")
        self.bus.add_message_handler(self._signal)
        for rule in (f"sender='{self.portal_owner}', type='signal', interface='org.freedesktop.portal.Request'",
                     f"sender='{self.portal_owner}', type='signal', interface='org.freedesktop.portal.Session'",
                     f"sender='{self.lock_owner}', type='signal', interface='{LOCK}', member='ActiveChanged'",
                     f"sender='{self.lock_owner}', type='signal', interface='org.kde.screensaver', member='AboutToLock'",
                     f"sender='{DBUS}', type='signal', member='NameOwnerChanged', arg0='{SERVICE}'",
                     f"sender='{DBUS}', type='signal', member='NameOwnerChanged', arg0='{LOCK}'"):
            await self._dbus("AddMatch", rule)
        # Pin both owners after subscribing. No owner change may fall in the
        # gap between resolving the service name and receiving its signals.
        for service, expected in ((SERVICE, self.portal_owner), (LOCK, self.lock_owner)):
            if (await self._dbus("GetNameOwner", service)).body != [expected]:
                raise PortalUnavailable("Desktop services changed during initialization")

        async def watch():
            try:
                await self.bus.wait_for_disconnect()
            except (EOFError, OSError):
                pass
            if self.loss:
                self.loss("revoked")
        self.disconnected = asyncio.create_task(watch())

    async def unlocked(self):
        reply = await self._call(self.lock_owner, LOCK_PATH, LOCK, "GetActive")
        if reply.body != [False] or reply.signature != "b":
            raise Locked("KDE desktop is locked")
        return True

    def _signal(self, msg):
        if msg.message_type != MessageType.SIGNAL:
            return
        if self.loss:
            if msg.sender == self.lock_owner and ((msg.interface == LOCK and msg.member == "ActiveChanged"
                                                  and msg.body == [True]) or
                                                 (msg.interface == "org.kde.screensaver" and msg.member == "AboutToLock")):
                self.loss("locked")
            if msg.sender == DBUS and msg.member == "NameOwnerChanged" and len(msg.body) == 3:
                if msg.body[0] in (SERVICE, LOCK) and msg.body[1]:
                    self.loss("revoked")
            if (msg.sender == self.portal_owner and msg.interface == "org.freedesktop.portal.Session"
                    and msg.path == self.session and msg.member == "Closed"):
                self.loss("revoked")
        if (msg.sender == self.portal_owner and msg.path == self.pending and msg.interface == "org.freedesktop.portal.Request"
                and msg.member == "Response" and self.response is not None and not self.response.done()):
            self.response.set_result(msg.body)

    async def _request(self, method, signature, args, options):
        token = "angela" + uuid4().hex
        sender = self.bus.unique_name[1:].replace(".", "_")
        self.pending = f"{ROOT}/request/{sender}/{token}"
        self.response = asyncio.get_running_loop().create_future()
        opts = {**options, "handle_token": Variant("s", token)}
        finished = False
        try:
            reply = await self._call(self.portal_owner, ROOT, CAST, method, signature, [*args, opts])
            if reply.body != [self.pending]:
                raise PortalUnavailable("Unexpected portal request handle")
            async with asyncio.timeout(120):
                code, result = await self.response
            finished = True
            if code == 1:
                raise PermissionError("Screen sharing was declined")
            if code != 0:
                raise PortalUnavailable("The portal did not authorize screen sharing")
            return {k: v.value for k, v in result.items()}
        finally:
            if not finished and self.bus:
                with suppress(Exception):
                    await self._call(self.portal_owner, self.pending, "org.freedesktop.portal.Request", "Close")
            self.pending = self.response = None

    async def select(self, source):
        source_type = {"monitor": 1, "window": 2}[source]
        if self.properties.get("version", 0) < 3 or not self.properties.get("AvailableSourceTypes", 0) & source_type:
            raise PortalUnavailable("Unsupported source")
        sender = self.bus.unique_name[1:].replace(".", "_")
        token = "angela" + uuid4().hex
        self.session = f"{ROOT}/session/{sender}/{token}"
        result = await self._request("CreateSession", "a{sv}", [], {"session_handle_token": Variant("s", token)})
        if result.get("session_handle") != self.session:
            raise PortalUnavailable("Unexpected portal session handle")
        opts = {"types": Variant("u", source_type), "multiple": Variant("b", False)}
        if self.properties.get("AvailableCursorModes", 0) & 1:
            opts["cursor_mode"] = Variant("u", 1)
        if self.properties["version"] >= 4:
            opts["persist_mode"] = Variant("u", 0)
        await self._request("SelectSources", "oa{sv}", [self.session], opts)
        selected = await self._request("Start", "osa{sv}", [self.session, ""], {})
        streams = selected.get("streams")
        if not streams or len(streams) != 1:
            raise PortalUnavailable("Expected one user-selected source")
        node, metadata = streams[0]
        props = {k: v.value for k, v in metadata.items()}
        if props.get("source_type") != source_type or type(node) is not int or not 0 < node < 2**32 - 1:
            raise PortalUnavailable("Unexpected source type or PipeWire node")
        return node, props

    async def remote_fd(self):
        reply = await self._call(self.portal_owner, ROOT, CAST, "OpenPipeWireRemote", "oa{sv}", [self.session, {}])
        if reply.signature == "h" and reply.body == [0] and len(reply.unix_fds) == 1:
            return reply.unix_fds[0]
        for fd in reply.unix_fds:
            os.close(fd)
        raise PortalUnavailable("Expected one restricted PipeWire remote")

    async def close(self):
        self.loss = None
        if self.bus is not None:
            if self.disconnected:
                self.disconnected.cancel()
                await asyncio.gather(self.disconnected, return_exceptions=True)
            if self.session and self.bus.connected:
                with suppress(Exception):
                    await self._call(self.portal_owner, self.session, "org.freedesktop.portal.Session", "Close")
            with suppress(OSError, RuntimeError):
                self.bus.disconnect()
            self.bus = self.session = None
