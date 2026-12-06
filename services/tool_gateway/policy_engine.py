"""Match typed actions against immutable permissions, then the operator's narrower policy."""
from dataclasses import dataclass, replace
from hashlib import sha256
from importlib.resources import files
from pathlib import Path

import yaml

from .documentation_urls import RESOURCES, documentation_url
from .issue_urls import public_issue_path
from .workspace import FILE_LIMIT, relative_file


DIAGNOSTICS = {
    "system_name": ("/usr/bin/uname", "-s"),
    "utc_time": ("/usr/bin/date", "-u", "+%Y-%m-%dT%H:%M:%SZ"),
    "cpu_load": ("/usr/bin/cat", "/proc/loadavg"),
    "memory_usage": ("/usr/bin/free", "-m"),
    "disk_usage": ("/usr/bin/df", "-h", "/"),
    "gpu_usage": ("/usr/bin/nvidia-smi", "--query-gpu=name,memory.total,memory.used,utilization.gpu,temperature.gpu", "--format=csv"),
}
INTERACTIVE_DIAGNOSTICS = frozenset({"cpu_load", "memory_usage", "disk_usage", "gpu_usage"})
LEVELS = {**dict.fromkeys(DIAGNOSTICS, "L0"), "read_file": "L0",
          "run_tests": "L1", "write_file": "L2", "fetch_url": "L2", "fetch_issue": "L2"}
MANUAL_ONLY = frozenset({"sudo", "system_config", "delete_file"})


@dataclass(frozen=True, slots=True)
class Command:
    name: str
    argv: tuple[str, ...]
    sandbox: str
    revision: str = ""

    def __post_init__(self):
        if self.name not in LEVELS:
            raise ValueError("Unregistered tool")
        if self.name in DIAGNOSTICS and (self.argv != DIAGNOSTICS[self.name] or self.sandbox not in {"local", "container"}):
            raise ValueError("Unregistered command invocation")

    @property
    def level(self):
        return LEVELS[self.name]

    @property
    def audit_argv(self):
        if self.name == "write_file":
            content = self.argv[2].encode()
            return [*self.argv[:2], f"{len(content)} bytes, sha256={sha256(content).hexdigest()}"]
        return list(self.argv)


@dataclass(frozen=True, slots=True)
class Policy:
    allowed: frozenset[str]
    approval_ttl_seconds: int
    sandbox: str

    def command(self, name: str, arguments: dict | None = None) -> Command:
        if type(name) is not str or name not in self.allowed or name not in LEVELS:
            raise ValueError("Tool denied by the hard boundary or operator policy")
        args = {} if arguments is None else arguments
        if not isinstance(args, dict):
            raise ValueError("Expected a tool argument object")
        if name in DIAGNOSTICS and not args:
            return Command(name, DIAGNOSTICS[name], self.sandbox)
        if name == "read_file" and args.keys() == {"path"}:
            return Command(name, (name, relative_file(args["path"])), "workspace")
        if name == "write_file" and args.keys() == {"path", "content"}:
            content = args["content"]
            if not isinstance(content, str) or len(content.encode()) > FILE_LIMIT or "\x00" in content:
                raise ValueError("Expected at most 8 KiB of UTF-8 text")
            return Command(name, (name, relative_file(args["path"]), content), "workspace")
        if name == "run_tests" and args.keys() in ({"path"}, {"path", "files"}):
            path = relative_file(args["path"], python=True)
            sources = args.get("files", [])
            if not isinstance(sources, list) or len(sources) > 7:
                raise ValueError("Provide up to seven Python dependencies")
            paths = (path, *(relative_file(item, python=True) for item in sources))
            if len(set(paths)) != len(paths):
                raise ValueError("Workspace source paths must be unique")
            return Command(name, ("python", "-m", "unittest", *paths), "container")
        if name == "fetch_url":
            if args.keys() == {"url"}:
                return Command(name, ("GET", documentation_url(args["url"])), "https")
            if args.keys() == {"resource"} and isinstance(args["resource"], str) and args["resource"] in RESOURCES:
                return Command(name, ("GET", documentation_url(RESOURCES[args["resource"]])), "https")
        if name == "fetch_issue" and args.keys() == {"url"}:
            public_issue_path(args["url"])
            return Command(name, ("GET", args["url"]), "https")
        raise ValueError("Invalid parameters for this tool")

    def permits(self, command: Command):
        if command.name not in self.allowed:
            return False
        if command.name in DIAGNOSTICS:
            return self.command(command.name) == replace(command, revision="")
        return True


def load_policy(path: Path | None = None) -> Policy:
    resource = path or files("services.tool_gateway").joinpath("policies/default.yaml")
    try:
        data = yaml.safe_load(resource.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, yaml.YAMLError):
        raise ValueError("Unable to read the local tool policy") from None
    if not isinstance(data, dict) or set(data) != {"allowed_commands", "approval_ttl_seconds", "sandbox"}:
        raise ValueError("Invalid tool policy fields")
    allowed = data["allowed_commands"]
    if not isinstance(allowed, list) or any(type(name) is not str or name not in LEVELS for name in allowed):
        raise ValueError("Tool policy must name registered commands")
    ttl = data["approval_ttl_seconds"]
    if type(ttl) is not int or not 1 <= ttl <= 3600:
        raise ValueError("Approval lifetime must be 1–3600 seconds")
    if data["sandbox"] not in ("local", "container"):
        raise ValueError("Unknown diagnostic execution mode")
    return Policy(frozenset(allowed), ttl, data["sandbox"])
