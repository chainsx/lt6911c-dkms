#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0
"""Observe an HDMI source's DRM Content Protection state or integrate its KMS owner.

The command line only reads the connector. A display server or KMS producer
with its own DRM fd can use Demand.update() with its aggregate output policy.
"""
import argparse
import ctypes as ct
from enum import IntEnum
import math
import os
from pathlib import Path
import re
import sys
import time

CONNECTOR = 0xc0c0c0c0  # DRM_MODE_OBJECT_CONNECTOR


class Protection(IntEnum):
    Undesired = 0
    Desired = 1
    Enabled = 2


class Demand:
    """One instance per output, called by the single owner of its KMS policy.

    Pass the combined protection requirement of all streams. Remove protected
    surfaces before releasing the last demand. Never send them on a false
    return or an exception. Recheck on connector events and before presenting.
    """

    def __init__(self, connector):
        self.connector = connector
        self.owned = False
        self.inactive = False

    def update(self, required):
        """Return True only for a required, currently authenticated link."""
        if not isinstance(required, bool):
            raise TypeError("the display owner must supply a boolean requirement")
        state = self.connector.read()
        if required:
            if state is None:
                self.inactive = True
                return False
            # Some drivers retain Enabled while DPMS is off. Reassert our
            # existing request on wake without an intervening clear request.
            if state == Protection.Undesired or (
                    self.inactive and self.owned and state == Protection.Enabled):
                self.connector.request(True)
                self.owned = True
                state = self.connector.read()
            self.inactive = state is None
            # Desired is pending, including when a previously protected link
            # has lost authentication. Let the DRM driver handle its retry.
            return state == Protection.Enabled
        if self.owned:
            if state != Protection.Undesired:
                self.connector.request(False)
            self.owned = False
        self.inactive = False
        return False


class _Properties(ct.Structure):
    _fields_ = [("count", ct.c_uint32), ("ids", ct.POINTER(ct.c_uint32)),
                ("values", ct.POINTER(ct.c_uint64))]


class _Property(ct.Structure):
    # Only the prefix of the libdrm-owned drmModePropertyRes is inspected.
    _fields_ = [("id", ct.c_uint32), ("flags", ct.c_uint32), ("name", ct.c_char * 32)]


def _libdrm():
    lib = ct.CDLL("libdrm.so.2", use_errno=True)
    u32 = ct.c_uint32
    props, prop = ct.POINTER(_Properties), ct.POINTER(_Property)
    for name, result, args in (
            ("drmModeObjectGetProperties", props, [ct.c_int, u32, u32]),
            ("drmModeFreeObjectProperties", None, [props]),
            ("drmModeGetProperty", prop, [ct.c_int, u32]),
            ("drmModeFreeProperty", None, [prop]),
            ("drmModeConnectorSetProperty", ct.c_int, [ct.c_int, u32, u32, ct.c_uint64])):
        func = getattr(lib, name)
        func.restype, func.argtypes = result, args
    return lib


def _error(operation):
    err = ct.get_errno()
    if not err:
        raise RuntimeError(f"{operation} failed")
    raise OSError(err, f"{operation} failed, {os.strerror(err)}")


