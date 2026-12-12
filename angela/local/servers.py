"""Local model processes live exactly as long as the assistant."""
from __future__ import annotations

import os
import secrets
import socket
import subprocess
import time
from contextlib import ExitStack, contextmanager
from pathlib import Path

import httpx

from angela.config import Config

from .assets import EMBED_MODEL, VISION_MODEL, VISION_PROJECTOR


@contextmanager
def server(binary: Path, model: Path, alias: str, flags: list[str]):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    url = f"http://127.0.0.1:{port}"
    key = secrets.token_hex(32)
    env = {k: os.environ[k] for k in ("HOME", "LANG", "PATH", "LD_LIBRARY_PATH", "CUDA_VISIBLE_DEVICES")
           if k in os.environ}
    args = [binary, "--host", "127.0.0.1", "--port", str(port), "-m", model, "--alias", alias,
            "--offline", "--no-webui", "--no-warmup", "--log-disable", "-np", "1", "-t", "4", *flags]
    # Keep embedding available while Ctrl+C flushes the memory queue.
    proc = subprocess.Popen(args, env={**env, "LLAMA_API_KEY": key}, stdin=subprocess.DEVNULL, start_new_session=True)
    try:
        deadline = time.monotonic() + 120
        with httpx.Client(trust_env=False, timeout=2) as client:
            while time.monotonic() < deadline and proc.poll() is None:
                try:
                    if client.get(url + "/health").is_success:
                        break
                except httpx.TransportError:
                    pass
                time.sleep(0.25)
            else:
                raise RuntimeError(f"Could not start {model.name} (exit {proc.poll()})")
        variable = f"ANGELA_LOCAL_{port}_KEY"
        os.environ[variable] = key
        try:
            yield {"base_url": url + "/v1", "api_key_env": variable}
        finally:
            os.environ.pop(variable, None)
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()


@contextmanager
def local_models(config: Config, binary: Path | None):
    if binary is None:
        yield config
        return
    directory = config.home / "assets/models"
    routes = dict(config.models.routes)
    memory = config.memory
    with ExitStack() as stack:
        for name, route in routes.items():
            if route.base_url == "managed":
                vision = directory / "qwen3-vl"
                flags = ["--jinja", "-c", str(route.context_window)]
                if route.vision:
                    flags.extend(["--mmproj", str(vision / VISION_PROJECTOR)])
                endpoint = stack.enter_context(server(binary, vision / VISION_MODEL, route.model, flags))
                routes[name] = route.model_copy(update=endpoint)
        if memory.embedder.base_url == "managed":
            endpoint = stack.enter_context(server(binary, directory / "embedding" / EMBED_MODEL,
                                                  memory.embedder.model, ["--embedding", "--pooling", "last", "-c", "8192"]))
            memory = memory.model_copy(update={"embedder": memory.embedder.model_copy(update=endpoint)})
        yield config.model_copy(update={"models": config.models.model_copy(update={"routes": routes}), "memory": memory})
