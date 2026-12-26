# 100ASK LT6911C HDMI-IN to CSI module

This repository contains a kernel-only V4L2 subdevice driver and a separate
Radxa ZERO 3E device-tree overlay for the four-lane 22-pin LT6911C HDMI-to-CSI
module. The LT6911C sends UYVY bytes on CSI-2, and the kernel/RKCIF path
exposes the captured stream as normal `YUYV8_2X8` / YUYV V4L2 output. It detects
the active HDMI timing in the kernel, reports source-change events, and keeps
its CSI link running without a userspace mode or latency parameter.

## Tested hardware

- Radxa ZERO 3E with the four-lane 22-pin CSI connector
- Armbian `6.1.172-vendor-rk35xx`, `cma=256M`
- LT6911C at I2C address `0x2b`
- HDMI source using the module's native EDID

The validation matrix covers 79 timings across 24 sizes, including 1080p60,
2560x1600p40, 3840x2160 up to 30 Hz, and 4096x2160 up to 25 Hz. The current
kernel driver also monitors the source while streaming and emits the standard
`V4L2_EVENT_SOURCE_CHANGE` event on signal loss, reconnection, or a timing
change.

The final ZERO 3E smoke test after reboot enumerated all 79 timings, exposed
YUYV 1920x1080 with a byte stride of 3840 without a format-setting command, and completed repeated
no-signal stream attempts without a kernel fault. A live 1920x1080p60 source
was then captured successfully at 60 fps for repeated 120-frame runs and a
300-frame run. No CSI size, overflow, CRC, ECC, or frame-sequence counter
increased during the steady capture.

## Latency validation

The bridge keeps its CSI transmitter running while HDMI is locked, reports
zero skipped frames, and has no latency or timing module parameter. A
persistent V4L2 MMAP client on the ZERO 3E measured a median 27.5 ms from
`STREAMON` to the first complete 1920x1080p60 buffer across phase-varied
reopens. Most runs were 19.6 to 37.3 ms. The V4L2 timestamp age at dequeue was
16.2 to 17.9 ms, which is one 60 Hz frame of full-frame DMA readout. The
stable-reopen path therefore adds no deliberate frame buffering. A fresh HDMI
lock uses a private 350 ms training guard before streaming so transition frames
are not exposed. A vendor RKCIF startup-only CRC/frame-sequence diagnostic can
appear when CSI is enabled, while the first buffer is complete and steady-state
error counters remain unchanged.

## Build the Debian package

Build from the repository root on Debian 12 or 13.

```sh
sudo apt install build-essential debhelper dh-dkms
./scripts/build-deb.sh
```

The resulting DKMS package and checksum are written to `dist/`. GitHub Actions
contains a **Build and release LT6911C** workflow. Pushing a `v*` tag builds
the package and uploads the deb, its checksum, and the standalone DTBO to that
GitHub Release. A manual **Run workflow** action accepts an optional
`release_tag` input for the same upload. Leaving the input empty keeps the run
as a build-only artifact job. The workflow uses the repository `GITHUB_TOKEN`
with `contents: write`; a `RELEASE_TOKEN` secret can be supplied when repository
policy restricts release writes from the default token.

The Debian package contains only the DKMS source. The device-tree overlay is a
separate file and is intentionally not installed by the package.

## Install on the board

Install matching vendor-kernel headers, then install the package and overlay.

```sh
sudo apt install linux-headers-vendor-rk35xx build-essential device-tree-compiler v4l-utils
sudo apt install ./dist/lt6911c-dkms_0.6_all.deb
sudo ./tools/lt6911c-install-target.sh --overlay-only
sudo reboot
```

The overlay enables I2C2, the four CSI-2 data lanes, DPHY0, MIPI CSI2, and
RKCIF. The reset connection is the ZERO 3 CSI reset line on GPIO3-C6. Connect
the ribbon cable with the board powered off.

The media graph follows Radxa's official ZERO 3 HDMI-in overlay. Radxa's
`radxa-zero3-radxa-hdmi-in-4k-rk628.dts` is for an RK628 bridge and two CSI
lanes. This overlay keeps the same DPHY0, MIPI CSI2, and RKCIF graph while
describing the LT6911C's fixed four-lane output.

## Standard V4L2 capture

No project-specific utility, module argument, EDID command, latency flag, or
mode-selection argument is required.

```sh
v4l2-ctl -d /dev/video0 --all
v4l2-ctl -d /dev/video0 --list-formats-ext
v4l2-ctl -d /dev/video0 --stream-mmap=4 --stream-count=120 --stream-to=/dev/null
```

The active HDMI size and frame interval are selected by the source. The
subdevice rejects attempts to force a different timing because LT6911C forwards
the locked HDMI stream without scaling or cropping. The module includes a
kernel-only compatibility fix for the packed-YUV default-format omission in
this RKCIF kernel, so the normal request-buffers path is initialized as packed
YUYV without a private argument. The kretprobe correction is applied after
TRY_FMT, S_FMT, G_FMT, and the vendor set-format callback return, so the
reported byte stride remains `width * 2` and matches the DMA payload.
`VIDIOC_S_FMT` remains the standard buffer
negotiation ioctl for an application that follows a source-change event. A
client that needs to follow hotplug should subscribe to
`V4L2_EVENT_SOURCE_CHANGE`, query the new format, issue `VIDIOC_S_FMT` again,
and restart the normal V4L2 stream.

The helper programs in `tools/` and the scripts in `tests/` remain available
for diagnostics and validation. They are not part of the capture requirement
or the DKMS installation path. The optional conversion helper needs `libyuv-dev`.

## 4K input and EDID limitation

The LT6911C module firmware owns its HDMI EDID. The available LT6911C drivers,
including the Rockchip vendor driver, do not expose an EDID programming path.
The kernel module therefore captures every timing advertised by the module and
accepts a source that is already transmitting a supported 4K reduced-blanking
timing. It cannot make an HDMI source choose 4K by writing an EDID from the
capture driver.

The tested reduced-blanking rates are listed in `tests/data/modelines.csv`.
The source must be configured with its own display or KMS tools when a 4K mode
is not advertised by the native module EDID.

## HDCP

LT6911C hardware advertises HDCP 1.4. The capture driver does not force
protection and does not expose a persistent HDCP switch. An HDMI source that
requests HDCP authenticates through the LT6911C firmware, while an ordinary
unprotected source remains unprotected. HDCP 2.x support is not claimed.

## License

[GPL-2.0](COPYING). Register and V4L2 references include the [Allwinner
LT6911C driver](https://github.com/chainsx/linux-sun55iw3-vendor/blob/2a6a4ad8488d9cb9180ef373a17509de38e51827/bsp/drivers/vin/modules/sensor/lt6911c_mipi.c),
the [Rockchip LT6911C driver](https://github.com/rockchip-linux/kernel/blob/develop-6.1/drivers/media/i2c/lt6911c.c), and the [Radxa ZERO 3 HDMI-in overlay](https://github.com/radxa-pkg/radxa-overlays/blob/main/arch/arm64/boot/dts/rockchip/overlays/radxa-zero3-radxa-hdmi-in-4k-rk628.dts).
