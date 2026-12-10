"""Approval modes, permanent hard boundaries, and typed sandbox request/preview models."""
from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
import os
from pathlib import Path
import re
import shlex
from threading import Lock
from typing import Sequence

from .codex_sandbox import (
    DEFAULT_MAX_OUTPUT_BYTES,
    DEFAULT_TIMEOUT_SECONDS,
    MAX_OUTPUT_BYTES,
    MAX_TIMEOUT_SECONDS,
    MIN_OUTPUT_BYTES,
    SandboxPolicyError,
    validate_working_dir,
    validate_writable_roots,
)
from .managed_proxy import ProxyPolicyError, validate_allowed_domains

ENV_APPROVAL_MODE = "ANGELA_APPROVAL_MODE"


class ApprovalMode(StrEnum):
    """Operator-selected approval mode mirroring Codex."""

    MANUAL = "manual"
    AUTO_REVIEW = "auto_review"
    FULL_ACCESS = "full_access"


_MODE_ALIASES = {
    "manual": ApprovalMode.MANUAL,
    "auto_review": ApprovalMode.AUTO_REVIEW,
    "auto-review": ApprovalMode.AUTO_REVIEW,
    "full_access": ApprovalMode.FULL_ACCESS,
    "full-access": ApprovalMode.FULL_ACCESS,
}


def parse_approval_mode(raw: str | ApprovalMode | None) -> ApprovalMode:
    """Parse an approval mode string; defaults to ``MANUAL`` when unset, fail-closed on unknown values."""
    if raw is None:
        return ApprovalMode.MANUAL
    if isinstance(raw, ApprovalMode):
        return raw
    if not isinstance(raw, str):
        raise ValueError("Approval mode must be a string")
    cleaned = raw.strip().lower()
    if not cleaned:
        return ApprovalMode.MANUAL
    mode = _MODE_ALIASES.get(cleaned)
    if mode is None:
        raise ValueError(
            f"Unknown approval mode {raw!r}; expected one of: manual, auto-review, full-access"
        )
    return mode


def approval_mode_from_env() -> ApprovalMode:
    """Read the operator's configured approval mode from ``ANGELA_APPROVAL_MODE`` (fail-closed)."""
    return parse_approval_mode(os.getenv(ENV_APPROVAL_MODE))


class OperatorApprovalSettings:
    """Thread-safe operator control for reading and switching the active approval mode."""

    def __init__(self, initial_mode: ApprovalMode | str | None = None) -> None:
        self._lock = Lock()
        self._mode = (
            approval_mode_from_env()
            if initial_mode is None
            else parse_approval_mode(initial_mode)
        )

    @property
    def mode(self) -> ApprovalMode:
        with self._lock:
            return self._mode

    def set_mode(self, new_mode: ApprovalMode | str) -> tuple[ApprovalMode, ApprovalMode]:
        parsed = parse_approval_mode(new_mode)
        with self._lock:
            previous = self._mode
            self._mode = parsed
            return previous, parsed


class PermanentBoundaryViolation(SandboxPolicyError):
    """Raised when a request violates a permanent Gateway boundary (denied in all modes)."""

    def __init__(self, category: str, reason: str) -> None:
        super().__init__(f"Permanent boundary ({category}): {reason}")
        self.category = category
        self.reason = reason


_PRIVILEGE_ELEVATION_BINS = frozenset(
    {
        "sudo",
        "sudoedit",
        "su",
        "doas",
        "pkexec",
        "runuser",
        "dzdo",
        "newgrp",
        "sg",
        "setcap",
        "visudo",
        "passwd",
        "chpasswd",
    }
)

_SYSTEM_CONFIG_BINS = frozenset(
    {
        "systemctl",
        "service",
        "sysctl",
        "mount",
        "umount",
        "modprobe",
        "insmod",
        "rmmod",
        "iptables",
        "ip6tables",
        "nft",
        "ufw",
        "firewall-cmd",
        "useradd",
        "userdel",
        "usermod",
        "groupadd",
        "groupdel",
        "groupmod",
        "chown",
        "chroot",
        "reboot",
        "shutdown",
        "poweroff",
        "halt",
        "init",
        "telinit",
        "fdisk",
        "parted",
        "sfdisk",
        "losetup",
        "crontab",
        "at",
        "dpkg",
        "apt",
        "apt-get",
        "pacman",
        "yay",
        "paru",
        "dnf",
        "yum",
        "rpm",
        "zypper",
        "apk",
        "snap",
        "flatpak",
    }
)

_FILE_DELETION_BINS = frozenset(
    {
        "rm",
        "rmdir",
        "unlink",
        "shred",
        "srm",
        "wipe",
        "trash",
        "trash-put",
    }
)

