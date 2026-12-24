#!/bin/bash
# Install the Radxa ZERO 3E overlay, optionally with a local source build.
set -euo pipefail
export LC_ALL=C
base=$(cd -- "$(dirname -- "$0")/.." && pwd)
overlay=radxa-zero3-lt6911c
kernel=$(uname -r)
envfile=/boot/armbianEnv.txt
die() { echo "lt6911c: $*" >&2; exit 1; }
mode=${1:-full}
case "$mode" in
    --check-overlay|--overlay-only|full) ;;
    *) die "usage: $0 [--check-overlay|--overlay-only]" ;;
esac
(( $# <= 1 )) || die "usage: $0 [--check-overlay|--overlay-only]"
[[ $mode == --check-overlay || $EUID == 0 ]] || die 'run as root'
[[ $kernel == 6.1.*-vendor-rk35xx && $(uname -m) == aarch64 ]] || die "unsupported kernel $kernel"
tr '\0' '\n' </proc/device-tree/compatible | grep -Eq '^radxa,zero3(-.*)?$' || die 'expected Radxa ZERO 3'
[[ -f $envfile ]] || die 'Armbian boot environment missing'
for cmd in dtc fdtoverlay fdtget python3; do
    command -v "$cmd" >/dev/null || die "missing $cmd"
done

tmp=$(mktemp -d)
stage=
trap 'rm -rf -- "$tmp"; if [[ -n $stage ]]; then rm -f -- "$stage"; fi' EXIT
python3 "$base/tools/lt6911c-bootenv.py" "$envfile" > "$tmp/env"
dtb=$(sed -n 's/^fdtfile=//p' "$tmp/env")
[[ $dtb =~ ^rockchip/rk3566-radxa-zero3[-a-zA-Z0-9_]*\.dtb$ && -f /boot/dtb/$dtb ]] ||
    die 'unexpected base DTB'
dtc -@ -I dts -O dtb -o "$tmp/bridge.dtbo" "$base/overlays/$overlay.dts"
merged=$tmp/merged.dtb
fdtoverlay -i "/boot/dtb/$dtb" -o "$merged" "$tmp/bridge.dtbo"
endpoints=(lt_out lt_phy_in lt_phy_out lt_csi_in lt_csi_out lt_cif_in)
lane_endpoints=(lt_out lt_phy_in lt_phy_out lt_csi_in)
for i in "${!endpoints[@]}"; do
    endpoint=${endpoints[i]}
    path=$(fdtget "$merged" /__symbols__ "$endpoint")
    peer=$(fdtget "$merged" /__symbols__ "${endpoints[i ^ 1]}")
    if [[ " ${lane_endpoints[*]} " == *" $endpoint "* ]]; then
        [[ $(fdtget "$merged" "$path" data-lanes) == '1 2 3 4' ]] || die "bad lanes on $endpoint"
    fi
    phandle=$(fdtget "$merged" "$peer" phandle)
    [[ $(fdtget "$merged" "$path" remote-endpoint) == "$phandle" ]] || die "bad link on $endpoint"
done
path=$(fdtget "$merged" /__symbols__ lt_out)
[[ $(fdtget -t u "$merged" "$path" link-frequencies) == '0 324000000 0 408000000' ]] ||
    die 'expected both 64-bit CSI link frequencies'
echo "Verified four-lane LT6911C overlay on $dtb"
if [[ $mode == --check-overlay ]]; then exit 0; fi

install_sources() {
    local cmd version project src file rebuild=no
    local dirs=("$base"/dkms/lt6911c-*)
    [[ ${#dirs[@]} == 1 && -f ${dirs[0]}/dkms.conf ]] || die 'expected one DKMS source tree'
    project=${dirs[0]##*/}
    version=${project#lt6911c-}
    src=/usr/src/$project
    if dpkg-query -S "$src/dkms.conf" >/dev/null 2>&1; then
        die 'driver managed by dpkg. Use --overlay-only and build the stream helper separately.'
    fi
    [[ -d /lib/modules/$kernel/build/include ]] || die 'matching kernel headers missing'
    for cmd in dkms modinfo cc; do
        command -v "$cmd" >/dev/null || die "missing $cmd"
    done
    install -d "$src"
    for file in Makefile dkms.conf lt6911c.c; do
        if ! cmp -s "${dirs[0]}/$file" "$src/$file"; then
            install -m 0644 "${dirs[0]}/$file" "$src/$file"
            rebuild=yes
        fi
    done
    if [[ ! -e /var/lib/dkms/lt6911c/$version/source ]]; then
        dkms add -m lt6911c -v "$version"
        rebuild=yes
    fi
    if [[ $rebuild == yes ]] || ! dkms status -m lt6911c -v "$version" -k "$kernel" | grep -q ': installed$'; then
        dkms build -m lt6911c -v "$version" -k "$kernel" --force -j 3
        dkms install -m lt6911c -v "$version" -k "$kernel" --force
    fi
    [[ $(modinfo -k "$kernel" -F version lt6911c) == "$version" ]] || die 'installed module version mismatch'
    dkms status -m lt6911c -v "$version"
}
if [[ $mode == full ]]; then install_sources; fi

# Use same-filesystem renames, writing the boot configuration last.
replace_if_changed() {
    local srcfile=$1 dest=$2
    if cmp -s "$srcfile" "$dest"; then return; fi
    if [[ -e $dest ]]; then
        cp -p -- "$dest" "$dest.before-lt6911c.$(date +%s)"
    fi
    stage=$(mktemp "$dest.XXXXXX")
    install -m 0644 "$srcfile" "$stage"
    mv -f -- "$stage" "$dest"
    stage=
}
install -d /boot/overlay-user
replace_if_changed "$tmp/bridge.dtbo" "/boot/overlay-user/$overlay.dtbo"
replace_if_changed "$tmp/env" "$envfile"
sync
echo 'Installation complete. Reboot to activate the configuration.'
