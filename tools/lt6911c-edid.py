#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0
"""Offer the J2 module's tested UHD timings on a Linux HDMI source."""
import argparse
from pathlib import Path
import re
import struct
import sys
import time

# Pixel clocks in units of 10 kHz, as encoded by an EDID detailed timing.
CLOCKS = {"15": 13200, "20": 17600, "23.976": 21099, "24": 21120,
          "25": 22000, "29.97": 26769, "30": 26796}
NAME = b"\0\0\0\xfc\0LT6911C UHD\n "
J2 = bytes.fromhex("00 ff ff ff ff ff ff 00 28 89 31 00")


def checksum(block):
    block[127] = -sum(block[:127]) & 255
    return bytes(block)


def generate(native, rate):
    if (len(native) != 128 or not native.startswith(J2) or sum(native) % 256 or native[126] or
            native[54:56] != b"\x02\x3a" or native[72:74] != b"\xad\x4a" or
            native[90:95] != b"\0\0\0\xfd\0"):
        raise ValueError("expected the original J2 128-byte EDID with 1080p and 1600p timings")
    base = bytearray(native)
    # Use an HDMI 1.4-compatible EDID 1.3 base with a digital input.
    base[19] = 3
    base[35] |= 0x20
    # Match both detailed descriptors to the physical size in the base EDID.
    x, y = base[21] * 10, base[22] * 10
    for offset in (66, 84):
        base[offset:offset+3] = bytes([x & 255, y & 255, (x >> 8) << 4 | (y >> 8)])
    hblank = 220 if rate in ("30", "29.97") else 160
    # 3840 active pixels, 2160 active lines. Sync is +H -V.
    base[54:66] = struct.pack("<H10B", CLOCKS[rate], 0, hblank, 0xf0, 0x70, 40,
                              0x80, 48, 32, 0x35, 0)
    base[71] = 0x1a
    base[95] = min(base[95], int(float(rate)))
    base[108:126] = NAME
    base[126] = 1
    # Keep the native 2560x1600 timing in the base block. Declare HDMI with
    # 300 MHz max TMDS and preserve 1080p60 and 720p60 as fallback modes.
    cta = bytearray(128)
    blocks = bytes([0x43, 16, 4, 1, 0x67, 3, 12, 0, 0x10, 0, 0, 60,
                    0xe2, 0, 0x4a, 0xe2, 0x0d, 129])
    cta[:4] = bytes([2, 3, 4 + len(blocks), 0x80])
    cta[4:4+len(blocks)] = blocks
    return checksum(base) + checksum(cta)


def is_generated(data):
    return (len(data) == 256 and data.startswith(J2) and data[108:126] == NAME and
            data[126] == 1 and not sum(data[:128]) % 256 and not sum(data[128:]) % 256)


def refresh(display, debug, expected):
    # AMDGPU parses a newline-terminated trigger. The connector's mode
    # list can lag behind the EDID blob until a new probe is requested.
    for _ in range(3):
        (debug / "trigger_hotplug").write_bytes(b"1\n")
        time.sleep(0.6)
        (display / "status").write_text("detect\n")
        current = (display / "edid").read_bytes()
        modes = (display / "modes").read_text().splitlines()
        if expected:
            if current == expected and "3840x2160" in modes:
                return
        elif current and not is_generated(current) and modes:
            return
    raise RuntimeError("connector did not refresh its modes")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("connector", help="source connector, e.g. card0-HDMI-A-1")
    parser.add_argument("--rate", choices=CLOCKS, default="30")
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--output", type=Path, help="export an EDID binary without changing the display")
    action.add_argument("--apply", action="store_true", help="temporarily override this connector in DRM debugfs")
    action.add_argument("--restore", action="store_true", help="remove an override created by this tool")
    args = parser.parse_args()
    match = re.fullmatch(r"card(\d+)-(HDMI-A-\d+)", args.connector)
    if not match:
        parser.error("expected cardN-HDMI-A-M")
    display = Path("/sys/class/drm") / args.connector
    debug = Path("/sys/kernel/debug/dri") / match[1] / match[2]
    if args.output:
        data = generate((display / "edid").read_bytes(), args.rate)
        with args.output.open("xb") as dest:
            dest.write(data)
        return

    override = debug / "edid_override"
    if not (debug / "trigger_hotplug").is_file():
        parser.error("connector has no trigger_hotplug control, use --output instead")
    old = override.read_bytes()
    if (debug / "force").read_text().strip() != "unspecified":
        parser.error("connector detection is forced by another display configuration")
    if args.restore:
        if not is_generated(old):
            parser.error("no LT6911C override to restore")
        data = b""
    else:
        if old:
            parser.error("an EDID override is already active")
        data = generate((display / "edid").read_bytes(), args.rate)

    override.write_bytes(data or b"reset")
    try:
        if override.read_bytes() != data:
            raise RuntimeError("EDID override readback mismatch")
        refresh(display, debug, data)
    except (OSError, RuntimeError, KeyboardInterrupt):
        # Never reapply an override after the user asked to remove it.
        if not args.restore:
            override.write_bytes(b"reset")
            refresh(display, debug, b"")
        raise
    print("Restored native EDID" if args.restore else f"Offered 3840x2160p{args.rate} on {args.connector}")


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, RuntimeError) as exc:
        sys.exit(f"lt6911c-edid: {exc}")