_SHELL_BINS = frozenset({"sh", "bash", "dash", "zsh", "ksh", "ash", "fish"})
_PYTHON_BIN_RE = re.compile(r"^python(?:\d+(?:\.\d+)?)?\Z")
_SETUID_CHMOD_RE = re.compile(r"(?:^|,)[ugo]*\+[rwxX]*[st]|^[2467][0-7]{3}\Z")
_SHELL_SPLIT_RE = re.compile(r"(?:&&|\|\||[;|\n`])")
_PYTHON_DELETE_PATTERNS = (
    re.compile(r"\bos\s*\.\s*(?:remove|unlink|rmdir|removedirs)\s*\("),
    re.compile(r"\bshutil\s*\.\s*rmtree\s*\("),
    re.compile(r"\.\s*(?:unlink|rmdir)\s*\("),
    re.compile(r"\bsubprocess\b.*\b(?:sudo|rm|unlink|rmdir)\b"),
)


def _basename(token: str) -> str:
    return Path(token).name.lower()


def _check_single_command_tokens(tokens: Sequence[str]) -> None:
    if not tokens:
        return
    # Skip leading env/command wrappers (e.g., `env FOO=1 sudo ...`).
    idx = 0
    while idx < len(tokens):
        head = _basename(tokens[idx])
        if head in {"env", "command", "builtin", "nohup", "nice", "timeout", "time"}:
            idx += 1
            while idx < len(tokens) and (tokens[idx].startswith("-") or "=" in tokens[idx]):
                idx += 1
            continue
        if "=" in tokens[idx] and not tokens[idx].startswith("/") and idx + 1 < len(tokens):
            idx += 1
            continue
        break

    if idx >= len(tokens):
        return

    exe = _basename(tokens[idx])
    rest = tokens[idx + 1 :]

    if exe in _PRIVILEGE_ELEVATION_BINS:
        raise PermanentBoundaryViolation(
            "privilege_elevation",
            f"Privilege elevation command {exe!r} is permanently denied",
        )

    if exe in _SYSTEM_CONFIG_BINS or exe.startswith("mkfs"):
        raise PermanentBoundaryViolation(
            "system_config",
            f"System configuration command {exe!r} is permanently denied",
        )

    if exe in _FILE_DELETION_BINS:
        raise PermanentBoundaryViolation(
            "file_deletion",
            f"File deletion command {exe!r} is permanently denied",
        )

    if exe == "chmod" and any(_SETUID_CHMOD_RE.search(arg) for arg in rest):
        raise PermanentBoundaryViolation(
            "privilege_elevation",
            "Setting setuid/setgid/sticky privilege bits via chmod is permanently denied",
        )

    if exe == "dd" and any(arg.startswith("of=/dev/") for arg in rest):
        raise PermanentBoundaryViolation(
            "system_config",
            "Raw device writes via dd are permanently denied",
        )

    if exe == "find" and "-delete" in rest:
        raise PermanentBoundaryViolation(
            "file_deletion",
            "find -delete is permanently denied",
        )

    if exe == "git" and rest:
        sub = rest[0].lower()
        if sub in {"clean", "rm"}:
            raise PermanentBoundaryViolation(
                "file_deletion",
                f"git {sub} is permanently denied",
            )

    if exe == "rsync" and any(arg == "--delete" or arg.startswith("--delete-") for arg in rest):
        raise PermanentBoundaryViolation(
            "file_deletion",
            "rsync --delete is permanently denied",
        )

    if exe == "gio" and rest and rest[0].lower() == "trash":
        raise PermanentBoundaryViolation(
            "file_deletion",
            "gio trash is permanently denied",
        )

    # Inspect inline shell scripts (`sh -c "..."`).
    if exe in _SHELL_BINS:
        for i, arg in enumerate(rest):
            if arg in {"-c", "-lc", "-ec", "-euo"} or (arg.startswith("-") and "c" in arg[1:] and not arg.startswith("--")):
                if i + 1 < len(rest):
                    _check_shell_script(rest[i + 1])

    # Inspect inline python scripts (`python -c "..."`).
    if _PYTHON_BIN_RE.fullmatch(exe):
        for i, arg in enumerate(rest):
            if arg == "-c" and i + 1 < len(rest):
                _check_python_snippet(rest[i + 1])


def _check_shell_script(script: str) -> None:
    # Inspect every command segment separated by shell control operators.
    for segment in _SHELL_SPLIT_RE.split(script):
        cleaned = segment.strip()
        if not cleaned:
            continue
        try:
            parts = shlex.split(cleaned)
        except ValueError:
            parts = cleaned.split()
        _check_single_command_tokens(parts)


