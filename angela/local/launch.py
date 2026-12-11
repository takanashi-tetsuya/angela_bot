"""Second stage of ./start, running inside the locked Python environment."""
import asyncio
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

from angela.__main__ import check, run, setup
from angela.config import load_config
from angela.infra.logging import setup as setup_logging

from .media import prepare


def launch(opts: SimpleNamespace) -> int:
    home = Path.cwd()
    os.environ["ANGELA_HOME"] = str(home)
    os.environ["PATH"] = str(Path(sys.executable).parent) + os.pathsep + os.environ["PATH"]
    if not (home / "config.toml").exists() or not (home / ".env").exists():
        if setup(home, template="config.local.toml", pull=False):
            return 1
    config = load_config(home)
    desktop = not opts.bot and not opts.console
    if desktop:
        config = config.model_copy(update={
            "desktop": config.desktop.model_copy(update={"godot": os.environ["GODOT_BIN"]})})
    if opts.experimental_microphone:
        config = config.model_copy(update={"voice": config.voice.model_copy(update={"microphone": True})})
    if opts.no_bot:
        config = config.model_copy(update={"platforms": config.platforms.model_copy(update={"enabled": []})})
    if opts.check:
        return check(config)
    if (opts.setup_only or (desktop and not config.managed_models)) and not (opts.no_models or opts.mock or opts.headless):
        prepare(config, desktop=desktop)
    if opts.setup_only:
        return 0
    if desktop and (opts.no_models or opts.mock or opts.headless):
        from angela.surfaces.desktop.launcher import run_godot
        print("Offline demo", flush=True)
        return asyncio.run(run_godot(config, 0, "", frames=opts.quit_after if opts.headless else None))
    if opts.bot and not config.platforms.enabled:
        raise ValueError("Set [platforms].enabled and [owner.ids] in config.toml before --bot")
    missing = [name for name in config.platforms.enabled if not config.owner.ids.get(name)]
    if missing:
        raise ValueError(f"Configure [owner.ids] for {', '.join(missing)} in config.toml")
    if opts.no_models and config.managed_models:
        raise ValueError("--no-models requires externally configured chat and embedding endpoints")
    return run(config, desktop=desktop, console=opts.console)


if __name__ == "__main__":
    setup_logging("INFO")
    try:
        sys.exit(launch(SimpleNamespace(**json.loads(sys.argv[1]))))
    except (OSError, ValueError, RuntimeError) as exc:
        raise SystemExit(f"Angela: {exc}") from None
