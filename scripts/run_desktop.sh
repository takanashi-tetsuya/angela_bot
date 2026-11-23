#!/bin/sh
# Start from a source checkout, including when called outside the repository.
set -eu
root=$(CDPATH='' cd -- "$(dirname -- "$0")/.." && pwd)
exec "$root/.venv/bin/angela-desktop" "$@"
