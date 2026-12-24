#!/bin/sh
set -eu
cd "$(dirname "$0")"
tmp=$(mktemp ./lt6911c-stream.XXXXXX)
trap 'unlink "$tmp"' EXIT
cc -std=gnu11 -O3 -Wall -Wextra -fopenmp lt6911c-stream.c lt6911c-format.c -lyuv -o "$tmp"
chmod 755 "$tmp"
mv -f "$tmp" ./lt6911c-stream
trap - EXIT
