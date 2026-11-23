"""Resolve operator policy into immutable, named diagnostic commands."""
from dataclasses import dataclass
from importlib.resources import files
from pathlib import Path

import yaml


_CATALOG = {
    "system_name": ("/usr/bin/uname", "-s"),
    "utc_time": ("/usr/bin/date", "-u", "+%Y-%m-%dT%H:%M:%SZ"),
}


@dataclass(frozen=True, slots=True)
class Command:
    name: str
    argv: tuple[str, ...]
    sandbox: str

    def __post_init__(self) -> None:
        if self.name not in _CATALOG or self.argv != _CATALOG[self.name] or self.sandbox not in ("local", "container"):
            raise ValueError("Unregistered command invocation")


@dataclass(frozen=True, slots=True)
class Policy:
    allowed: frozenset[str]
    approval_ttl_seconds: int
    sandbox: str

    def command(self, name: str) -> Command:
        if type(name) is not str or name not in self.allowed:
            raise ValueError("Command is outside the local policy")
        return Command(name, _CATALOG[name], self.sandbox)


def load_policy(path: Path | None = None) -> Policy:
    resource = path or files("services.tool_gateway").joinpath("policies/default.yaml")
    try:
        data = yaml.safe_load(resource.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, yaml.YAMLError):
        raise ValueError("Unable to read the local tool policy") from None
    if not isinstance(data, dict) or set(data) != {"allowed_commands", "approval_ttl_seconds", "sandbox"}:
        raise ValueError("Invalid tool policy fields")
    allowed = data["allowed_commands"]
    if not isinstance(allowed, list) or any(type(name) is not str or name not in _CATALOG for name in allowed):
        raise ValueError("Tool policy must name registered commands")
    ttl = data["approval_ttl_seconds"]
    if type(ttl) is not int or not 1 <= ttl <= 3600:
        raise ValueError("Approval lifetime must be 1–3600 seconds")
    if data["sandbox"] not in ("local", "container"):
        raise ValueError("Unknown tool sandbox")
    return Policy(frozenset(allowed), ttl, data["sandbox"])
