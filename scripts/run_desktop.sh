#!/bin/sh
# Start from a source checkout, including when called outside the repository.
set -eu
root=$(CDPATH='' cd -- "$(dirname -- "$0")/.." && pwd)
cd "$root"
if ! command -v python3 >/dev/null 2>&1; then
    echo "Angela needs Python 3.10 or newer to run its first-time setup." >&2
    exit 1
fi
exec python3 -m scripts.bootstrap_desktop "$@"
