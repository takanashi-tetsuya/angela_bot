"""Fail-closed Python wrapper around the vendored ``codex-linux-sandbox`` helper.

This module builds the three-layer tagged permission profile JSON exclusively
from Gateway-validated writable roots (never from model-supplied profile JSON),
verifies the helper binary's path, ownership, permissions, and pinned SHA-256
before execution, scrubs the child environment, and enforces hard wall-clock
timeout and combined stdout/stderr output limits.

Phase 1 posture:
- Read-only minimal system view + declared writable roots only.
- Network is unconditionally ``"restricted"`` (no direct network access).
- Private ``.angela-recovery`` directories inside writable roots are masked
  with ``"access": "none"``.
- Production defaults are fail-closed: helper must be root-owned, non-writable,
  named ``codex-linux-sandbox``, outside all writable roots, and match a pinned
  SHA-256 digest.
"""
from __future__ import annotations

from contextlib import ExitStack
from dataclasses import dataclass
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import selectors
import signal
import stat
import subprocess
from time import monotonic
from typing import Iterable, Sequence

from .managed_proxy import ManagedAllowlistProxy, ProxyPolicyError, validate_allowed_domains

HELPER_BASENAME = "codex-linux-sandbox"
DEFAULT_HELPER_PATH = Path("/usr/local/lib/angela/codex-linux-sandbox")
DEFAULT_HELPER_SHA256_PATH = Path("/usr/local/lib/angela/codex-linux-sandbox.sha256")

ENV_HELPER_BIN = "ANGELA_SANDBOX_HELPER_BIN"
ENV_HELPER_SHA256 = "ANGELA_SANDBOX_HELPER_SHA256"
ENV_NO_PROC = "ANGELA_SANDBOX_NO_PROC"

DEFAULT_TIMEOUT_SECONDS = 30.0
MAX_TIMEOUT_SECONDS = 120.0
DEFAULT_MAX_OUTPUT_BYTES = 32 * 1024
MIN_OUTPUT_BYTES = 256
MAX_OUTPUT_BYTES = 256 * 1024

SCRUBBED_PATH = "/usr/sbin:/usr/bin:/sbin:/bin"
EXIT_CODE_OUTPUT_LIMIT = 122
EXIT_CODE_TIMEOUT = 124

_SHA256_RE = re.compile(r"^[0-9a-f]{64}\Z")
_MINIMAL_READ_PREFIXES = (
    Path("/usr"),
    Path("/bin"),
    Path("/sbin"),
    Path("/lib"),
    Path("/lib64"),
)
_FORBIDDEN_EXACT_ROOTS = frozenset(
    {
        Path("/"),
        Path("/tmp"),
        Path("/var"),
        Path("/var/tmp"),
        Path("/home"),
        Path("/opt"),
        Path("/srv"),
        Path("/mnt"),
        Path("/media"),
    }
)
_FORBIDDEN_TREE_PREFIXES = (
    Path("/etc"),
    Path("/usr"),
    Path("/bin"),
    Path("/sbin"),
    Path("/lib"),
    Path("/lib64"),
    Path("/proc"),
    Path("/sys"),
    Path("/dev"),
    Path("/boot"),
    Path("/root"),
    Path("/run"),
)
_RECOVERY_DIR_NAME = ".angela-recovery"
_MAX_RECOVERY_WALK_DEPTH = 6


class SandboxError(RuntimeError):
    """Base error for Codex-style sandbox failures."""


class SandboxConfigurationError(SandboxError):
    """Raised when the helper binary, digest pin, or configuration fails verification."""


class SandboxPolicyError(SandboxError):
    """Raised when declared writable roots, working directory, or argv violate policy."""


@dataclass(frozen=True, slots=True)
class VerifiedHelper:
    """Verified ``codex-linux-sandbox`` executable metadata."""

    path: Path
    sha256: str
    require_root_helper: bool


