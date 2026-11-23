"""Produce BGE-M3 dense vectors using a process-owned, loopback-only llama.cpp server."""
import atexit
from functools import lru_cache
import os
from pathlib import Path
import shutil
import socket
from tempfile import TemporaryDirectory
from threading import Lock
import tomllib

from packages.protocol.contracts.paths import application_home

from .embedding import LlamaServer
from .runtime import discover_model_config

MODEL_SHA256 = "daec91ffb5dd0c27411bd71f29932917c49cf529a641d0168496c3a501e3062c"
DIMENSIONS = 1024


def _server_executable() -> str:
    explicit = os.getenv("SENNMEM_LLAMA_SERVER")
    if explicit:
        path = shutil.which(os.path.expanduser(explicit))
        if path is None:
            raise FileNotFoundError("SENNMEM_LLAMA_SERVER does not name an executable llama-server.")
        return str(Path(path).resolve())

    config = discover_model_config(application_home())
    if config is not None:
        with config.open("rb") as stream:
            configured = tomllib.load(stream).get("embedding", {}).get("server")
        if configured:
            # A relative executable path is resolved beside the operator’s private configuration.
            path = config.parent / Path(configured).expanduser()
            if path.is_file() and os.access(path, os.X_OK):
                return str(path.resolve())
    path = shutil.which("llama-server")
    if path is None:
        raise FileNotFoundError("Install llama-server on PATH or set SENNMEM_LLAMA_SERVER to its executable.")
    return str(Path(path).resolve())


class LocalEncoder:
    def __init__(self, executable, model):
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            port = listener.getsockname()[1]
        self.state = TemporaryDirectory(prefix="angela-bge-")
        settings = {
            "enabled": True, "name": "bge-m3", "server": executable, "model_path": str(model),
            "base_url": f"http://127.0.0.1:{port}", "pooling": "cls", "context_tokens": 8192,
            "gpu_layers": int(os.environ.get("SENNMEM_BGE_GPU_LAYERS", "99")), "timeout": 120,
        }
        self.server = LlamaServer(settings, self.state.name, process_owned=True)
        try:
            record = self.server.start()
            if record["model_sha256"] != MODEL_SHA256:
                raise ValueError("The GGUF weights do not match the pinned BAAI/bge-m3 FP16 model.")
        except BaseException:
            try:
                self.server.stop()
            finally:
                self.state.cleanup()
            raise
        atexit.register(self.close)

    def close(self):
        try:
            self.server.stop()
        finally:
            self.state.cleanup()

    def encode(self, texts):
        """BGE-M3 uses the same unprefixed input convention for nodes and questions."""
        rows = self.server.client.embed(texts)
        if rows.shape != (len(texts), DIMENSIONS):
            raise ValueError("BGE-M3 must return one 1,024-dimensional dense vector per input.")
        return rows


_lock = Lock()


@lru_cache(maxsize=1)
def _load(executable, model, signature):
    return LocalEncoder(executable, model)


def encoder():
    location = os.environ.get("SENNMEM_PQ16_MODEL", "data/models/bge-m3/bge-m3-FP16.gguf")
    model = (application_home() / Path(location).expanduser()).resolve()
    if not model.is_file():
        raise FileNotFoundError(f"Missing BGE-M3 GGUF model at {model}. See README.md for setup.")
    stat = model.stat()
    with _lock:
        instance = _load(_server_executable(), model, (stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns))
    return instance, "bge-m3-cls-l2-1024:" + MODEL_SHA256
