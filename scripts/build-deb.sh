#!/bin/bash
# Build only the DKMS source package in an isolated tree.
set -euo pipefail
export LC_ALL=C
cd "$(dirname "$0")/.."
work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT
mkdir "$work/src"
cp -R debian dkms "$work/src/"
(
    cd "$work/src"
    dpkg-buildpackage -us -uc -b
)

packages=("$work"/lt6911c-dkms_*_all.deb)
[[ ${#packages[@]} == 1 && -f ${packages[0]} ]]
deb=${packages[0]}
tests/check-deb.sh "$deb"
mkdir -p dist
install -m 0644 "$deb" dist/
cd dist
sha256sum "${deb##*/}" > "${deb##*/}.sha256"
sha256sum -c "${deb##*/}.sha256"
