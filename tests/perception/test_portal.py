"""Simulate user consent and revocation. These tests never request desktop pixels."""
import asyncio
import os
from types import SimpleNamespace

import numpy as np
import pytest

from services.perception.pipewire_reader import HEADER, project
from services.perception.portal import FULL, Reader, ScreenPortal, monitor_name
from dbus_next import MessageType, Variant

from services.perception.portal_dbus import Locked, PortalUnavailable, Remote


class FakePortal:
    def __init__(self, loss):
        self.loss = loss
        self.choice = asyncio.Event()
        self.closed = self.locked = self.deny = False
        self.stream_meta = {}
        self.fds = 0

    async def connect(self):
        pass

    async def unlocked(self):
        if self.locked:
            raise Locked()

    async def select(self, source):
        await self.choice.wait()
        if self.deny:
            raise PermissionError()
        return 42, self.stream_meta

    async def remote_fd(self):
        self.fds += 1
        return os.open(os.devnull, os.O_RDONLY)

    async def close(self):
        self.closed = True


class FakeReader:
    def __init__(self):
        self.opened = self.closed = False
        self.raw = np.arange(24 * 15 * 3, dtype=np.uint8).reshape(15, 24, 3)

    async def start(self, fd, node, region, exclusions):
        os.fstat(fd)
        assert node == 42
        self.opened, self.region, self.exclusions = True, region, exclusions

    async def read(self):
        view, (sw, sh, x, y, w, h) = project(self.raw, self.region, self.exclusions)
        return view, (x / sw, y / sh, w / sw, h / sh)

    async def close(self):
        self.closed = True


def test_grant_redactions_pause_reconsent_and_close():
    async def check():
        remotes, readers, opened, losses = [], [], [], []
        def remote(loss):
            remotes.append(FakePortal(loss))
            return remotes[-1]
        def reader():
            readers.append(FakeReader())
            return readers[-1]
        async def opened_cb(portal):
            await asyncio.sleep(0)
            opened.append(portal.state)
        async def lost(reason):
            await asyncio.sleep(0)
            losses.append(reason)
        p = ScreenPortal(remote_factory=remote, reader_factory=reader, on_revoke=lost, on_open=opened_cb)
        job = asyncio.create_task(p.open("window", region=(0.25, 0., 0.5, 1.), excluded_regions=[(0.25, 0., 0.25, 1.)]))
        await asyncio.sleep(0)
        assert p.state == "requesting" and not remotes[0].fds
        with pytest.raises(PortalUnavailable):
            await p.frame()
        remotes[0].choice.set()
        await job
        assert opened == ["active"] and remotes[0].fds == 1 and not p.display
        frame = await p.frame()
        assert frame.shape == (15, 12, 3) and not frame[:, :6].any()
        np.testing.assert_array_equal(frame[:, 6:], readers[0].raw[:, 12:18])
        await p.pause()
        assert readers[0].closed and remotes[0].closed and p.state == "paused" and losses == ["paused"]
        job = asyncio.create_task(p.open())
        await asyncio.sleep(0)
        assert len(remotes) == 2 and not remotes[-1].fds
        await p.close()
        with pytest.raises(PortalUnavailable):
            await job
        assert remotes[-1].closed and losses[-1] == "off"
    asyncio.run(check())


@pytest.mark.parametrize("reason", ["revoked", "locked"])
def test_lock_or_revoke_invalidates_immediately_even_without_a_frame_poll(reason):
    async def check():
        losses = []
        p = ScreenPortal(remote_factory=FakePortal, reader_factory=FakeReader, on_revoke=losses.append)
        job = asyncio.create_task(p.open())
        await asyncio.sleep(0)
        remote, reader = p._remote, p._reader
        remote.choice.set()
        await job
        remote.loss(reason)
        assert p.state == reason and losses == [reason]
        with pytest.raises(PortalUnavailable):
            await p.frame()
        await p.close()
        assert reader.closed and remote.closed
    asyncio.run(check())


