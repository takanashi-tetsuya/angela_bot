"""Same-user controls for the attached pet. The compositor grants every new screen share."""
import argparse
import asyncio
import json
import os
from pathlib import Path
import socket
import stat
import struct

from packages.protocol.contracts.paths import application_home


class PerceptionControl:
    def __init__(self, directory, configure):
        self.path = directory / "perception.sock"
        self.configure = configure
        self.server = None

    async def start(self):
        permissions = self.path.parent.stat()
        if permissions.st_uid != os.getuid() or permissions.st_mode & 0o077:
            return
        if self.path.exists() and not stat.S_ISSOCK(self.path.lstat().st_mode):
            return
        self.server = await asyncio.start_unix_server(self._request, path=self.path, limit=512)
        self.path.chmod(0o600)

    async def _request(self, reader, writer):
        try:
            conn = writer.get_extra_info("socket")
            _, uid, _ = struct.unpack("3i", conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
            if uid != os.getuid():
                return
            verb = (await asyncio.wait_for(reader.readline(), 2.)).decode("ascii").strip()
            if verb not in {"monitor", "window", "pause", "revoke", "status", "voice-status", "remember-on", "remember-off"}:
                return
            status = await self.configure(verb)
            writer.write(json.dumps(status).encode("utf8")+b"\n")
            await writer.drain()
        except (OSError, ValueError, TimeoutError):
            pass
        finally:
            writer.close()
            await writer.wait_closed()

    async def close(self):
        if self.server:
            self.server.close()
            await self.server.wait_closed()
            self.path.unlink(missing_ok=True)
            self.server = None


async def request(verb):
    path = application_home() / "data/autonomy/perception.sock"
    reader, writer = await asyncio.open_unix_connection(path)
    try:
        writer.write((verb+"\n").encode("ascii"))
        await writer.drain()
        print((await asyncio.wait_for(reader.readline(), 8.)).decode().strip())
    finally:
        writer.close()
        await writer.wait_closed()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=("monitor","window","pause","revoke","status","voice-status","remember-on","remember-off"))
    try:
        asyncio.run(request(parser.parse_args().operation))
    except (OSError, TimeoutError):
        parser.exit(1, "桌面感知控制尚未連線。\n")
