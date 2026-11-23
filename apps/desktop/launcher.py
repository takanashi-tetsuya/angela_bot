"""Launch the Godot desktop pet with a private connection to Angela's AI core."""

import argparse
import asyncio
import os
import secrets
import shutil
import signal
import sys
import tempfile
from pathlib import Path

from services.core.agent import DesktopAgent


def find_godot(configured: str | None = None) -> str | None:
    for name in ((configured,) if configured else ("godot", "godot4")):
        executable = shutil.which(name) or shutil.which(name, path=str(Path(sys.executable).parent))
        if executable:
            return executable
    return None


async def _run_godot(executable: str, arguments: list[str], env: dict[str, str]) -> int:
    process = await asyncio.create_subprocess_exec(executable, *arguments, env=env)
    try:
        return await process.wait()
    finally:
        if process.returncode is None:
            try:
                process.terminate()
                await asyncio.wait_for(process.wait(), timeout=5)
            except ProcessLookupError:
                pass
            except TimeoutError:
                process.kill()
                await process.wait()


async def launch(executable: str, port: int, godot_args: list[str]) -> int:
    source = Path(__file__).resolve().parent
    env = os.environ.copy()
    if avatar := env.get("ANGELA_AVATAR_PATH"):
        env["ANGELA_AVATAR_PATH"] = str(Path(avatar).expanduser().resolve(strict=True))
    with tempfile.TemporaryDirectory(prefix="angela-godot-") as work:
        project = Path(work)
        # Godot writes an import cache beside project.godot. An installed wheel may be read-only.
        shutil.copy2(source / "project.godot", project)
        for name in ("scenes", "scripts", "shaders", "addons", "assets"):
            if (source / name).is_dir():
                shutil.copytree(source / name, project / name)
        base = ["--path", str(project)]
        result = await _run_godot(executable, [*base, "--headless", "--import"], env)
        if result:
            return result
        token = secrets.token_urlsafe(32)
        agent = DesktopAgent(token)
        try:
            bound_port = await agent.start(port)
            env.update(ANGELA_DESKTOP_TOKEN=token, ANGELA_DESKTOP_PORT=str(bound_port))
            return await _run_godot(executable, [*base, *godot_args], env)
        finally:
            await agent.close()


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--godot", default=os.environ.get("GODOT_BIN"), help="path to the Godot 4 editor binary")
    parser.add_argument("--port", type=int, default=os.environ.get("ANGELA_DESKTOP_PORT", 0),
                        help="loopback port (default: choose an available port)")
    parser.add_argument("--headless", action="store_true", help="run without a graphical display")
    parser.add_argument("--quit-after", type=int, metavar="FRAMES", help="exit after this many Godot frames")
    options = parser.parse_args(argv)
    if not 0 <= options.port <= 65535:
        parser.error("--port must be in 0..65535")
    if options.quit_after is not None and options.quit_after < 1:
        parser.error("--quit-after must be positive")
    executable = find_godot(options.godot)
    if not executable:
        parser.exit(1, "Install the Godot 4 editor or specify its executable with --godot.\n")
    arguments = ["--headless"] if options.headless else []
    if options.quit_after:
        arguments.extend(["--quit-after", str(options.quit_after)])
    async def run() -> int:
        loop = asyncio.get_running_loop()
        task = asyncio.current_task()
        try:
            loop.add_signal_handler(signal.SIGTERM, task.cancel)
        except NotImplementedError:
            return await launch(executable, options.port, arguments)
        try:
            return await launch(executable, options.port, arguments)
        finally:
            loop.remove_signal_handler(signal.SIGTERM)

    try:
        return asyncio.run(run())
    except OSError as error:
        parser.exit(1, f"{error}\n")
    except KeyboardInterrupt:
        return 130
    except asyncio.CancelledError:
        return 128 + signal.SIGTERM


if __name__ == "__main__":
    raise SystemExit(main())