def test_sensitive_apps_and_unknown_window_are_rejected_before_remote_fd():
    async def check():
        p = ScreenPortal(remote_factory=FakePortal, reader_factory=FakeReader)
        with pytest.raises(PermissionError):
            await p.open("monitor", excluded_apps=["org.example.*"])
        for metadata, denied in [({}, True), ({"app_id": "org.EXAMPLE.Secret"}, True), ({"app_id": "org.other.App"}, False)]:
            request = asyncio.create_task(p.open("window", excluded_apps=["org.example.*"]))
            await asyncio.sleep(0)
            remote = p._remote
            remote.stream_meta = metadata
            remote.choice.set()
            if denied:
                with pytest.raises(PermissionError):
                    await request
                assert not remote.fds and remote.closed
            else:
                await request
                assert remote.fds == 1
            await p.close()
    asyncio.run(check())


def test_locked_during_pixel_read_discards_entire_frame_and_clears_session():
    async def check():
        class LockingReader(FakeReader):
            async def read(self):
                result = await super().read()
                remote.locked = True
                return result
        p = ScreenPortal(remote_factory=FakePortal, reader_factory=LockingReader)
        opening = asyncio.create_task(p.open())
        await asyncio.sleep(0)
        remote = p._remote
        remote.choice.set()
        await opening
        with pytest.raises(Locked):
            await p.frame()
        assert p.state == "locked"
        await p.close()
        assert remote.closed
    asyncio.run(check())


def test_monitor_binding_requires_unique_matching_logical_geometry():
    data = {"enabled": True, "name": "DP-2", "pos": {"x": -2048, "y": 0}, "scale": 1.25, "size": {"width": 2560, "height": 1600}}
    props = {"mapping_id": "DP-2", "position": [-2048, 0], "size": [2048, 1280]}
    assert monitor_name(props, [data]) == "DP-2"
    assert monitor_name(props, [data, dict(data, name="DP-3")]) == ""
    assert monitor_name(dict(props, mapping_id="DP-1"), [data]) == ""
    assert monitor_name(dict(props, size=[2560, 1600]), [data]) == ""
    assert monitor_name({"size": [2048, 1280]}, [data]) == ""


def test_downsampling_exclusions_do_not_bleed_across_boundary():
    secret = np.zeros((1080, 1920, 3), np.uint8)
    secret[:, :961] = 255
    projected, _ = project(secret, FULL, [(0., 0., 961 / 1920, 1.)])
    assert projected.shape == (180, 320, 3) and not projected.any()


@pytest.mark.parametrize(("source", "mapping_id", "current_output", "expected", "mapper_calls"), [
    ("window", None, "", "", 0),
    ("monitor", "DP-1", "DP-1", "DP-1", 2),
    ("monitor", "DP-1", "DP-2", "", 2),
    ("monitor", None, "DP-1", "", 1),
])
def test_raw_resize_changes_revision_on_identical_thumbnail(source, mapping_id, current_output, expected, mapper_calls):
    async def run():
        # Feed real binary records into Reader rather than changing the size of
        # a mock image. The normalized region and every thumbnail pixel agree.
        class PipeReader(Reader):
            async def start(self, *_):
                async def drain():
                    pass
                data = asyncio.StreamReader()
                for width, height in ((1920,1080), (1920,1080), (1280,720), (1280,720)):
                    data.feed_data(HEADER.pack(320,180,width,height,0,0,width,height))
                    data.feed_data(bytes(320*180*3))
                self.proc = SimpleNamespace(stdout=data, stdin=SimpleNamespace(write=lambda _:None, drain=drain),
                                            returncode=0, wait=drain)

        calls = []
        async def mapper(meta):
            calls.append(meta)
            return "DP-1" if len(calls) == 1 else current_output

        portal = ScreenPortal(remote_factory=FakePortal, reader_factory=PipeReader, mapper=mapper)
        opening = asyncio.create_task(portal.open(source))
        await asyncio.sleep(0)
        meta = portal._remote.stream_meta
        meta.update(size=[1920,1080], position=[0,0])
        if mapping_id:
            meta["mapping_id"] = mapping_id
        portal._remote.choice.set()
        await opening
        first = await portal.frame()
        assert portal._reader.source_size == (1920,1080) and portal.geometry_revision == 0
        assert np.array_equal(first, await portal.frame()) and portal.geometry_revision == 0
        assert np.array_equal(first, await portal.frame()) and portal.geometry_revision == 1
        assert portal._reader.source_size == (1280,720) and portal.display == expected
        assert np.array_equal(first, await portal.frame()) and portal.geometry_revision == 1
        assert len(calls) == mapper_calls and portal.region == FULL
        await portal.close()
    asyncio.run(run())


