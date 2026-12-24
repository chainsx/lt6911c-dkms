#!/bin/bash
# Verify the installed payload and the DKMS integration without using root.
set -euo pipefail
export LC_ALL=C
deb=$(realpath "${1:?pass the path to a .deb}")
cd "$(dirname "$0")/.."
tmp=$(mktemp -d)
trap 'rm -rf -- "$tmp"' EXIT
dkms_dir=(dkms/lt6911c-*)
[[ ${#dkms_dir[@]} == 1 ]]
src=${dkms_dir[0]}
module=${src##*/}
version=${module#lt6911c-}
pkg=lt6911c-dkms

[[ $(dpkg-deb -f "$deb" Package) == "$pkg" ]]
[[ $(dpkg-deb -f "$deb" Architecture) == all ]]
[[ $(dpkg-deb -f "$deb" Version) == "$(dpkg-parsechangelog -S Version)" ]]
dpkg-deb -f "$deb" Depends | grep -qw dkms
dpkg-deb -e "$deb" "$tmp/control"
dpkg-deb -x "$deb" "$tmp/root"
for script in postinst prerm; do
    test -x "$tmp/control/$script"
    grep -q 'dkms' "$tmp/control/$script"
done
if grep -ER '/boot/|armbianEnv|\.dtbo' "$tmp/control"; then
    echo 'Boot configuration found in package metadata' >&2
    exit 1
fi
grep -Fxq "PACKAGE_VERSION=\"$version\"" "$src/dkms.conf"
grep -Fxq "MODULE_VERSION(\"$version\");" "$src/lt6911c.c"
for file in Makefile dkms.conf lt6911c.c; do
    cmp "$src/$file" "$tmp/root/usr/src/$module/$file"
done
# Reject any additional files, including overlays and precompiled modules.
printf '%s\n' usr/src/"$module"/{Makefile,dkms.conf,lt6911c.c} \
    usr/share/doc/"$pkg"/{changelog.gz,copyright} | sort > "$tmp/expected"
find "$tmp/root" ! -type d -printf '%P\n' | sort > "$tmp/actual"
diff -u "$tmp/expected" "$tmp/actual"
echo "Verified DKMS package for $module"
