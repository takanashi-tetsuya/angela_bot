"""Freeze the installed CLI's bundled catalog once for a parallel build.

This is model metadata, not an entitlement check.  No auth/config file is read
by this module and the debug command's ``--bundled`` mode never refreshes the
remote catalog.  Callers opt in around a complete job; workers share the same
content-addressed file rather than starting their own discovery processes.
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import tempfile
import threading


_MAX_CATALOG_BYTES = 8 * 1024 * 1024
_LOCK = threading.RLock()
_ACTIVE: dict[tuple, tuple["BundledModelCatalog", int]] = {}


def _executable_identity(codex_path) -> tuple:
    resolved = shutil.which(os.fspath(codex_path))
    if resolved is None:
        raise ValueError("Codex executable is unavailable for bundled catalog export")
    path = Path(resolved).resolve(strict=True)
    info = path.stat()
    if not stat.S_ISREG(info.st_mode) or not os.access(path, os.X_OK):
        raise ValueError("Codex catalog exporter must be an executable regular file")
    return str(path), info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def _validate_catalog(raw: bytes, required_models: tuple[str, ...]) -> tuple[str, ...]:
    if not 0 < len(raw) <= _MAX_CATALOG_BYTES:
        raise ValueError("Bundled Codex model catalog is empty or oversized")
    try:
        value = json.loads(raw)
    except (UnicodeError, ValueError) as error:
        raise ValueError("Bundled Codex model catalog is not valid JSON") from error
    if not isinstance(value, dict) or set(value) != {"models"} or not isinstance(value["models"], list):
        raise ValueError("Bundled Codex model catalog must contain exactly a models array")
    names = []
    for model in value["models"]:
        name = model.get("slug") if isinstance(model, dict) else None
        if not isinstance(name, str) or not name or name.strip() != name or name in names:
            raise ValueError("Bundled Codex model catalog has an invalid or duplicate model slug")
        names.append(name)
    if not names or not set(required_models).issubset(names):
        raise ValueError("The exact requested model is absent from the installed bundled catalog")
    return tuple(names)


@dataclass(frozen=True)
class BundledModelCatalog:
    path: Path
    sha256: str
    size: int
    models: tuple[str, ...]
    executable_identity: tuple
    file_identity: tuple

    def metadata(self) -> dict:
        return {
            "profile": "installed-cli-bundled-catalog-v1",
            "bundled_catalog_path": str(self.path),
            "bundled_catalog_sha256": self.sha256,
            "bytes": self.size,
            "models": list(self.models),
            "executable": self.executable_identity[0],
            "export_command": "debug models --bundled",
            "catalog_policy": "explicit_local_snapshot",
            "remote_refresh_suppression": "requires_live_startup_log_verification",
        }

    def validate_file(self) -> None:
        info = self.path.lstat()
        identity = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)
        if not stat.S_ISREG(info.st_mode) or identity != self.file_identity:
            raise ValueError("The frozen bundled model catalog changed during the job")


def _export(codex_path, cache_dir, required_models: tuple[str, ...], identity: tuple) -> BundledModelCatalog:
    # A small finite local metadata command, not an inference or model-list API
    # request.  Never replace CODEX_HOME/HOME or read the user's credentials.
    try:
        result = subprocess.run([identity[0], "--no-daemon", "debug", "models", "--bundled"],
                                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, timeout=15, check=False)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise ValueError("Could not export the installed CLI's bundled catalog") from error
    if result.returncode:
        raise ValueError("The installed CLI rejected the offline bundled catalog export")
    _validate_catalog(result.stdout, required_models)
    if _executable_identity(codex_path) != identity:
        raise ValueError("The Codex executable changed while exporting its bundled catalog")
    digest = hashlib.sha256(result.stdout).hexdigest()
    directory = Path(cache_dir).resolve()
    directory.mkdir(parents=True, mode=0o700, exist_ok=True)
    target = directory / (digest + ".json")
    descriptor, temporary_name = tempfile.mkstemp(prefix='.catalog-', suffix='.tmp', dir=directory)
    temporary = Path(temporary_name)
    try:
        os.fchmod(descriptor, 0o400)
        with os.fdopen(descriptor, 'wb') as stream:
            stream.write(result.stdout)
            stream.flush()
            os.fsync(stream.fileno())
        try:
            # The complete file becomes visible atomically.  Another process
            # exporting the same binary may have published it first.
            os.link(temporary, target, follow_symlinks=False)
        except FileExistsError:
            info = target.lstat()
            if not stat.S_ISREG(info.st_mode) or target.read_bytes() != result.stdout:
                raise ValueError("The content-addressed bundled catalog cache is invalid")
    finally:
        temporary.unlink(missing_ok=True)
    info = target.lstat()
    file_identity = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)
    return BundledModelCatalog(target, digest, len(result.stdout), required_models, identity, file_identity)


@contextmanager
def use_bundled_model_catalog(codex_path, cache_dir, models):
    """Opt a complete job and its worker threads into one offline catalog.

    Different executables can be registered with an ExitStack.  Overlapping
    contexts for the same executable share one export and may only narrow the
    already-declared model set.  Unsupported exports fail before model calls.
    """
    required = tuple(sorted(set(models)))
    if not required or any(not isinstance(name, str) or not name.strip() for name in required):
        raise ValueError("At least one exact model is required for a bundled catalog")
    identity = _executable_identity(codex_path)
    with _LOCK:
        prior = _ACTIVE.get(identity)
        if prior is None:
            snapshot = _export(codex_path, cache_dir, required, identity)
            count = 1
        else:
            snapshot, count = prior
            if not set(required).issubset(snapshot.models):
                raise ValueError("A nested catalog context cannot widen the active model set")
            snapshot.validate_file()
            count += 1
        _ACTIVE[identity] = snapshot, count
    try:
        yield snapshot.metadata()
    finally:
        with _LOCK:
            current, count = _ACTIVE[identity]
            if count == 1:
                del _ACTIVE[identity]
            else:
                _ACTIVE[identity] = current, count - 1


def get_active_model_catalog(codex_path, model: str) -> BundledModelCatalog | None:
    """Return a verified snapshot without reading config or refreshing models."""
    with _LOCK:
        if not _ACTIVE:
            return None
        snapshot = _ACTIVE.get(_executable_identity(codex_path))
        if snapshot is None or model not in snapshot[0].models:
            raise ValueError("The CLI/model was not registered for this job's frozen catalog")
        snapshot[0].validate_file()
        return snapshot[0]
