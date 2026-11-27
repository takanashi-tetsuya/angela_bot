"""Fetch and verify the official Qwen3-VL weights for local screen inference."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import hashlib
from pathlib import Path
import shutil
import time
from urllib.request import Request, urlopen

REVISION = "1cd86afb9a95c410a6038ab3b40d8b578c892266"
FILES = {
    "Qwen3VL-4B-Instruct-Q4_K_M.gguf": (2497281664, "66358cb18bb6b3b1b6675aa412c7a88ef01d228f481184d13668e5201c730a0a"),
    "mmproj-Qwen3VL-4B-Instruct-Q8_0.gguf": (453974304, "30ba2c7dd3127a4561b6cba9d13d0f711c91bdb38742e2f56d73c8cb596bd06d"),
}


def fetch(directory, name, size, checksum, workers):
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    destination = directory/name
    if destination.is_file():
        with destination.open("rb") as f:
            if hashlib.file_digest(f, "sha256").hexdigest() == checksum:
                return
        raise ValueError(f"Existing {name} failed verification")
    chunks = directory / (name + ".chunks")
    chunks.mkdir(exist_ok=True)
    step = 8*1024*1024
    url = f"https://huggingface.co/Qwen/Qwen3-VL-4B-Instruct-GGUF/resolve/{REVISION}/{name}"

    def block(i):
        start, end = i*step, min((i+1)*step, size)-1
        path = chunks/str(i)
        if path.is_file() and path.stat().st_size == end-start+1:
            return path
        for attempt in range(4):
            try:
                have = path.stat().st_size if path.exists() else 0
                offset = start+have
                request = Request(f"{url}?offset={offset}", headers={"Range":f"bytes={offset}-{end}"})
                with urlopen(request, timeout=60) as stream:
                    if stream.headers.get("Content-Range") != f"bytes {offset}-{end}/{size}":
                        raise ValueError("Download did not honor requested range")
                    with path.open("ab") as f:
                        shutil.copyfileobj(stream, f, 256*1024)
                if path.stat().st_size != end-start+1:
                    raise IOError("Incomplete download")
                return path
            except OSError:
                if attempt == 3:
                    raise
                time.sleep(2**attempt)

    partial = directory/(name + ".verified-part")
    with ThreadPoolExecutor(max_workers=workers) as pool, partial.open("wb") as out:
        for path in pool.map(block, range((size+step-1)//step)):
            with path.open("rb") as f:
                shutil.copyfileobj(f, out)
    with partial.open("rb") as f:
        if hashlib.file_digest(f, "sha256").hexdigest() != checksum:
            raise ValueError(f"{name} failed SHA-256 verification")
    partial.replace(destination)
    for part in chunks.iterdir():
        if part.name.isdecimal() and part.is_file():
            part.unlink()
    chunks.rmdir()
    print("Verified", name, flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory", type=Path, default=Path("data/models/qwen3-vl"))
    parser.add_argument("--workers", type=int, choices=range(1,25), default=8, metavar="1..24")
    args = parser.parse_args()
    for name, (length, digest) in FILES.items():
        fetch(args.directory, name, length, digest, args.workers)
