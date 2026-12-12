#!/bin/sh
# Run from the repository regardless of the caller's current directory.
set -eu
ROOT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
exec "$ROOT_DIR/.venv/bin/python" "$ROOT_DIR/lib/main.py" "$@"
