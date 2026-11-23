"""Start the Godot Wayland desktop pet with the real, mock or standalone presentation."""

import argparse
import asyncio
from contextlib import AsyncExitStack
import os
from pathlib import Path
import secrets
import shutil
import signal
import subprocess
import sys
import tempfile

from packages.protocol.contracts.paths import application_home


def find_godot(configured: str | None = None) -> str | None:
    for name in ((configured,) if configured else ("godot", "godot4")):
        executable = shutil.which(name) or shutil.which(name, path=str(Path(sys.executable).parent))
        if executable:
            return executable
    return None


def materialize_wayland_engine(executable: str | Path, directory: Path) -> Path:
    """Give KWin Angela's identity before Godot commits its first Wayland surface."""
    source = Path(executable).resolve(strict=True)
    target = directory / "org.angela.Desktop"
    # KWin obtains the native process name from /proc. A symlink resolves to "godot".
    try:
        os.link(source, target)
    except FileExistsError:
        raise
    except OSError:
        # /tmp and the editor installation may live on different filesystems.
        shutil.copy2(source, target)
    return target


def avatar_path(configured: str | None) -> Path | None:
    if configured:
        path = Path(configured).expanduser().resolve(strict=True)
        if not path.is_file() or path.suffix.lower() not in {".glb", ".vrm"}:
            raise ValueError("Select a self-contained GLB or VRM character file")
        return path
    private = application_home() / "local_assets" / "Angela-Balzac.vrm"
    return private if private.is_file() else None


async def _run_godot(executable, arguments, env, on_started=None) -> int:
    process = await asyncio.create_subprocess_exec(executable, *arguments, env=env)
    try:
        if on_started is not None:
            await on_started(process.pid)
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