def test_request_response_before_method_reply_is_correlated_to_sender_and_handle():
    async def run():
        remote = Remote()
        remote.bus = SimpleNamespace(unique_name=":1.321")
        remote.portal_owner = ":1.75"

        async def call(destination, path, interface, member, signature="", body=()):
            assert member == "Start" and destination == remote.portal_owner
            msg = SimpleNamespace(message_type=MessageType.SIGNAL, sender=":1.77",
                                  interface="org.freedesktop.portal.Request", path=remote.pending,
                                  member="Response", body=[0, {"value": Variant("u", 7)}])
            remote._signal(msg)
            assert not remote.response.done()
            msg.sender = remote.portal_owner
            msg.path += "other"
            remote._signal(msg)
            assert not remote.response.done()
            msg.path = remote.pending
            remote._signal(msg)
            return SimpleNamespace(body=[remote.pending])

        remote._call = call
        assert await remote._request("Start", "osa{sv}", ["/session", ""], {}) == {"value": 7}
        assert remote.pending is None and remote.response is None

    asyncio.run(run())


def test_cancelling_pending_chooser_closes_exact_request():
    async def run():
        remote = Remote()
        remote.bus = SimpleNamespace(unique_name=":1.321")
        remote.portal_owner = ":1.75"
        opened = asyncio.Event()
        closed = []

        async def call(destination, path, interface, member, signature="", body=()):
            if member == "Close":
                closed.append(path)
            else:
                opened.set()
            return SimpleNamespace(body=[remote.pending])

        remote._call = call
        request = asyncio.create_task(remote._request("Start", "osa{sv}", ["/session", ""], {}))
        await opened.wait()
        handle = remote.pending
        request.cancel()
        with pytest.raises(asyncio.CancelledError):
            await request
        assert closed == [handle] and remote.pending is None

    asyncio.run(run())


def test_simultaneous_reconsent_after_pause_only_opens_one_chooser():
    async def run():
        release_notice = asyncio.Event()
        pending_notice = asyncio.Event()

        async def on_revoke(reason):
            if reason == "paused":
                pending_notice.set()
                await release_notice.wait()

        portal = ScreenPortal(on_revoke=on_revoke, remote_factory=FakePortal, reader_factory=FakeReader)
        initial = asyncio.create_task(portal.open())
        await asyncio.sleep(0)
        portal._remote.choice.set()
        await initial
        pause = asyncio.create_task(portal.pause())
        await pending_notice.wait()
        first = asyncio.create_task(portal.open())
        second = asyncio.create_task(portal.open())
        release_notice.set()
        await pause
        while portal.state != "requesting":
            await asyncio.sleep(0)
        portal._remote.choice.set()
        attempts = await asyncio.gather(first, second, return_exceptions=True)
        assert sum(result is portal for result in attempts) == 1
        assert sum(isinstance(result, PortalUnavailable) for result in attempts) == 1
        assert portal.state == "active"
        await portal.close()

    asyncio.run(asyncio.wait_for(run(), timeout=2))