@dataclass(frozen=True, slots=True)
class CodexSandboxConfig:
    """Immutable configuration for invoking ``codex-linux-sandbox``."""

    helper_path: Path = DEFAULT_HELPER_PATH
    expected_sha256: str | None = None
    no_proc: bool = False
    require_root_helper: bool = True
    default_timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS
    default_max_output_bytes: int = DEFAULT_MAX_OUTPUT_BYTES

    @classmethod
    def from_env(cls) -> CodexSandboxConfig:
        raw_bin = os.getenv(ENV_HELPER_BIN, "").strip()
        helper_path = Path(raw_bin) if raw_bin else DEFAULT_HELPER_PATH
        raw_sha = os.getenv(ENV_HELPER_SHA256, "").strip().lower() or None
        no_proc = os.getenv(ENV_NO_PROC, "").strip().lower() in {"1", "true", "yes"}
        return cls(
            helper_path=helper_path,
            expected_sha256=raw_sha,
            no_proc=no_proc,
            require_root_helper=True,
        )


@dataclass(frozen=True, slots=True)
class SandboxResult:
    """Typed execution outcome returned to Gateway callers."""

    argv: tuple[str, ...]
    stdout: str
    stderr: str
    exit_code: int
    timed_out: bool
    output_truncated: bool
    duration_ms: int
    writable_roots: tuple[str, ...]
    working_dir: str
    network_mode: str = "restricted"
    allowed_domains: tuple[str, ...] = ()
    proxy_summary: dict[str, object] | None = None


def _is_under(path: Path, prefix: Path) -> bool:
    try:
        path.relative_to(prefix)
        return True
    except ValueError:
        return False


def _validate_no_symlinks_in_chain(path: Path, *, label: str) -> None:
    """Reject any symlink component from ``/`` down to ``path``."""
    current = Path("/")
    for part in path.parts[1:]:
        current = current / part
        try:
            st = os.lstat(current)
        except FileNotFoundError:
            raise SandboxPolicyError(f"{label} does not exist: {current}") from None
        except OSError as exc:
            raise SandboxPolicyError(f"Cannot inspect {label} ({current}): {exc}") from None
        if stat.S_ISLNK(st.st_mode):
            raise SandboxPolicyError(f"{label} must not contain symlinks: {current}")


def validate_writable_root(
    raw_path: str | Path,
    *,
    home_dir: Path | None = None,
    expected_uid: int | None = None,
) -> Path:
    """Validate one Gateway-declared writable root directory.

    Enforces:
    - absolute path with no ``..`` or hidden (``.*``) components;
    - no symlinks anywhere along the path;
    - not ``/``, system directories, ``$HOME``, or any parent of ``$HOME``;
    - existing directory owned by the operator running Angela.
    """
    if not isinstance(raw_path, (str, Path)):
        raise SandboxPolicyError("Writable root must be a path")
    text = str(raw_path)
    if not text or "\x00" in text:
        raise SandboxPolicyError("Writable root contains invalid characters")

    path = Path(text)
    if not path.is_absolute():
        raise SandboxPolicyError(f"Writable root must be absolute: {text}")
    if ".." in path.parts or "." in path.parts:
        raise SandboxPolicyError(f"Writable root must not contain relative segments: {text}")

    for part in path.parts[1:]:
        if part.startswith("."):
            raise SandboxPolicyError(f"Hidden paths are not allowed as writable roots: {text}")

    if path in _FORBIDDEN_EXACT_ROOTS:
        raise SandboxPolicyError(f"Path is too broad to be a writable root: {path}")
    for prefix in _FORBIDDEN_TREE_PREFIXES:
        if _is_under(path, prefix):
            raise SandboxPolicyError(f"System path cannot be a writable root: {path}")

    resolved_home = (home_dir if home_dir is not None else Path.home()).resolve()
    if path == resolved_home or path in resolved_home.parents:
        raise SandboxPolicyError(f"Home directory or its parents cannot be a writable root: {path}")

    _validate_no_symlinks_in_chain(path, label="Writable root")

    try:
        st = os.lstat(path)
    except OSError as exc:
        raise SandboxPolicyError(f"Cannot stat writable root {path}: {exc}") from None

    if not stat.S_ISDIR(st.st_mode):
        raise SandboxPolicyError(f"Writable root must be a directory: {path}")

    uid = os.getuid() if expected_uid is None else expected_uid
    if st.st_uid != uid:
        raise SandboxPolicyError(f"Writable root must be owned by the current operator: {path}")

    return path