async def launch(executable: str, options: argparse.Namespace) -> int:
    env = os.environ.copy()
    # Standalone and mock sessions must not attach to another core or movement bridge.
    for key in tuple(env):
        if key.startswith("ANGELA_DESKTOP_") or key in {"ANGELA_MOTION_DIR", "ANGELA_GAZE_DIR"}:
            del env[key]
    if avatar := avatar_path(options.avatar):
        env["ANGELA_AVATAR_PATH"] = str(avatar)
    source = Path(__file__).resolve().parent
    with tempfile.TemporaryDirectory(prefix="angela-godot-") as work:
        project = Path(work)
        # Godot imports into a writable project, including after installation from a wheel.
        shutil.copy2(source / "project.godot", project)
        for name in ("scenes", "scripts", "shaders", "addons", "assets"):
            if (source / name).is_dir():
                shutil.copytree(source / name, project / name)
        if options.playground:
            shutil.copytree(source / "playground", project / "playground")
            shutil.copy2(source / "playground/window.override.cfg", project / "override.cfg")
            env.pop("ANGELA_WAYLAND_INPUT_REQUIRED", None)
        elif sys.platform.startswith("linux") and not options.headless:
            from .wayland_input import prepare_input_region
            prepare_input_region(executable, project)
        base = ["--path", str(project)]
        result = await _run_godot(executable, [*base, "--headless", "--import"], env)
        if result:
            return result
        args = [*base, "--single-window"]
        if options.headless:
            args.append("--headless")
        elif sys.platform.startswith("linux"):
            env.pop("DISPLAY", None)
            args.extend(["--display-driver", "wayland"])
            if not options.playground:
                # Negotiate the borderless surface directly with KWin from the first frame.
                env["GODOT_WAYLAND_DISABLE_LIBDECOR"] = "1"
                env["ANGELA_WAYLAND_INPUT_REQUIRED"] = "1"
                executable = str(materialize_wayland_engine(executable, project))
        if options.quit_after:
            args.extend(["--quit-after", str(options.quit_after)])
        if options.playground:
            return await _run_godot(executable, [*args, "--audio-driver", "Dummy"], env)
        preview = [f"--{key}={value}" for key, value in
                   (("action", options.action), ("emotion", options.emotion)) if value]
        if preview:
            args.extend(["--", *preview])

        async with AsyncExitStack() as stack:
            if not options.standalone:
                from services.core.agent import DesktopAgent

                token = secrets.token_urlsafe(32)
                agent = DesktopAgent(token, mock=options.mock)
                stack.push_async_callback(agent.close)
                port = await agent.start(options.port)
                env.update(ANGELA_DESKTOP_TOKEN=token, ANGELA_DESKTOP_PORT=str(port))

            from services.desktop_bridge import BridgeUnavailable, GazeBridge, KWinBridge

            integrations = []
            if sys.platform.startswith("linux") and not options.headless and options.screen_gaze:
                integrations.append(GazeBridge())
            if options.kwin_movement:
                integrations.append(KWinBridge())
            bridges = []
            for integration in integrations:
                try:
                    await stack.enter_async_context(integration)
                except BridgeUnavailable as error:
                    print(f"Angela {integration.script_name} unavailable: {error}", file=sys.stderr)
                else:
                    bridges.append(integration)
                    env.update(integration.environment)

            async def bind_window(pid):
                for bridge in bridges:
                    try:
                        await bridge.bind_process(pid)
                    except BridgeUnavailable as error:
                        print(f"Angela {bridge.script_name} unavailable: {error}", file=sys.stderr)

            return await _run_godot(executable, args, env, bind_window)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--mock", action="store_true", help="use the local deterministic WebSocket mock")
    mode.add_argument("--standalone", action="store_true", help="run without a chat server")
    mode.add_argument("--playground", action="store_true", help="open the offline 3D animation workbench")
    parser.add_argument("--avatar", default=os.environ.get("ANGELA_AVATAR_PATH"), help="private VRM 1.0 or GLB file")
    parser.add_argument("--action", metavar="BASE_ID", help="initial standalone base pose from the motion library")
    parser.add_argument("--emotion", choices=("neutral", "happy", "sad", "angry", "surprised", "confused"),
                        help="initial standalone character expression")
    parser.add_argument("--no-screen-gaze", dest="screen_gaze", action="store_false",
                        help="track the pointer only while it is in the pet window")
    parser.add_argument("--kwin-movement", action="store_true", help="enable Angela-only movement on KDE Wayland")
    parser.add_argument("--godot", default=os.environ.get("GODOT_BIN"), help="path to the Godot 4.7.2 editor")
    parser.add_argument("--port", type=int, default=os.environ.get("ANGELA_DESKTOP_PORT", 0),
                        help="core loopback port (default: choose an available port)")
    parser.add_argument("--headless", action="store_true", help="run without a graphical display")
    parser.add_argument("--quit-after", type=int, metavar="FRAMES", help="exit after this many Godot frames")
    options = parser.parse_args(argv)
    if not 0 <= options.port <= 65535:
        parser.error("--port must be in 0..65535")
    if options.quit_after is not None and options.quit_after < 1:
        parser.error("--quit-after must be positive")
    if (options.action or options.emotion) and not options.standalone:
        parser.error("use --standalone with --action or --emotion")
    if options.playground and options.kwin_movement:
        parser.error("--kwin-movement requires the desktop pet")
    executable = find_godot(options.godot)
    if not executable:
        parser.exit(1, "Install Godot 4.7.2 or specify its executable with --godot.\n")

    async def run() -> int:
        loop = asyncio.get_running_loop()
        task = asyncio.current_task()
        try:
            loop.add_signal_handler(signal.SIGTERM, task.cancel)
        except NotImplementedError:
            return await launch(executable, options)
        try:
            return await launch(executable, options)
        finally:
            loop.remove_signal_handler(signal.SIGTERM)

    try:
        version = subprocess.check_output([executable, "--version"], timeout=10, text=True).strip()
        if version.split(".")[:4] != ["4", "7", "2", "stable"]:
            parser.exit(1, f"Angela requires Godot 4.7.2 stable, found {version}.\n")
        return asyncio.run(run())
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        parser.exit(1, f"{error}\n")
    except KeyboardInterrupt:
        return 130
    except asyncio.CancelledError:
        return 128 + signal.SIGTERM


if __name__ == "__main__":
    raise SystemExit(main())