class DRMConnector:
    """Use an existing DRM fd. The caller retains ownership of the fd."""

    def __init__(self, fd, connector_id):
        if not 0 < connector_id <= 0xffffffff:
            raise ValueError("invalid connector id")
        self.fd, self.id = fd, connector_id
        self.lib = _libdrm()
        self.prop_id = None
        self.dpms_id = None

    def read(self):
        """Read one snapshot. Inactive outputs are never treated as authenticated."""
        props = self.lib.drmModeObjectGetProperties(self.fd, self.id, CONNECTOR)
        if not props:
            _error("reading connector properties")
        try:
            items = props.contents
            values = {items.ids[i]: items.values[i] for i in range(items.count)}
            if self.prop_id is None:
                for number in values:
                    prop = self.lib.drmModeGetProperty(self.fd, number)
                    if not prop:
                        _error("reading property metadata")
                    try:
                        if prop.contents.name == b"Content Protection":
                            self.prop_id = number
                        elif prop.contents.name == b"DPMS":
                            self.dpms_id = number
                    finally:
                        self.lib.drmModeFreeProperty(prop)
            if self.prop_id not in values:
                raise RuntimeError("connector does not expose Content Protection")
            if self.dpms_id is not None and values.get(self.dpms_id) != 0:
                return None
            return Protection(values[self.prop_id])
        finally:
            self.lib.drmModeFreeObjectProperties(props)

    def request(self, required):
        """For use by the KMS owner only. Enabled can only be set by DRM."""
        if not isinstance(required, bool):
            raise TypeError("expected a boolean protection request")
        if self.prop_id is None:
            self.read()
        value = Protection.Desired if required else Protection.Undesired
        if self.lib.drmModeConnectorSetProperty(self.fd, self.id, self.prop_id, int(value)):
            _error("setting Content Protection on the KMS owner's fd")


def find_output(card, connector, root=Path("/sys/class/drm")):
    if not re.fullmatch(r"HDMI-A-[0-9]+", connector):
        raise ValueError("expected an HDMI connector such as HDMI-A-1")
    if card and not re.fullmatch(r"/dev/dri/card[0-9]+", card):
        raise ValueError("expected a primary DRM card such as /dev/dri/card6")
    pattern = Path(card).name if card else "card[0-9]*"
    paths = sorted(p for p in root.glob(f"{pattern}-{connector}")
                   if re.fullmatch(r"card[0-9]+-" + connector, p.name))
    if not card and len(paths) > 1:
        paths = [p for p in paths if (p / "status").read_text().strip() == "connected"]
    if len(paths) != 1:
        raise RuntimeError("no unique HDMI output, specify --card and --connector")
    return paths[0]


class Cycle:
    """A passive verifier. A pending request or disconnect is never success."""

    def __init__(self):
        self.idle = self.authenticated = False

    def observe(self, state):
        if state is None:
            self.idle = self.authenticated = False
        elif state == Protection.Undesired:
            if self.authenticated:
                return True
            self.idle = True
        elif self.idle and state == Protection.Enabled:
            # Desired may be shorter than a polling interval.
            self.authenticated = True
        return False


def observe(args):
    output = find_output(args.card, args.connector)
    card = "/dev/dri/" + output.name.split("-", 1)[0]
    number = int((output / "connector_id").read_text())
    start = time.monotonic()
    previous = object()
    cycle = Cycle()
    print(f"{card} {args.connector} id={number}", flush=True)
    with open(card, "rb", buffering=0) as device:
        conn = DRMConnector(device.fileno(), number)
        while True:
            attached = (output / "status").read_text().strip() == "connected"
            state = conn.read() if attached else None
            elapsed = time.monotonic() - start
            label = state.name if state is not None else ("Inactive" if attached else "Disconnected")
            if label != previous:
                print(f"{elapsed:.3f}s {label}", flush=True)
                previous = label
            if args.command == "status":
                return
            if args.command == "verify":
                if cycle.observe(state):
                    print("PASS idle -> authenticated -> idle")
                    return
                if elapsed >= args.timeout:
                    raise TimeoutError("no complete Content Protection cycle observed")
            time.sleep(0.1 if args.command == "verify" else 0.5)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("status", "watch", "verify"), nargs="?", default="status")
    parser.add_argument("--card", help="HDMI source DRM node, e.g. /dev/dri/card6")
    parser.add_argument("--connector", default="HDMI-A-1")
    parser.add_argument("--timeout", type=float, default=30, help="verify timeout in seconds")
    args = parser.parse_args()
    if not math.isfinite(args.timeout) or args.timeout <= 0:
        parser.error("timeout must be positive and finite")
    observe(args)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(130)
    except (OSError, RuntimeError, ValueError) as exc:
        sys.exit(f"lt6911c-hdcp: {exc}")
