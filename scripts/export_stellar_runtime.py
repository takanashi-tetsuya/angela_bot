"""Run once with the training pack's Python to copy its standalone Linux runtime."""
from importlib.metadata import distribution
from pathlib import Path
import shutil
import sys


def export(target):
    source = Path(sys.base_prefix)
    if sys.version_info[:2] != (3, 12) or source in (Path("/usr"), Path("/usr/local")):
        raise ValueError("Expected the training pack's standalone Python 3.12")
    lock = Path(__file__).with_name("stellar-runtime-linux.lock")
    shutil.copytree(source, target, symlinks=True, ignore=shutil.ignore_patterns("__pycache__"))
    site = target / "lib/python3.12/site-packages"
    for pin in lock.read_text().splitlines():
        name, version = pin.split("==")
        dist = distribution(name)
        if dist.version != version or not dist.files:
            raise ValueError(f"Expected installed distribution {pin}")
        for record in dist.files:
            path = Path(record)
            if path.is_absolute() or ".." in path.parts or path.suffix in {".pth", ".pyc"}:
                continue
            installed = Path(dist.locate_file(record))
            if installed.is_file():
                destination = site / path
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(installed, destination)
    shutil.copyfile(lock, target / "stellar-runtime.lock")


if __name__ == "__main__":
    export(Path(sys.argv[1]))
