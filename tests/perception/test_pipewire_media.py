"""Actual native media path using a private PipeWire graph containing only a color generator."""
import asyncio
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import time

import pytest


async def _share_synthetic_source(root, node):
    """Serve the portal wire protocol on the private bus, including SCM_RIGHTS."""
    from dbus_next import Message, MessageType, Variant
    from dbus_next.aio import MessageBus
    from services.perception.portal import ScreenPortal
    from services.perception.portal_dbus import CAST, LOCK, LOCK_PATH, ROOT, SERVICE

    bus = await MessageBus(negotiate_unix_fd=True).connect()
    chooser, granted = asyncio.Event(), asyncio.Event()
    locked = False
    order, remotes = [], []

    def dispatch(msg):
        if msg.message_type != MessageType.METHOD_CALL:
            return
        if msg.interface == "org.freedesktop.DBus.Properties" and msg.member == "GetAll":
            return Message.new_method_return(msg, "a{sv}", [{
                "version": Variant("u", 5), "AvailableSourceTypes": Variant("u", 2)
            }])
        if msg.interface == LOCK and msg.member == "GetActive":
            return Message.new_method_return(msg, "b", [locked])
        if msg.interface == "org.freedesktop.portal.Session" and msg.member == "Close":
            order.append("Close")
            return Message.new_method_return(msg)
        if msg.interface != CAST:
            return
        order.append(msg.member)
        if msg.member == "OpenPipeWireRemote":
            assert granted.is_set()
            restricted = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            remotes.append(restricted)
            restricted.connect(str(root / "pipewire-0"))
            return Message.new_method_return(msg, "h", [0], [restricted.fileno()])
        options = msg.body[-1]
        client = msg.sender[1:].replace(".", "_")
        request = f"{ROOT}/request/{client}/{options['handle_token'].value}"
        values = {}
        if msg.member == "CreateSession":
            session = f"{ROOT}/session/{client}/{options['session_handle_token'].value}"
            values["session_handle"] = Variant("o", session)
        if msg.member == "SelectSources":
            assert options["types"].value == 2 and not options["multiple"].value
            assert options["persist_mode"].value == 0
        if msg.member == "Start":
            chooser.set()
            values["streams"] = Variant("a(ua{sv})", [[node, {"source_type": Variant("u", 2)}]])
        response = Message.new_signal(request, "org.freedesktop.portal.Request", "Response", "ua{sv}", [0, values])
        if msg.member == "Start":
            async def consent():
                await granted.wait()
                await bus.send(response)
            asyncio.create_task(consent())
        else:
            bus.send(response)
        return Message.new_method_return(msg, "o", [request])

    bus.add_message_handler(dispatch)
    await bus.request_name(SERVICE)
    await bus.request_name(LOCK)
    revoked = asyncio.Event()
    portal = ScreenPortal(on_revoke=lambda reason: revoked.set())
    try:
        opening = asyncio.create_task(portal.open("window", excluded_regions=[(0., 0., .5, 1.)]))
        async with asyncio.timeout(10):
            await chooser.wait()
        assert not remotes and portal.state == "requesting"
        granted.set()
        await opening
        assert order == ["CreateSession", "SelectSources", "Start", "OpenPipeWireRemote"]
        async with asyncio.timeout(12):
            while True:
                try:
                    image = await portal.frame()
                    break
                except TimeoutError:
                    continue
        assert image.shape == (48, 64, 3) and portal.region == (0., 0., 1., 1.)
        assert not image[:, :32].any()
        assert image[:, 32:, 0].min() > 230 and image[:, 32:, 1:].max() < 20
        locked = True
        await bus.send(Message.new_signal(LOCK_PATH, LOCK, "ActiveChanged", "b", [True]))
        async with asyncio.timeout(3):
            await revoked.wait()
        assert portal.state == "locked"
    finally:
        await portal.close()
        for restricted in remotes:
            restricted.close()
        bus.disconnect()
    assert order[-1] == "Close"


def _private_pipewire(root):
    if Path(os.environ["XDG_RUNTIME_DIR"]) != root or Path(os.environ["HOME"]) != root or "DISPLAY" in os.environ:
        raise RuntimeError("Requires a fresh socket namespace with no desktop")
    producer_code = """
import gi
gi.require_version("Gst","1.0")
from gi.repository import Gst,GLib
Gst.init(None)
pipe = Gst.parse_launch("videotestsrc pattern=red is-live=true ! video/x-raw,format=RGB,width=64,height=48,framerate=4/1 ! pipewiresink name=out mode=provide")
props=Gst.Structure.new_empty("properties")
props.set_value("media.class","Video/Source")
props.set_value("node.name","angela-synthetic-red")
pipe.get_by_name("out").set_property("stream-properties",props)
pipe.set_state(Gst.State.PLAYING)
GLib.MainLoop().run()
"""
    children = []

    def start(*cmd):
        children.append(subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))

    def until(fn, maximum=8):
        end = time.monotonic() + maximum
        while time.monotonic() < end:
            result = fn()
            if result:
                return result
            if any(child.poll() is not None for child in children):
                raise RuntimeError("A private media fixture stopped")
            time.sleep(0.08)
        raise RuntimeError("Private media fixture was not ready")

    try:
        start("pipewire", "-c", "pipewire.conf")
        until(lambda: (root / "pipewire-0").is_socket())
        # The policy-only profile links streams and never enumerates physical camera/audio hardware.
        start("wireplumber", "--profile", "policy")
        start("/usr/bin/python3", "-I", "-c", producer_code)

        def find_generator():
            result = subprocess.run(["pw-dump"], capture_output=True, timeout=3)
            if result.returncode:
                return
            return next((n["id"] for n in json.loads(result.stdout) if n["type"].endswith(":Node")
                         and n["info"]["props"].get("node.name") == "angela-synthetic-red"), None)
        node = until(find_generator)
        asyncio.run(_share_synthetic_source(root, node))
    finally:
        for child in reversed(children):
            if child.poll() is None:
                child.terminate()
            try:
                child.wait(timeout=2)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()


@pytest.mark.skipif(not all(shutil.which(x) for x in ("pipewire", "wireplumber", "pw-dump", "dbus-run-session")),
                    reason="Requires the KDE Linux media stack")
def test_synthetic_pipewire_fd_to_redacted_rgb():
    with tempfile.TemporaryDirectory(prefix="angela-private-pw-") as tmp:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
            try:
                probe.bind(tmp + "/can-bind")
            except PermissionError:
                pytest.skip("Sandbox disables the private Unix sockets needed by PipeWire")
        env = {"PATH": os.defpath, "HOME": tmp, "XDG_RUNTIME_DIR": tmp, "PIPEWIRE_RUNTIME_DIR": tmp,
               "XDG_CACHE_HOME": tmp + "/cache", "XDG_CONFIG_HOME": tmp + "/config", "XDG_STATE_HOME": tmp + "/state",
               "LANG": "C.UTF-8"}
        cmd = ["dbus-run-session", "--", sys.executable, __file__, tmp]
        result = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=45)
        assert result.returncode == 0, result.stderr


if __name__ == "__main__":
    _private_pipewire(Path(sys.argv[1]))