def validate_writable_roots(
    roots: Sequence[str | Path],
    *,
    home_dir: Path | None = None,
    expected_uid: int | None = None,
) -> tuple[Path, ...]:
    """Validate and deduplicate a non-empty sequence of declared writable roots."""
    if not roots:
        raise SandboxPolicyError("At least one writable root must be declared")
    validated: list[Path] = []
    seen: set[Path] = set()
    for item in roots:
        root = validate_writable_root(item, home_dir=home_dir, expected_uid=expected_uid)
        if root not in seen:
            seen.add(root)
            validated.append(root)
    return tuple(validated)


def validate_working_dir(cwd: str | Path | None, writable_roots: Sequence[Path]) -> Path:
    """Validate that the sandbox working directory sits inside a declared writable root."""
    if not writable_roots:
        raise SandboxPolicyError("At least one writable root is required")
    if cwd is None:
        return writable_roots[0]
    if not isinstance(cwd, (str, Path)):
        raise SandboxPolicyError("Working directory must be a path")
    text = str(cwd)
    if not text or "\x00" in text:
        raise SandboxPolicyError("Working directory contains invalid characters")

    path = Path(text)
    if not path.is_absolute():
        raise SandboxPolicyError(f"Working directory must be absolute: {text}")
    if ".." in path.parts or "." in path.parts:
        raise SandboxPolicyError(f"Working directory must not contain relative segments: {text}")
    for part in path.parts[1:]:
        if part.startswith("."):
            raise SandboxPolicyError(f"Hidden working directories are not allowed: {text}")

    if not any(_is_under(path, root) for root in writable_roots):
        raise SandboxPolicyError("Working directory must be inside a declared writable root")

    _validate_no_symlinks_in_chain(path, label="Working directory")
    st = os.lstat(path)
    if not stat.S_ISDIR(st.st_mode):
        raise SandboxPolicyError(f"Working directory must be a directory: {path}")
    return path


def _parse_sha256_file(path: Path, *, require_root_owner: bool) -> str:
    try:
        st = os.lstat(path)
    except OSError as exc:
        raise SandboxConfigurationError(f"Unable to inspect digest file {path}: {exc}") from None
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        raise SandboxConfigurationError(f"Digest file must be a regular non-symlink file: {path}")
    if require_root_owner and st.st_uid != 0:
        raise SandboxConfigurationError(f"Digest file must be owned by root: {path}")
    if st.st_mode & 0o022:
        raise SandboxConfigurationError(f"Digest file must not be group/world writable: {path}")
    try:
        content = path.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError) as exc:
        raise SandboxConfigurationError(f"Unable to read digest file {path}: {exc}") from None
    if not content:
        raise SandboxConfigurationError(f"Digest file is empty: {path}")
    first_token = content.splitlines()[0].strip().split()[0].lower()
    if not _SHA256_RE.fullmatch(first_token):
        raise SandboxConfigurationError(f"Malformed SHA-256 in digest file {path}")
    return first_token


def _resolve_expected_sha256(
    helper_path: Path,
    expected_sha256: str | None,
    *,
    require_root_helper: bool,
) -> str:
    if expected_sha256 is not None:
        digest = expected_sha256.strip().lower()
        if not _SHA256_RE.fullmatch(digest):
            raise SandboxConfigurationError("Configured helper SHA-256 must be 64 lowercase hex characters")
        return digest

    sidecar = Path(str(helper_path) + ".sha256")
    if sidecar.exists() or sidecar.is_symlink():
        return _parse_sha256_file(sidecar, require_root_owner=require_root_helper)

    raise SandboxConfigurationError(
        f"Helper SHA-256 pin is required (set {ENV_HELPER_SHA256} or install {sidecar})"
    )


