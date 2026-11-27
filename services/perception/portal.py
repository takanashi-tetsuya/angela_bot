"""Opt-in, nonpersistent KDE Wayland screen sharing. No ambient desktop capture."""
from __future__ import annotations

import asyncio
from contextlib import suppress
import inspect
from fnmatch import fnmatchcase
import json
import os
from pathlib import Path
import re

import numpy as np

from .pipewire_reader import HEADER, rectangle
from .portal_dbus import Locked, PortalUnavailable, Remote


FULL = (0.0, 0.0, 1.0, 1.0)
_CONNECTOR = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z")


def monitor_name(meta, outputs):
    """Bind only an unambiguous portal monitor to a current KScreen connector."""
    position, size = meta.get("position"), meta.get("size")
    if not isinstance(position, (list, tuple)) or not isinstance(size, (list, tuple)) or len(position) != 2 or len(size) != 2:
        return ""
    matches = []
    for output in outputs:
        try:
            if output["enabled"] is not True or not _CONNECTOR.fullmatch(output["name"]):
                continue
            pos = output["pos"]
            if [pos["x"], pos["y"]] != list(position):
                continue
            dims = output["size"]
            screen = (dims["width"], dims["height"])
            scale = float(output.get("scale", 1))
            if not 0.2 <= scale <= 8:
                continue
            logical = [int(n / scale + 0.5) for n in screen]
            if logical == list(size):
                matches.append(output["name"])
        except (KeyError, TypeError, ValueError):
            continue
    if len(matches) != 1 or meta.get("mapping_id", matches[0]) != matches[0]:
        return ""
    return matches[0]


