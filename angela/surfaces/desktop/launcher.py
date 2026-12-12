"""Start the Godot desktop body against a running DesktopServer.

On a Wayland session Angela runs as a transparent overlay: a small native extension
limits pointer input to her body, and KWin scripts keep her above other windows,
report the pointer for her gaze and carry out short walks. Anywhere else, or when any
of that cannot be prepared, she opens in an ordinary window instead.
"""
from __future__ import annotations

import asyncio
import logging
import os
import shutil
import subprocess
import sys
import tempfile
from contextlib import AsyncExitStack
from pathlib import Path

from angela.config import Config

log = logging.getLogger(__name__)

PROJECT_PARTS = ("scenes", "scripts", "shaders", "addons", "assets/animations", "assets/characters/placeholder")
APP_ID = "org.angela.Desktop"
WINDOWED = ("[display]\nwindow/size/borderless=false\nwindow/size/transparent=false\n"
            "window/per_pixel_transparency/allowed=false\nwindow/size/resizable=true\n")
MICROPHONE = "[audio]\ndriver/enable_input=true\n\n[angela]\nexperimental/microphone=true\n"
EXTENSION = "res://addons/angela_input/input_region.gdextension"
# Variables a previous launch may have left that must not reach this Godot child.
INHERITED = ("ANGELA_MOTION_DIR", "ANGELA_GAZE_DIR", "ANGELA_WAYLAND_INPUT_REQUIRED")


def project_source(config: Config) -> Path:
    source = config.home / "desktop"
    if not (source / "project.godot").is_file():
        raise FileNotFoundError(f"Godot project not found at {source}")
    return source


# The original Angela PMX, loaded by desktop/scripts/AngelaPmx.gd straight from its own folder.
ANGELA_PMX = Path("assets/characters/05)アンジェラ・バルザック/アンジェラ・バルザック/アンジェラ.pmx")
AVATAR_SUFFIXES = {".glb", ".vrm", ".pmx"}


def avatar_file(config: Config) -> Path | None:
    candidates = [config.home / ANGELA_PMX]
    for folder in ("assets/characters", "local_assets"):
        candidates.extend(config.home / folder / name for name in ("Angela-Balzac.vrm", "Angela.glb"))
    if config.desktop.avatar:
        candidates = [config.path(config.desktop.avatar)]
    for path in candidates:
        if path.is_file() and path.suffix.lower() in AVATAR_SUFFIXES:
            return path
    return None


def wayland_session(env: dict[str, str]) -> bool:
    return sys.platform.startswith("linux") and bool(env.get("WAYLAND_DISPLAY") or env.get("WAYLAND_SOCKET"))


def prepare_project(source: Path, target: Path) -> None:
    """Godot imports into a writable copy, so the checkout stays clean."""
    shutil.copy2(source / "project.godot", target)
    for name in PROJECT_PARTS:
        if (source / name).is_dir():
            shutil.copytree(source / name, target / name)


def write_overrides(project: Path, *, windowed: bool, microphone: bool) -> None:
    sections = [part for part, wanted in ((WINDOWED, windowed), (MICROPHONE, microphone)) if wanted]
    if sections:
        (project / "override.cfg").write_text("\n".join(sections), encoding="utf-8")


def build_input_region(engine: str, project: Path, native: Path, *, microphone: bool) -> None:
    """Compile the input-region extension against the exact Godot executable in use."""
    compiler = shutil.which("c++")
    if compiler is None:
        raise RuntimeError("needs a C++17 compiler and libwayland-dev")
    addon = project / "addons" / "angela_input"
    addon.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="angela-input-build-") as work:
        # The editor prints its own matching C interface; no SDK checkout is needed.
        env = {**os.environ, "XDG_DATA_HOME": work, "XDG_CONFIG_HOME": work, "XDG_CACHE_HOME": work}
        subprocess.run([str(Path(engine).resolve()), "--headless", "--dump-gdextension-interface"],
                       cwd=work, env=env, check=True, stdout=subprocess.DEVNULL, timeout=30)
        extra = ["-DANGELA_EXPERIMENTAL_MICROPHONE", str(native / "speech_vad.cpp"), "-ldl"] if microphone else []
        subprocess.run([compiler, "-std=c++17", "-O2", "-fPIC", "-shared", "-fvisibility=hidden", "-I", work,
                        str(native / "binding.cpp"), str(native / "wayland_region.cpp"), *extra,
                        "-lwayland-client", "-o", str(addon / "input_region.so")], check=True, timeout=120)
    shutil.copyfile(native / "input_region.gdextension.in", addon / "input_region.gdextension")
    # A fresh project must list the extension before its first import, as an imported one would.
    extensions = project / ".godot" / "extension_list.cfg"
    extensions.parent.mkdir(exist_ok=True)
    extensions.write_text(EXTENSION + "\n", encoding="utf-8")


