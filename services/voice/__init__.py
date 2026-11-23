"""Local speech services and executable discovery."""

import shutil
import sys
from pathlib import Path


def find_executable(name: str) -> str:
    """Also find tools installed beside Python when launching outside an active venv."""
    executable = shutil.which(name) or shutil.which(name, path=str(Path(sys.executable).parent))
    if executable is None:
        raise FileNotFoundError(f"Install {name} in PATH or beside the Python executable")
    return executable
