"""Explicit operator-managed persistent personal Core service."""
from __future__ import annotations

import argparse
import asyncio
from contextlib import AsyncExitStack
import json
import os
from pathlib import Path
import secrets
import signal
import stat
import sys
import tempfile

from packages.protocol.contracts.paths import application_home


def endpoint_path(home):
    return Path(home) / "data" / "autonomy" / "service-endpoint.json"


def _private_parent(path):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = path.parent.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022:
        raise PermissionError("Core endpoint requires an operator-owned directory")


def publish_endpoint(home, port, token):
    path = endpoint_path(home)
    _private_parent(path)
    fd, name = tempfile.mkstemp(prefix=".endpoint-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump({"port": port, "token": token}, stream)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def read_endpoint(home):
    path = endpoint_path(home)
    _private_parent(path)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "r", encoding="utf-8") as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or info.st_nlink != 1 or info.st_mode & 0o077 or info.st_size > 1024):
            raise PermissionError("Core endpoint is not a private file")
        data = json.load(stream)
    if (not isinstance(data, dict) or set(data) != {"port", "token"}
            or type(data["port"]) is not int or not 1 <= data["port"] <= 65535
            or not isinstance(data["token"], str) or len(data["token"]) != 43
            or not all(c.isascii() and (c.isalnum() or c in "-_") for c in data["token"])):
        raise ValueError("Invalid Core endpoint")
    return data


async def serve(*, port=0, messaging=True, agent_factory=None):
    from services.core.chatbot.settings import load_environment, has_chat_configuration
    if agent_factory is None:
        from services.core.agent import DesktopAgent
        agent_factory = DesktopAgent
    from packages.protocol.contracts.personal_owner import PersonalOwner
    from apps.desktop.platform_session import unified_bot_session

    load_environment()
    if not has_chat_configuration():
        raise ValueError("Configure a model route before enabling the persistent Core")
    if messaging and PersonalOwner.configured() is None:
        raise ValueError("Set the verified personal Telegram owner, or use --no-telegram")
    home = application_home()
    token = secrets.token_urlsafe(32)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    async with AsyncExitStack() as stack:
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, stop.set)
            stack.callback(loop.remove_signal_handler, sig)
        agent = agent_factory(token)
        stack.push_async_callback(agent.close)
        actual_port = await agent.start(port)
        if messaging:
            task = await stack.enter_async_context(unified_bot_session(agent))
        else:
            task = None
        publish_endpoint(home, actual_port, token)
        stack.callback(endpoint_path(home).unlink, missing_ok=True)
        print("Personal Core ready on loopback.", flush=True)
        stop_task = asyncio.create_task(stop.wait())
        try:
            if task is None:
                await stop_task
            else:
                done, _ = await asyncio.wait({stop_task, task}, return_when=asyncio.FIRST_COMPLETED)
                if task in done and not stop.is_set():
                    raise RuntimeError("Configured messaging stopped")
        finally:
            stop_task.cancel()
            await asyncio.gather(stop_task, return_exceptions=True)


def _quote(value):
    value = str(value)
    if any(c in value for c in "\r\n\0"):
        raise ValueError("Invalid systemd unit path")
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%").replace("$", "$$") + '"'


def unit(home, python, *, messaging=True):
    args = [_quote(python), "-m", "services.mind.daemon", "serve"]
    if not messaging:
        args.append("--no-telegram")
    return ("[Unit]\nDescription=Angela persistent personal Core\nAfter=network-online.target\n\n"
            "[Service]\nType=simple\n"
            f"WorkingDirectory={_quote(home)}\nEnvironment={_quote('ANGELA_HOME=' + str(home))}\n"
            f"ExecStart={' '.join(args)}\nRestart=on-failure\nRestartSec=10\nUMask=0077\n"
            "\n[Install]\nWantedBy=default.target\n")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("serve", "unit"))
    parser.add_argument("--no-telegram", action="store_true")
    parser.add_argument("--port", type=int, default=0)
    args = parser.parse_args()
    if not 0 <= args.port <= 65535:
        parser.error("Invalid loopback port")
    if args.action == "unit":
        print(unit(application_home(), sys.executable, messaging=not args.no_telegram), end="")
    else:
        asyncio.run(serve(port=args.port, messaging=not args.no_telegram))


if __name__ == "__main__":
    main()