def compute_file_sha256(path: Path) -> str:
    """Compute SHA-256 hex digest of a regular file without following a final symlink."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        with os.fdopen(fd, "rb") as handle:
            return hashlib.file_digest(handle, "sha256").hexdigest()
    except OSError as exc:
        raise SandboxConfigurationError(f"Unable to hash helper binary {path}: {exc}") from None


def verify_helper(
    helper_path: str | Path = DEFAULT_HELPER_PATH,
    *,
    expected_sha256: str | None = None,
    require_root_helper: bool = True,
    writable_roots: Sequence[Path] = (),
) -> VerifiedHelper:
    """Fail-closed verification of the ``codex-linux-sandbox`` executable."""
    path = Path(helper_path)
    if not path.is_absolute():
        raise SandboxConfigurationError(f"Sandbox helper path must be absolute: {path}")
    if ".." in path.parts or "." in path.parts:
        raise SandboxConfigurationError(f"Sandbox helper path must be normalized: {path}")
    if path.name != HELPER_BASENAME:
        raise SandboxConfigurationError(
            f"Sandbox helper filename must be exactly {HELPER_BASENAME!r}, got {path.name!r}"
        )

    # Check every path component from / down to the binary for symlinks and (in strict mode)
    # root ownership + non-writability so an unprivileged user cannot swap the executable.
    current = Path("/")
    parts = path.parts[1:]
    for idx, part in enumerate(parts):
        current = current / part
        is_target = idx == len(parts) - 1
        try:
            st = os.lstat(current)
        except FileNotFoundError:
            raise SandboxConfigurationError(
                f"Sandbox helper path does not exist: {current}"
            ) from None
        except OSError as exc:
            raise SandboxConfigurationError(
                f"Cannot inspect sandbox helper path {current}: {exc}"
            ) from None

        if stat.S_ISLNK(st.st_mode):
            raise SandboxConfigurationError(f"Sandbox helper path must not use symlinks: {current}")

        if is_target:
            if not stat.S_ISREG(st.st_mode):
                raise SandboxConfigurationError(f"Sandbox helper must be a regular file: {current}")
            if st.st_mode & 0o022:
                raise SandboxConfigurationError(
                    f"Sandbox helper must not be group/world writable: {current}"
                )
            if require_root_helper:
                if st.st_uid != 0:
                    raise SandboxConfigurationError(
                        f"Sandbox helper must be owned by root (uid 0): {current}"
                    )
            else:
                if st.st_uid not in (0, os.getuid()):
                    raise SandboxConfigurationError(
                        f"Sandbox helper must be owned by root or current operator: {current}"
                    )
        else:
            if not stat.S_ISDIR(st.st_mode):
                raise SandboxConfigurationError(f"Expected directory component: {current}")
            if require_root_helper:
                if st.st_uid != 0:
                    raise SandboxConfigurationError(
                        f"Sandbox helper ancestor directory must be owned by root: {current}"
                    )
                if st.st_mode & 0o022:
                    raise SandboxConfigurationError(
                        f"Sandbox helper ancestor directory must not be group/world writable: {current}"
                    )

    if not os.access(path, os.X_OK):
        raise SandboxConfigurationError(f"Sandbox helper is not executable: {path}")

    for root in writable_roots:
        if _is_under(path, root) or _is_under(root, path.parent):
            raise SandboxConfigurationError(
                f"Sandbox helper {path} must not overlap declared writable root {root}"
            )

    pinned_digest = _resolve_expected_sha256(
        path,
        expected_sha256,
        require_root_helper=require_root_helper,
    )
    actual_digest = compute_file_sha256(path)
    if not hmac.compare_digest(actual_digest, pinned_digest):
        raise SandboxConfigurationError(
            f"Sandbox helper SHA-256 mismatch for {path}: expected {pinned_digest}, got {actual_digest}"
        )

    return VerifiedHelper(
        path=path,
        sha256=actual_digest,
        require_root_helper=require_root_helper,
    )


def _discover_recovery_dirs(root: Path) -> list[Path]:
    """Find ``.angela-recovery`` directories inside a writable root without following symlinks."""
    discovered: list[Path] = [root / _RECOVERY_DIR_NAME]
    seen: set[Path] = {discovered[0]}

    def _walk(directory: Path, depth: int) -> None:
        if depth > _MAX_RECOVERY_WALK_DEPTH:
            return
        try:
            with os.scandir(directory) as it:
                for entry in it:
                    try:
                        if entry.is_symlink():
                            continue
                        if not entry.is_dir(follow_symlinks=False):
                            continue
                    except OSError:
                        continue
                    child = Path(entry.path)
                    if entry.name == _RECOVERY_DIR_NAME:
                        if child not in seen:
                            seen.add(child)
                            discovered.append(child)
                        continue
                    if entry.name.startswith("."):
                        continue
                    _walk(child, depth + 1)
        except OSError:
            return

    _walk(root, 0)
    return discovered


def build_permission_profile(
    writable_roots: Sequence[Path],
    *,
    helper_path: Path | None = None,
) -> dict[str, object]:
    """Build the three-layer tagged permission profile JSON object for ``codex-linux-sandbox``.

    This profile is generated exclusively by Gateway and must never be constructed
    from or exposed to model inputs.
    """
    if not writable_roots:
        raise SandboxPolicyError("Permission profile requires at least one writable root")

    entries: list[dict[str, object]] = [
        {
            "path": {"type": "special", "value": {"kind": "minimal"}},
            "access": "read",
        }
    ]

    # When the verified helper sits outside the minimal platform read-only roots
    # (e.g., /opt or an unprivileged test build path), bind ONLY the helper file
    # itself read-only so bwrap can execute the inner seccomp stage.
    if helper_path is not None and not any(_is_under(helper_path, p) for p in _MINIMAL_READ_PREFIXES):
        entries.append(
            {
                "path": {"type": "path", "path": str(helper_path)},
                "access": "read",
            }
        )

    for root in writable_roots:
        entries.append(
            {
                "path": {"type": "path", "path": str(root)},
                "access": "write",
            }
        )
        for recovery_dir in _discover_recovery_dirs(root):
            entries.append(
                {
                    "path": {"type": "path", "path": str(recovery_dir)},
                    "access": "none",
                }
            )

    return {
        "type": "managed",
        "file_system": {
            "type": "restricted",
            "entries": entries,
        },
        "network": "restricted",
    }


def scrubbed_environment(*, proxy_url: str | None = None) -> dict[str, str]:
    """Return a minimal environment stripped of host credentials, proxies, and HOME.

    When ``proxy_url`` is provided for managed-proxy mode, sets only the loopback
    proxy variables that ``codex-linux-sandbox`` rewrites inside the netns.
    """
    env = {
        "PATH": SCRUBBED_PATH,
        "LC_ALL": "C.UTF-8",
        "LANG": "C.UTF-8",
        "HOME": "/nonexistent",
    }
    if proxy_url is not None:
        env.update(
            {
                "HTTP_PROXY": proxy_url,
                "HTTPS_PROXY": proxy_url,
                "ALL_PROXY": proxy_url,
                "http_proxy": proxy_url,
                "https_proxy": proxy_url,
                "all_proxy": proxy_url,
                "NO_PROXY": "",
                "no_proxy": "",
            }
        )
    return env


def _validate_command_argv(argv: Sequence[str]) -> tuple[str, ...]:
    if not argv or isinstance(argv, (str, bytes)):
        raise SandboxPolicyError("Command argv must be a non-empty sequence of strings")
    result: list[str] = []
    for index, item in enumerate(argv):
        if not isinstance(item, str) or "\x00" in item:
            raise SandboxPolicyError(f"Invalid command argument at index {index}")
        if index == 0 and not item:
            raise SandboxPolicyError("Command executable cannot be empty")
        result.append(item)
    return tuple(result)


class CodexSandboxRunner:
    """Runs commands under ``codex-linux-sandbox`` with strict Gateway-enforced boundaries."""

    def __init__(self, config: CodexSandboxConfig | None = None) -> None:
        self.config = config if config is not None else CodexSandboxConfig.from_env()
        if not (0 < self.config.default_timeout_seconds <= MAX_TIMEOUT_SECONDS):
            raise SandboxConfigurationError(
                f"default_timeout_seconds must be within (0, {MAX_TIMEOUT_SECONDS}]"
            )
        if not (MIN_OUTPUT_BYTES <= self.config.default_max_output_bytes <= MAX_OUTPUT_BYTES):
            raise SandboxConfigurationError(
                f"default_max_output_bytes must be within [{MIN_OUTPUT_BYTES}, {MAX_OUTPUT_BYTES}]"
            )

    def verify(self, *, writable_roots: Sequence[Path] = ()) -> VerifiedHelper:
        """Verify helper binary integrity, ownership, and SHA-256 pin (fail-closed)."""
        return verify_helper(
            self.config.helper_path,
            expected_sha256=self.config.expected_sha256,
            require_root_helper=self.config.require_root_helper,
            writable_roots=writable_roots,
        )

    def run(
        self,
        argv: Sequence[str],
        *,
        writable_roots: Sequence[str | Path],
        cwd: str | Path | None = None,
        allowed_domains: Sequence[str] = (),
        managed_proxy: ManagedAllowlistProxy | None = None,
        timeout_seconds: float | None = None,
        max_output_bytes: int | None = None,
        stdin_data: bytes = b"",
    ) -> SandboxResult:
        """Execute ``argv`` inside the verified ``codex-linux-sandbox`` helper."""
        command = _validate_command_argv(argv)
        timeout = (
            self.config.default_timeout_seconds
            if timeout_seconds is None
            else float(timeout_seconds)
        )
        if not (0 < timeout <= MAX_TIMEOUT_SECONDS):
            raise SandboxPolicyError(f"timeout_seconds must be within (0, {MAX_TIMEOUT_SECONDS}]")

        output_limit = (
            self.config.default_max_output_bytes
            if max_output_bytes is None
            else int(max_output_bytes)
        )
        if not (MIN_OUTPUT_BYTES <= output_limit <= MAX_OUTPUT_BYTES):
            raise SandboxPolicyError(
                f"max_output_bytes must be within [{MIN_OUTPUT_BYTES}, {MAX_OUTPUT_BYTES}]"
            )

        if not isinstance(stdin_data, (bytes, bytearray)):
            raise SandboxPolicyError("stdin_data must be bytes")
        pending_stdin = bytes(stdin_data)

        try:
            validated_domains = validate_allowed_domains(allowed_domains)
        except ProxyPolicyError as exc:
            raise SandboxPolicyError(str(exc)) from None

        if managed_proxy is not None:
            if not validated_domains:
                raise SandboxPolicyError("Cannot attach a managed proxy with an empty domain allowlist")
            if managed_proxy.allowed_domains != validated_domains:
                raise SandboxPolicyError("Managed proxy allowlist does not match declared allowed_domains")

        validated_roots = validate_writable_roots(writable_roots)
        working_dir = validate_working_dir(cwd, validated_roots)
        verified = self.verify(writable_roots=validated_roots)

        profile = build_permission_profile(validated_roots, helper_path=verified.path)
        profile_json = json.dumps(profile, separators=(",", ":"), ensure_ascii=True)

        use_managed_proxy = bool(validated_domains)
        network_mode = "managed_proxy" if use_managed_proxy else "restricted"
        active_proxy: ManagedAllowlistProxy | None = None

        with ExitStack() as stack:
            proxy_url: str | None = None
            if use_managed_proxy:
                active_proxy = (
                    managed_proxy
                    if managed_proxy is not None
                    else ManagedAllowlistProxy(validated_domains)
                )
                stack.enter_context(active_proxy)
                proxy_url = active_proxy.url

            helper_argv: list[str] = [
                str(verified.path),
                "--sandbox-policy-cwd",
                str(working_dir),
                "--command-cwd",
                str(working_dir),
                "--permission-profile",
                profile_json,
            ]
            if use_managed_proxy:
                helper_argv.extend(["--managed-network", "{}"])
            if self.config.no_proc:
                helper_argv.append("--no-proc")
            helper_argv.append("--")
            helper_argv.extend(command)

            start = monotonic()
            deadline = start + timeout
            stdout_buf = bytearray()
            stderr_buf = bytearray()
            total_bytes = 0
            timed_out = False
            output_truncated = False

            proc = subprocess.Popen(
                helper_argv,
                env=scrubbed_environment(proxy_url=proxy_url),
                cwd=str(working_dir),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                start_new_session=True,
                close_fds=True,
                bufsize=0,
            )

            try:
                assert proc.stdin is not None
                assert proc.stdout is not None
                assert proc.stderr is not None

                with selectors.DefaultSelector() as selector:
                    selector.register(proc.stdout, selectors.EVENT_READ, data="stdout")
                    selector.register(proc.stderr, selectors.EVENT_READ, data="stderr")
                    if pending_stdin:
                        os.set_blocking(proc.stdin.fileno(), False)
                        selector.register(proc.stdin, selectors.EVENT_WRITE, data="stdin")
                    else:
                        proc.stdin.close()

                    while selector.get_map():
                        remaining = deadline - monotonic()
                        if remaining <= 0:
                            timed_out = True
                            break
                        events = selector.select(remaining)
                        if not events:
                            if monotonic() >= deadline:
                                timed_out = True
                                break
                            continue

                        for key, _ in events:
                            stream = key.data
                            if stream == "stdin":
                                try:
                                    written = os.write(proc.stdin.fileno(), pending_stdin[:4096])
                                    pending_stdin = pending_stdin[written:]
                                except BlockingIOError:
                                    continue
                                except BrokenPipeError:
                                    pending_stdin = b""
                                if not pending_stdin:
                                    selector.unregister(proc.stdin)
                                    proc.stdin.close()
                                continue

                            fd = key.fileobj.fileno()
                            chunk = os.read(fd, 4096)
                            if not chunk:
                                selector.unregister(key.fileobj)
                                continue

                            remaining_budget = output_limit - total_bytes
                            target_buf = stdout_buf if stream == "stdout" else stderr_buf
                            if len(chunk) > remaining_budget:
                                if remaining_budget > 0:
                                    target_buf.extend(chunk[:remaining_budget])
                                    total_bytes += remaining_budget
                                output_truncated = True
                                break

                            target_buf.extend(chunk)
                            total_bytes += len(chunk)

                        if output_truncated:
                            break

                if timed_out or output_truncated:
                    _kill_process_group(proc)
                    exit_code = EXIT_CODE_TIMEOUT if timed_out else EXIT_CODE_OUTPUT_LIMIT
                else:
                    remaining = max(0.0, deadline - monotonic())
                    try:
                        exit_code = proc.wait(timeout=remaining)
                    except subprocess.TimeoutExpired:
                        timed_out = True
                        _kill_process_group(proc)
                        exit_code = EXIT_CODE_TIMEOUT
            finally:
                if proc.poll() is None:
                    _kill_process_group(proc)
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    pass
                for pipe in (proc.stdin, proc.stdout, proc.stderr):
                    if pipe is not None and not pipe.closed:
                        try:
                            pipe.close()
                        except OSError:
                            pass

            proxy_summary = active_proxy.summary() if active_proxy is not None else None

        duration_ms = int((monotonic() - start) * 1000)
        return SandboxResult(
            argv=command,
            stdout=stdout_buf.decode("utf-8", errors="replace"),
            stderr=stderr_buf.decode("utf-8", errors="replace"),
            exit_code=exit_code,
            timed_out=timed_out,
            output_truncated=output_truncated,
            duration_ms=duration_ms,
            writable_roots=tuple(str(r) for r in validated_roots),
            working_dir=str(working_dir),
            network_mode=network_mode,
            allowed_domains=validated_domains,
            proxy_summary=proxy_summary,
        )


def _kill_process_group(proc: subprocess.Popen[bytes]) -> None:
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    except PermissionError:
        try:
            proc.kill()
        except ProcessLookupError:
            pass
