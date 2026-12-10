"""Minimal stdlib L0 probes (`system_name`, `utc_time`) for the desktop /dev tool gateway."""
from __future__ import annotations

from datetime import datetime, timezone
import os
import sys

from .policy_engine import DIAGNOSTICS


def read_diagnostic(name: str) -> str:
    if name not in DIAGNOSTICS:
        raise ValueError("Unregistered diagnostic")
    if name == "system_name":
        return os.uname().sysname
    if name == "utc_time":
        return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    raise ValueError("Unregistered diagnostic")


def main() -> int:
    try:
        if len(sys.argv) != 2:
            raise ValueError("Expected one registered operation name")
        print(read_diagnostic(sys.argv[1]))
        return 0
    except (OSError, ValueError, KeyError, AttributeError, UnicodeError):
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
