"""Start the Godot Wayland desktop pet with the real, mock or standalone presentation."""

from __future__ import annotations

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

from packages.protocol.bootstrap_assets import GODOT_VERSION
from packages.protocol.contracts.paths import application_home
from packages.protocol.contracts.presentation import AVATAR_EMOTIONS


def find_godot(configured: str | None = None) -> str | None:
    for name in ((configured,) if configured else ("godot", "godot4")):
        executable = shutil.which(name) or shutil.which(name, path=str(Path(sys.executable).parent))
        if executable:
            return executable
    return None


def godot_version(executable: str | Path) -> str:
    return subprocess.check_output([executable, "--version"], timeout=10, text=True).strip()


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


ANGELA_PMX = Path("assets/characters/05)アンジェラ・バルザック/アンジェラ・バルザック/アンジェラ.pmx")


def avatar_path(configured: str | None) -> Path | None:
    if configured:
        path = Path(configured).expanduser().resolve(strict=True)
        if not path.is_file() or path.suffix.lower() not in {".glb", ".vrm", ".pmx"}:
            raise ValueError("Select the Angela PMX, a self-contained GLB or a VRM character file")
        return path
    pmx = application_home() / ANGELA_PMX
    if pmx.is_file():
        return pmx
    private = application_home() / "local_assets" / "Angela-Balzac.vrm"
    return private if private.is_file() else None


def enable_experimental_microphone(project: Path) -> None:
    """Enable Godot's capture driver and microphone UI in this launch's temporary project."""
    (project / "override.cfg").write_text(
        "[audio]\ndriver/enable_input=true\n\n[angela]\nexperimental/microphone=true\n",
        encoding="utf-8",
    )