def named_engine(executable: str, directory: Path) -> Path:
    """KWin reads the process name from /proc, so the engine must literally be called APP_ID."""
    source = Path(executable).resolve(strict=True)
    target = directory / APP_ID
    try:
        os.link(source, target)
    except OSError:
        shutil.copy2(source, target)      # different filesystems
    return target


async def run_godot(config: Config, port: int, token: str, *, frames: int | None = None) -> int:
    executable = shutil.which(config.desktop.godot)
    if executable is None:
        raise FileNotFoundError(f"Godot executable {config.desktop.godot!r} not found")
    env = {key: value for key, value in os.environ.items() if key not in INHERITED}
    env.update(ANGELA_DESKTOP_TOKEN=token, ANGELA_DESKTOP_PORT=str(port))
    if avatar := avatar_file(config):
        env["ANGELA_AVATAR_PATH"] = str(avatar)
    microphone = config.voice.microphone
    with tempfile.TemporaryDirectory(prefix="angela-godot-") as work:
        project = Path(work)
        source = project_source(config)
        prepare_project(source, project)
        overlay = False
        if frames is None and config.desktop.overlay and wayland_session(env):
            try:
                await asyncio.to_thread(build_input_region, executable, project, source / "native",
                                        microphone=microphone)
                overlay = True
            except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
                log.warning("overlay unavailable (%s); opening a window instead", exc)
                shutil.rmtree(project / "addons" / "angela_input", ignore_errors=True)
        elif frames is None and config.desktop.overlay:
            log.info("the overlay needs a Wayland session; opening a window instead")
        write_overrides(project, windowed=not overlay, microphone=microphone)
        base = ["--path", str(project)]
        imported = await _run(executable, [*base, "--headless", "--import", "--quiet"], env)
        if imported:
            return imported
        if frames is not None:
            return await _run(executable, [*base, "--headless", "--quit-after", str(frames)], env)
        arguments = [*base, "--single-window"]
        if not overlay:
            return await _run(executable, arguments, env)
        arguments += ["--display-driver", "wayland"]
        env.pop("DISPLAY", None)
        # Negotiate the borderless surface directly with KWin from the first frame.
        env.update(GODOT_WAYLAND_DISABLE_LIBDECOR="1", ANGELA_WAYLAND_INPUT_REQUIRED="1")
        engine = str(named_engine(executable, project))
        async with AsyncExitStack() as stack:
            bridges = await _start_bridges(stack, config, env)

            async def bind(pid: int) -> None:
                from .kwin import BridgeUnavailable

                for bridge in bridges:
                    try:
                        await bridge.bind_process(pid)
                    except BridgeUnavailable as exc:
                        log.warning("KWin %s unavailable: %s", bridge.script_name, exc)

            return await _run(engine, arguments, env, bind)


async def _start_bridges(stack: AsyncExitStack, config: Config, env: dict[str, str]) -> list:
    from .kwin import BridgeUnavailable, GazeBridge, KeepAbove, MotionBridge

    wanted = [KeepAbove(), MotionBridge(), *([GazeBridge()] if config.desktop.screen_gaze else [])]
    started = []
    for bridge in wanted:
        try:
            await stack.enter_async_context(bridge)
        except BridgeUnavailable as exc:
            log.warning("KWin %s unavailable: %s", bridge.script_name, exc)
            continue
        env.update(bridge.environment)
        started.append(bridge)
    return started


async def _run(executable: str, arguments: list[str], env: dict[str, str], on_started=None) -> int:
    process = await asyncio.create_subprocess_exec(executable, *arguments, env=env)
    try:
        if on_started is not None:
            await on_started(process.pid)
        return await process.wait()
    finally:
        if process.returncode is None:
            try:
                process.terminate()
                await asyncio.wait_for(process.wait(), 5)
            except ProcessLookupError:
                pass
            except TimeoutError:
                process.kill()
                await process.wait()
