#!/bin/sh
set -eu
exec python3 "$(dirname "$0")/lt6911c-capture.py" --check "${1:-300}"