async def display_for(meta):
    executable = "/usr/bin/kscreen-doctor"
    if not Path(executable).is_file():
        return ""
    child = await asyncio.create_subprocess_exec(executable, "-j", stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    try:
        async with asyncio.timeout(2):
            body, _ = await child.communicate()
        if child.returncode or len(body) > 1024 * 1024:
            return ""
        return monitor_name(meta, json.loads(body)["outputs"])
    except (OSError, ValueError, KeyError, TimeoutError):
        return ""
    finally:
        if child.returncode is None:
            child.kill()
            await child.wait()


async def capabilities():
    """Read portal capabilities and lock state; never open the source chooser."""
    remote = Remote()
    try:
        await remote.connect()
        props = remote.properties
        try:
            await remote.unlocked()
            locked = False
        except Locked:
            locked = True
        return {"version": props["version"], "monitor": bool(props.get("AvailableSourceTypes", 0) & 1),
                "window": bool(props.get("AvailableSourceTypes", 0) & 2), "lock_guard": True, "locked": locked}
    except Exception:
        # A missing bus, authentication failure, old portal, or unavailable
        # lock guard all disable capture. Never fall back to another source.
        return {"version": 0, "monitor": False, "window": False, "lock_guard": False, "locked": None}
    finally:
        await remote.close()


class Reader:
    def __init__(self):
        self.proc = None
        self.source_size = None

    async def start(self, fd, node, region, exclusions):
        env = {k: v for k, v in os.environ.items() if k in ("HOME", "LANG", "LC_ALL", "XDG_CACHE_HOME", "XDG_RUNTIME_DIR")}
        # Only the explicitly granted remote is inherited. No session-bus, desktop socket
        # names, application tokens or model credentials are needed in the helper.
        self.proc = await asyncio.create_subprocess_exec("/usr/bin/python3", "-I",
            str(Path(__file__).with_name("pipewire_reader.py")), str(fd), str(node), json.dumps(region), json.dumps(exclusions),
            pass_fds=(fd,), env=env, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL)
        async with asyncio.timeout(8):
            if await self.proc.stdout.readline() != b"ready\n":
                raise PortalUnavailable("GStreamer PipeWire reader could not start")

    async def read(self):
        proc = self.proc
        proc.stdin.write(b"F")
        await proc.stdin.drain()
        async with asyncio.timeout(5):
            record = HEADER.unpack(await proc.stdout.readexactly(HEADER.size))
            width, height, sw, sh, x, y, w, h = record
            if not any(record):
                return None
            if not (0 < width <= 320 and 0 < height <= 180 and 0 < w <= sw <= 16384 and 0 < h <= sh <= 16384
                    and x + w <= sw and y + h <= sh):
                raise PortalUnavailable("Invalid frame from local reader")
            data = await proc.stdout.readexactly(width * height * 3)
        self.source_size = (sw, sh)
        return np.frombuffer(data, np.uint8).reshape(height, width, 3).copy(), (x / sw, y / sh, w / sw, h / sh)

    async def close(self):
        child, self.proc = self.proc, None
        self.source_size = None
        if child is not None:
            if child.returncode is None:
                with suppress(ProcessLookupError):
                    child.kill()
            await child.wait()


class ScreenPortal:
    def __init__(self, on_revoke=None, on_open=None, *, remote_factory=Remote, reader_factory=Reader, mapper=display_for):
        self.on_revoke, self.on_open = on_revoke, on_open
        self._remote_factory, self._reader_factory, self._mapper = remote_factory, reader_factory, mapper
        self.state, self.display, self.region = "off", "", FULL
        self._seq = 0
        self._remote = self._reader = self._opening = self._cleanup = None
        self._reading = asyncio.Lock()
        self._notification = None
        self.geometry_revision = 0
        self._source_size = None
        self._monitor_metadata = None
        self._next_mapping_check = 0.

    def _invalidate(self, reason):
        if self.state not in ("requesting", "active"):
            return
        self._seq += 1
        self.state, self.display, self.region = reason, "", FULL
        self._source_size = self._monitor_metadata = None
        remote, reader, opening = self._remote, self._reader, self._opening
        self._remote = self._reader = self._opening = None
        if opening and opening is not asyncio.current_task() and not opening.done():
            opening.cancel()

        async def release():
            if opening and opening is not origin and not opening.done():
                await asyncio.gather(opening, return_exceptions=True)
            try:
                if reader:
                    await reader.close()
            finally:
                if remote:
                    await remote.close()
        origin = asyncio.current_task()
        self._cleanup = asyncio.create_task(release())
        if self.on_revoke:
            # Release is already scheduled. A UI callback must never interfere
            # with the bus signal handler or prevent cleanup on lock.
            with suppress(Exception):
                result = self.on_revoke(reason)
                if inspect.isawaitable(result):
                    self._notification = asyncio.ensure_future(result)

    async def _stop(self, reason):
        self._invalidate(reason)
        # Publish the terminal state before yielding. A new consent attempt
        # that starts during cleanup must keep its own state.
        self.state = reason
        if self._cleanup:
            await asyncio.shield(self._cleanup)
        if self._notification and self._notification is not asyncio.current_task():
            await asyncio.gather(asyncio.shield(self._notification), return_exceptions=True)

    async def pause(self):
        await self._stop("paused")

    async def close(self):
        await self._stop("off")

    async def open(self, source="window", *, region=None, excluded_apps=(), excluded_regions=()):
        if source not in ("window", "monitor"):
            raise ValueError("Select a window or monitor")
        crop = rectangle(FULL if region is None else region)
        if isinstance(excluded_apps, str) or len(excluded_apps) > 32 or len(excluded_regions) > 32:
            raise ValueError("Invalid exclusions")
        if any(not isinstance(app, str) or not re.fullmatch(r"[A-Za-z0-9_.:*-]{1,128}", app) for app in excluded_apps):
            raise ValueError("Expected application IDs")
        excluded = {a.strip().casefold() for a in excluded_apps}
        masks = [rectangle(r) for r in excluded_regions]
        if self._cleanup:
            await asyncio.shield(self._cleanup)
        if self._notification and self._notification is not asyncio.current_task():
            await asyncio.gather(asyncio.shield(self._notification), return_exceptions=True)
        if self.state in ("requesting", "active"):
            raise PortalUnavailable("An existing share must be closed first")
        if excluded and source == "monitor":
            self.state = "denied"
            raise PermissionError("A monitor can contain excluded windows")
        self._seq += 1
        seq = self._seq

        def loss(reason):
            if self._seq == seq:
                self._invalidate(reason)
        remote, reader = self._remote_factory(loss), self._reader_factory()
        self._remote, self._reader = remote, reader
        self.state = "requesting"

        async def activate():
            await remote.connect()
            await remote.unlocked()
            node, meta = await remote.select(source)
            # KDE typically omits app_id for a window. An opaque stream ID, guessed
            # title, or active-window name cannot prove which surface was selected.
            if excluded:
                app = meta.get("app_id")
                if not isinstance(app, str) or not app.strip() or any(fnmatchcase(app.strip().casefold(), pattern) for pattern in excluded):
                    raise PermissionError("Cannot verify that this window is outside the application exclusions")
            display = await self._mapper(meta) if source == "monitor" else ""
            await remote.unlocked()
            fd = await remote.remote_fd()
            try:
                await reader.start(fd, node, crop, masks)
            finally:
                os.close(fd)
            await remote.unlocked()
            if self._seq != seq:
                raise PortalUnavailable("Screen share has ended")
            self.state, self.display, self.region = "active", display, crop
            self.geometry_revision = 0
            self._source_size = None
            # A geometry-only match at consent time cannot identify the same
            # physical output after a mode switch or a monitor replacement.
            self._monitor_metadata = meta if display and meta.get("mapping_id") == display else None
            self._next_mapping_check = 0.

        self._opening = asyncio.create_task(activate())
        try:
            await self._opening
            if self.on_open and self.state == "active":
                result = self.on_open(self)
                if inspect.isawaitable(result):
                    await result
            if self._seq != seq:
                raise PortalUnavailable("Screen share ended during startup")
            return self
        except asyncio.CancelledError:
            if self._seq != seq:
                raise PortalUnavailable("Screen share ended during startup") from None
            self._invalidate("off")
            raise
        except Exception as exc:
            if self._seq == seq:
                reason = "denied" if isinstance(exc, PermissionError) else "locked" if isinstance(exc, Locked) else "unavailable"
                self._invalidate(reason)
            if self._cleanup:
                await asyncio.shield(self._cleanup)
            raise

    async def frame(self):
        async with self._reading:
            seq, remote, reader = self._seq, self._remote, self._reader
            if self.state != "active":
                raise PortalUnavailable("No active screen share")
            try:
                await remote.unlocked()
                image = await reader.read()
                size = getattr(reader, "source_size", None)
                resized = (image is not None and size is not None and self._source_size is not None
                           and self._source_size != size)
                display = self.display
                if resized:
                    display = await self._display_after_resize(size)
                await remote.unlocked()
                if seq != self._seq or self.state != "active":
                    raise PortalUnavailable("Screen share was revoked")
            except Locked:
                self._invalidate("locked")
                raise
            except asyncio.CancelledError:
                # A cancelled partial read cannot safely resume this binary pipe.
                if self._seq == seq:
                    self._invalidate("revoked")
                raise
            except Exception as exc:
                if self._seq == seq:
                    self._invalidate("unavailable")
                raise PortalUnavailable("Screen share stopped before delivering a frame") from exc
            if image is None:
                raise TimeoutError("No fresh frame")
            if resized:
                self.geometry_revision += 1
                self.display = display
            self._source_size = size
            frame, self.region = image
            return frame

    async def _display_after_resize(self, size):
        """Keep desktop coordinates only if the original output still matches."""
        meta = self._monitor_metadata
        now = asyncio.get_running_loop().time()
        if not meta or now < self._next_mapping_check:
            return ""
        logical = meta.get("size")
        if not isinstance(logical, (list, tuple)) or len(logical) != 2 or any(
            type(value) is not int or value <= 0 for value in logical
        ):
            return ""
        old_width, old_height = logical
        width, height = size
        # Portal size is logical, PipeWire is in pixels. Allow rounding by
        # one source pixel, but never project a changed aspect onto stale bounds.
        if abs(width * old_height - height * old_width) > max(old_width, old_height):
            return ""
        # Only a changed source size gets here. A rapidly renegotiating stream
        # can still be observed locally without repeatedly querying KScreen.
        self._next_mapping_check = now + 5.
        try:
            candidate = await self._mapper(meta)
        except (OSError, ValueError, TimeoutError):
            return ""
        return candidate if candidate == meta["mapping_id"] else ""