def _check_python_snippet(snippet: str) -> None:
    for pattern in _PYTHON_DELETE_PATTERNS:
        if pattern.search(snippet):
            raise PermanentBoundaryViolation(
                "file_deletion",
                "Inline Python file deletion or privilege elevation is permanently denied",
            )


def check_permanent_boundaries(argv: Sequence[str]) -> None:
    """Reject privilege elevation, system configuration, and file deletion in ALL approval modes."""
    if not argv or isinstance(argv, (str, bytes)):
        raise SandboxPolicyError("Command argv must be a non-empty sequence of strings")
    _check_single_command_tokens(argv)


@dataclass(frozen=True, slots=True)
class SandboxCommandRequest:
    """Validated, immutable sandbox execution proposal owned by Gateway."""

    argv: tuple[str, ...]
    writable_roots: tuple[Path, ...]
    cwd: Path
    allowed_domains: tuple[str, ...] = ()
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS
    max_output_bytes: int = DEFAULT_MAX_OUTPUT_BYTES

    @property
    def network_mode(self) -> str:
        return "managed_proxy" if self.allowed_domains else "restricted"

    @classmethod
    def build(
        cls,
        argv: Sequence[str],
        *,
        default_writable_root: Path,
        extra_writable_roots: Sequence[str | Path] = (),
        cwd: str | Path | None = None,
        allowed_domains: Sequence[str] = (),
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        max_output_bytes: int = DEFAULT_MAX_OUTPUT_BYTES,
    ) -> SandboxCommandRequest:
        if not argv or isinstance(argv, (str, bytes)):
            raise SandboxPolicyError("Command argv must be a non-empty sequence of strings")
        normalized_argv: list[str] = []
        for idx, item in enumerate(argv):
            if not isinstance(item, str) or "\x00" in item or (idx == 0 and not item):
                raise SandboxPolicyError(f"Invalid command argument at index {idx}")
            normalized_argv.append(item)

        check_permanent_boundaries(normalized_argv)

        timeout = float(timeout_seconds)
        if not (0 < timeout <= MAX_TIMEOUT_SECONDS):
            raise SandboxPolicyError(f"timeout_seconds must be within (0, {MAX_TIMEOUT_SECONDS}]")
        output_limit = int(max_output_bytes)
        if not (MIN_OUTPUT_BYTES <= output_limit <= MAX_OUTPUT_BYTES):
            raise SandboxPolicyError(
                f"max_output_bytes must be within [{MIN_OUTPUT_BYTES}, {MAX_OUTPUT_BYTES}]"
            )

        all_roots: list[str | Path] = [default_writable_root, *extra_writable_roots]
        validated_roots = validate_writable_roots(all_roots)
        working_dir = validate_working_dir(cwd, validated_roots)

        try:
            validated_domains = validate_allowed_domains(allowed_domains)
        except ProxyPolicyError as exc:
            raise SandboxPolicyError(str(exc)) from None

        return cls(
            argv=tuple(normalized_argv),
            writable_roots=validated_roots,
            cwd=working_dir,
            allowed_domains=validated_domains,
            timeout_seconds=timeout,
            max_output_bytes=output_limit,
        )

    def guardian_payload(self) -> dict[str, object]:
        """Minimal, isolated request payload visible to Guardian (never includes chat history)."""
        return {
            "tool": "sandbox_exec",
            "argv": list(self.argv),
            "cwd": str(self.cwd),
            "writable_roots": [str(r) for r in self.writable_roots],
            "allowed_domains": list(self.allowed_domains),
            "network_mode": self.network_mode,
            "timeout_seconds": self.timeout_seconds,
        }

    def preview_event(
        self,
        request_id: str,
        *,
        approval_mode: ApprovalMode,
        new_writable_roots: Sequence[Path],
        expires_at: float,
        reason: str = "human_approval_required",
    ) -> dict[str, object]:
        """Build the structured human approval preview event."""
        return {
            "type": "tool.approval_requested",
            "payload": {
                "request_id": request_id,
                "name": "sandbox_exec",
                "level": "L2",
                "approval_mode": approval_mode.value,
                "reason": reason,
                "argv": list(self.argv),
                "cwd": str(self.cwd),
                "writable_roots": [str(r) for r in self.writable_roots],
                "new_writable_roots": [str(r) for r in new_writable_roots],
                "allowed_domains": list(self.allowed_domains),
                "network_mode": self.network_mode,
                "timeout_seconds": self.timeout_seconds,
                "max_output_bytes": self.max_output_bytes,
                "expires_at": expires_at,
            },
        }