def enable_windowed_mode(project: Path) -> None:
    with (project / "override.cfg").open("a", encoding="utf-8") as config:
        config.write("\n[display]\nwindow/size/borderless=false\nwindow/size/transparent=false\n"
                     "window/per_pixel_transparency/allowed=false\nwindow/size/resizable=true\n")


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
    # Save before DesktopAgent changes process-local storage and identity settings.
    bot_env = env.copy()
    # Standalone and mock sessions must not attach to another core or movement bridge.
    for key in tuple(env):
        if key.startswith("ANGELA_DESKTOP_") or key in {"ANGELA_MOTION_DIR", "ANGELA_GAZE_DIR"}:
            del env[key]
    env.pop("ANGELA_WAYLAND_INPUT_REQUIRED", None)
    if options.mock:
        env["ANGELA_DESKTOP_DEMO"] = "1"
    if avatar := avatar_path(options.avatar):
        env["ANGELA_AVATAR_PATH"] = str(avatar)
    linux_gui = sys.platform.startswith("linux") and not options.headless
    wayland = linux_gui and bool(env.get("WAYLAND_DISPLAY") or env.get("WAYLAND_SOCKET"))
    overlay = False
    source = Path(__file__).resolve().parent
    with tempfile.TemporaryDirectory(prefix="angela-godot-") as work:
        project = Path(work)
        # Godot imports into a writable project, including after installation from a wheel.
        shutil.copy2(source / "project.godot", project)
        for name in ("scenes", "scripts", "shaders", "addons", "assets/animations", "assets/characters/placeholder"):
            if (source / name).is_dir():
                shutil.copytree(source / name, project / name)
        if options.experimental_microphone:
            enable_experimental_microphone(project)
        if options.playground:
            shutil.copytree(source / "playground", project / "playground")
            shutil.copy2(source / "playground/window.override.cfg", project / "override.cfg")
        elif linux_gui:
            if wayland and not options.windowed:
                from .wayland_input import prepare_input_region

                try:
                    prepare_input_region(executable, project, experimental_microphone=options.experimental_microphone)
                except (OSError, RuntimeError, subprocess.SubprocessError) as error:
                    print(f"Wayland input extension unavailable ({error}). Starting in a window.", file=sys.stderr)
                    shutil.rmtree(project / "addons" / "angela_input", ignore_errors=True)
                else:
                    overlay = True
            if not overlay:
                enable_windowed_mode(project)
        base = ["--path", str(project)]
        result = await _run_godot(executable, [*base, "--headless", "--import", "--quiet"], env)
        if result:
            return result
        args = [*base, "--single-window"]
        if options.headless:
            args.append("--headless")
        elif linux_gui:
            args.extend(["--display-driver", "wayland" if wayland else "x11"])
            if overlay:
                env.pop("DISPLAY", None)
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
            agent = None
            if getattr(options, "attach_core", False):
                from services.mind.daemon import read_endpoint
                endpoint = read_endpoint(application_home())
                env.update(ANGELA_DESKTOP_TOKEN=endpoint["token"], ANGELA_DESKTOP_PORT=str(endpoint["port"]))
            elif not options.standalone:
                from services.core.agent import DesktopAgent

                token = secrets.token_urlsafe(32)
                if options.local_model is not None:
                    stack.push_async_callback(options.local_model.close)
                agent = DesktopAgent(token, mock=options.mock, experimental_microphone=options.experimental_microphone,
                                     local_model=options.local_model)
                stack.push_async_callback(agent.close)
                port = await agent.start(options.port)
                env.update(ANGELA_DESKTOP_TOKEN=token, ANGELA_DESKTOP_PORT=str(port))
                if (getattr(options, "start_configured_bot", False)
                        and not (options.mock or options.headless or getattr(options, "no_bot", False))):
                    from packages.protocol.contracts.personal_owner import PersonalOwner
                    from .platform_session import configured_bot_session, unified_bot_session

                    if PersonalOwner.configured():
                        await stack.enter_async_context(unified_bot_session(agent))
                    else:
                        await stack.enter_async_context(configured_bot_session(bot_env))

            from services.desktop_bridge import BridgeUnavailable, GazeBridge, KeepAbove, KWinBridge

            integrations = []
            if overlay:
                integrations.append(KeepAbove())
                if options.screen_gaze:
                    integrations.append(GazeBridge())
                if options.kwin_movement is not False:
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
                    if agent is not None and isinstance(integration, KWinBridge):
                        agent.motion_surface = integration.observed_surface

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
    mode.add_argument("--real", action="store_true", help="use the configured chat provider")
    mode.add_argument("--standalone", action="store_true", help="run without a chat server")
    mode.add_argument("--playground", action="store_true", help="open the offline 3D animation workbench")
    bot_mode = parser.add_mutually_exclusive_group()
    bot_mode.add_argument("--attach-core", action="store_true", help="attach to an already running personal Core")
    bot_mode.add_argument("--no-bot", action="store_true", help="launch the desktop without messaging platforms")
    bot_mode.add_argument("--start-configured-bot", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--avatar", default=os.environ.get("ANGELA_AVATAR_PATH"), help="Angela PMX, private VRM 1.0 or GLB file")
    parser.add_argument("--action", metavar="BASE_ID", help="initial standalone base pose from the motion library")
    parser.add_argument("--emotion", choices=AVATAR_EMOTIONS,
                        help="initial standalone character expression")
    parser.add_argument("--no-screen-gaze", dest="screen_gaze", action="store_false",
                        help="track the pointer only while it is in the pet window")
    parser.add_argument("--kwin-movement", action=argparse.BooleanOptionalAction, default=None,
                        help="allow bounded Angela-only movement on KDE Wayland (default on for the desktop pet)")
    parser.add_argument("--godot", default=os.environ.get("GODOT_BIN"), help=f"path to the Godot {GODOT_VERSION} editor")
    parser.add_argument("--windowed", action="store_true", help="use a conventional window on Linux")
    parser.add_argument("--port", type=int, default=os.environ.get("ANGELA_DESKTOP_PORT", 0),
                        help="core loopback port (default: choose an available port)")
    parser.add_argument("--headless", action="store_true", help="run without a graphical display")
    parser.add_argument("--experimental-microphone", action="store_true",
                        help="offer experimental microphone input for this session (press the mic to listen)")
    parser.add_argument("--quit-after", type=int, metavar="FRAMES", help="exit after this many Godot frames")
    parser.epilog = ("Source checkout options: ./start also starts enabled messaging platforms; --bot runs only platforms. "
                     "--setup-only installs and exits. "
                     "--no-models skips media; --no-vision-models skips vision setup; --vision-only prepares vision only. --offline only uses local setup files.")
    options = parser.parse_args(argv)
    if options.attach_core and (options.mock or options.standalone or options.playground or options.experimental_microphone):
        parser.error("--attach-core requires a real desktop without experimental microphone")
    if not 0 <= options.port <= 65535:
        parser.error("--port must be in 0..65535")
    if options.quit_after is not None and options.quit_after < 1:
        parser.error("--quit-after must be positive")
    if (options.action or options.emotion) and not options.standalone:
        parser.error("use --standalone with --action or --emotion")
    if options.playground and options.kwin_movement:
        parser.error("--kwin-movement requires the desktop pet")
    if options.experimental_microphone and (options.playground or options.standalone):
        parser.error("--experimental-microphone requires the desktop pet with a real or mock Core")
    executable = find_godot(options.godot)
    if not executable:
        parser.exit(1, f"Install Godot {GODOT_VERSION} or specify its executable with --godot.\n")
    options.local_model = None
    if not (options.mock or options.standalone or options.playground or options.attach_core):
        from services.core.chatbot.settings import has_chat_configuration

        if not has_chat_configuration():
            from services.perception.vision import LocalQwenVision

            local_model = LocalQwenVision(context_tokens=8192)
            if local_model.installed:
                options.local_model = local_model
                print("Using local Qwen3-VL-4B-Instruct for chat.", file=sys.stderr)
            elif not options.real:
                options.mock = True
                print("Offline demo. Run ./start to install the local model.", file=sys.stderr)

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
        version = godot_version(executable)
        if not version.startswith(f"{GODOT_VERSION}.stable."):
            parser.exit(1, f"Angela requires Godot {GODOT_VERSION} stable, found {version}.\n")
        return asyncio.run(run())
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        parser.exit(1, f"{error}\n")
    except KeyboardInterrupt:
        return 130
    except asyncio.CancelledError:
        return 128 + signal.SIGTERM


if __name__ == "__main__":
    raise SystemExit(main())
