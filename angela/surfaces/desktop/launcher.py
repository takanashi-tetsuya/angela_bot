"""Start the Godot desktop body against a running DesktopServer."""
from __future__ import annotations

import asyncio
import logging
import os
import shutil
import tempfile
from pathlib import Path

from angela.config import Config

log = logging.getLogger(__name__)

PROJECT_PARTS = ("scenes", "scripts", "shaders", "addons", "assets/animations", "assets/characters/placeholder")
WINDOWED = ("\n[display]\nwindow/size/borderless=false\nwindow/size/transparent=false\n"
            "window/per_pixel_transparency/allowed=false\nwindow/size/resizable=true\n")


def project_source(config: Config) -> Path:
    source = config.home / "desktop"
    if not (source / "project.godot").is_file():
        raise FileNotFoundError(f"Godot project not found at {source}")
    return source


def avatar_file(config: Config) -> Path | None:
    candidates = [config.path(config.desktop.avatar)] if config.desktop.avatar else [
        config.home / "local_assets" / "Angela-Balzac.vrm", config.home / "local_assets" / "Angela.glb"]
    for path in candidates:
        if path.is_file() and path.suffix.lower() in {".glb", ".vrm"}:
            return path
    return None


def prepare_project(source: Path, target: Path) -> None:
    shutil.copy2(source / "project.godot", target)
    for name in PROJECT_PARTS:
        if (source / name).is_dir():
            shutil.copytree(source / name, target / name)
    # Phase one opens a normal window; the KWin overlay returns with the desktop rework.
    (target / "override.cfg").write_text(WINDOWED, encoding="utf-8")


async def run_godot(config: Config, port: int, token: str) -> int:
    executable = shutil.which(config.desktop.godot)
    if executable is None:
        raise FileNotFoundError(f"Godot executable {config.desktop.godot!r} not found")
    env = os.environ.copy()
    env.update(ANGELA_DESKTOP_TOKEN=token, ANGELA_DESKTOP_PORT=str(port))
    if avatar := avatar_file(config):
        env["ANGELA_AVATAR_PATH"] = str(avatar)
    with tempfile.TemporaryDirectory(prefix="angela-godot-") as work:
        project = Path(work)
        prepare_project(project_source(config), project)
        base = ["--path", str(project)]
        imported = await _run(executable, [*base, "--headless", "--import", "--quiet"], env)
        if imported:
            return imported
        return await _run(executable, [*base, "--single-window"], env)


async def _run(executable: str, arguments: list[str], env: dict[str, str]) -> int:
    process = await asyncio.create_subprocess_exec(executable, *arguments, env=env)
    try:
        return await process.wait()
    finally:
        if process.returncode is None:
            process.terminate()
            try:
                await asyncio.wait_for(process.wait(), 5)
            except TimeoutError:
                process.kill()
                await process.wait()
