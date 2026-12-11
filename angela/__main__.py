"""angela run | console | desktop | check | setup | migrate"""
from __future__ import annotations

import argparse
import asyncio
import importlib.util
import shutil
import subprocess
import sys
from pathlib import Path

from angela.config import Config, default_home, load_config
from angela.infra.logging import setup as setup_logging

EXTRA_MODULES = {"telegram": "telegram", "qq": "qqbot_agent_sdk", "discord": "discord", "slack": "slack_bolt",
                 "teams": "microsoft_teams", "lark": "lark_channel", "wecom": "aibot", "dingtalk": "dingtalk_stream",
                 "line": "linebot", "whatsapp": "aiohttp", "messenger": "aiohttp", "google_chat": "google",
                 "xmpp": "slixmpp", "matrix": "nio"}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="angela", description="Angela, a personal assistant.")
    parser.add_argument("--home", type=Path, help="folder with config.toml (default: $ANGELA_HOME or the current folder)")
    parser.add_argument("--verbose", action="store_true")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("run", help="run Angela on the enabled chat platforms")
    commands.add_parser("console", help="chat in this terminal (platforms keep running)")
    commands.add_parser("desktop", help="open the desktop body (platforms keep running)")
    commands.add_parser("check", help="check the configuration and what is installed")
    commands.add_parser("setup", help="create config files and the data folder; pull the sandbox image")
    migrate = commands.add_parser("migrate", help="import the conversation and scheduled work of the old bot (stop Angela first)")
    migrate.add_argument("old_home", type=Path, help="folder of the old bot (the one with data/recent_context.sqlite)")
    migrate.add_argument("--dry-run", action="store_true", help="only count what would be imported")
    options = parser.parse_args(argv)
    setup_logging("DEBUG" if options.verbose else "INFO")
    home = (options.home or default_home()).resolve()
    if options.command == "setup":
        return setup(home)
    config = load_config(home)
    if options.command == "check":
        return check(config)
    if options.command == "migrate":
        from angela.migrate import migrate as run_migration

        report = run_migration(config, options.old_home, dry_run=options.dry_run)
        print("\n".join(report.lines(options.dry_run)))
        return 1 if report.problems else 0
    return run(config, console=options.command == "console", desktop=options.command == "desktop")


def run(config: Config, *, console: bool, desktop: bool) -> int:
    from angela.app import build, serve
    from angela.local.servers import local_models

    binary = None
    if config.managed_models or desktop:
        from angela.local.media import prepare
        binary = prepare(config, desktop=desktop)
    try:
        with local_models(config, binary) as active:
            return asyncio.run(serve(build(active), console=console, desktop=desktop))
    except KeyboardInterrupt:
        return 130


def setup(home: Path, *, template: str = "config.example.toml", pull: bool = True) -> int:
    for example, target in ((template, "config.toml"), (".env.example", ".env")):
        source, destination = home / example, home / target
        if not destination.exists() and source.is_file():
            shutil.copy2(source, destination)
            if target == ".env":
                destination.chmod(0o600)
            print(f"created {destination}")
    (home / "data").mkdir(exist_ok=True)
    try:
        config = load_config(home)
    except Exception as exc:  # noqa: BLE001
        print(f"edit config.toml next: {exc}")
        return 1
    if pull and config.sandbox.enabled:
        if shutil.which(config.sandbox.podman) is None:
            print("the sandbox is enabled but podman is not installed")
            return 1
        print(f"pulling {config.sandbox.image}")
        return subprocess.call([config.sandbox.podman, "pull", config.sandbox.image])
    return 0


def check(config) -> int:
    problems = 0
    print(f"home: {config.home}")
    for task in ("chat", "fast", "memory", "guardian", "vision"):
        print(f"model {task}: " + " -> ".join(f"{r.model} @ {r.base_url}" for r in config.models.chain(task)))
    print(f"embedder: {config.memory.embedder.model} ({config.memory.embedder.dims} dims)")
    if config.sandbox.enabled:
        found = shutil.which(config.sandbox.podman)
        print(f"sandbox: podman {'found' if found else 'MISSING'}, image {config.sandbox.image}")
        problems += not found
    for name in config.platforms.enabled:
        key = name.replace("-", "_")
        module = EXTRA_MODULES.get(key)
        installed = module is not None and importlib.util.find_spec(module) is not None
        print(f"platform {name}: {'ok' if installed else 'MISSING, install angela[' + name + ']'}")
        problems += not installed
        if not config.owner.ids.get(key):
            print(f"  no owner id for {name}: add it under [owner.ids] or Angela will ignore every message there")
            problems += 1
    for name, library in config.memory.libraries.items():
        path = config.path(library.path)
        found = path.exists() and not path.is_symlink()
        print(f"library {name}: {'ok' if found else 'MISSING'}")
        problems += not found
    if config.voice.engine != "off" or config.voice.microphone:
        from angela.voice import build_engine, build_recognizer

        for label, part in (("voice", build_engine(config)), ("microphone", build_recognizer(config))):
            if part is not None:
                problem = part.problem()
                print(f"{label}: {problem or 'ok'}")
                problems += problem is not None
        if config.voice.resident_qwen:
            from angela.local.media import worker_binary
            mode = "resident worker ready" if shutil.which(str(worker_binary(config.home))) else "build on desktop start"
            print(f"Qwen3-TTS: {mode}")
    if config.perception.enabled:
        vision = config.models.chain("vision")
        capture = config.perception.capture[:1] or ["spectacle", "grim"]
        tools = [name for name in capture if shutil.which(name)]
        print("screen: vision " + (" -> ".join(r.model for r in vision) or "MISSING (set vision = true on a route)")
              + ", capture " + (", ".join(tools) or "MISSING"))
        problems += not vision or not tools
    print("owner ids: " + (", ".join(f"{k}={len(v)}" for k, v in config.owner.ids.items()) or "none"))
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
