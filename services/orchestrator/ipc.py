"""Private, same-user control channel. Workers never receive this socket."""
import asyncio
import hashlib
import json
import os
from pathlib import Path
import socket
import stat
import struct
import tempfile

from packages.protocol.contracts.paths import application_home

OWNER = "desktop:local"
REQUEST_LIMIT = 64 * 1024
RESPONSE_LIMIT = 2 * 1024 * 1024


def data_directory():
    return application_home() / "data" / "orchestrator"


def socket_path():
    digest = hashlib.sha256(os.fsencode(application_home())).hexdigest()[:16]
    # A fixed-length name also fits sockaddr_un when the application home is long.
    return Path(tempfile.gettempdir()) / f"angela-agent-{os.getuid()}-{digest}" / "control.sock"


def private_directory(directory):
    directory.mkdir(parents=True, mode=0o700, exist_ok=True)
    info = directory.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise PermissionError("Agent state requires a private, owner-controlled directory")


def check_peer(writer):
    channel = writer.get_extra_info("socket")
    credentials = channel.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
    if struct.unpack("3i", credentials)[1] != os.getuid():
        raise PermissionError("Control socket is private to the operator")


def frame(value, max_size):
    data = json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode() + b"\n"
    if len(data) > max_size:
        raise ValueError("Agent message exceeds its size limit")
    return data


class AgentUnavailable(ConnectionError):
    pass


async def request(operation, **arguments):
    path = socket_path()
    try:
        async with asyncio.timeout(130):
            reader, writer = await asyncio.open_unix_connection(str(path), limit=RESPONSE_LIMIT)
            try:
                check_peer(writer)
                writer.write(frame({"op": operation, "args": arguments}, REQUEST_LIMIT))
                await writer.drain()
                data = await reader.readline()
                if not data:
                    raise AgentUnavailable("Agent service disconnected")
                reply = json.loads(data)
            finally:
                writer.close()
                await writer.wait_closed()
    except (OSError, TimeoutError) as exc:
        raise AgentUnavailable("自主代理服務未連線。可執行 angela-agent serve 啟動。") from exc
    if "error" in reply:
        raise ValueError(reply["error"])
    return reply["result"]
