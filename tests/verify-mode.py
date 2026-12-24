#!/usr/bin/env python3
"""Recheck one tested mode with its numbered chart on the HDMI source."""
import argparse
import csv
from fractions import Fraction
from pathlib import Path
import re
import runpy
from statistics import median
import subprocess
import sys
import tempfile
import time
import zlib

ROOT = Path(__file__).resolve().parents[1]
CLI = ROOT / "tools/lt6911c-capture.py"
CHART = ROOT / "tests/check-formats.py"
REPORT = ROOT / "tests/data/matrix.csv"


def check_latency(w, h, number, runs):
    """Repeatedly open an already locked input and verify each first frame."""
    verify = runpy.run_path(str(CHART))["verify"]
    cmd = [sys.executable, CLI, "--low-latency", "--stream", "-", "--frames", "1"]
    elapsed, checksums = [], set()
    retries = 0
    for i in range(runs):
        with tempfile.TemporaryFile(dir="/dev/shm") as frame:
            result = subprocess.run(cmd, stdout=frame, stderr=subprocess.PIPE, timeout=25, text=True)
            match = re.findall(r"first_DQBUF=([0-9.]+) ms", result.stderr)
            if result.returncode or not match or frame.tell() != 2*w*h:
                raise RuntimeError(result.stderr or "missing first frame")
            elapsed.append(float(match[-1]))
            retries += result.stderr.count("retrying")
            frame.seek(0)
            data = frame.read()
            verify(data, "UYVY", w, h, number)
            checksum = zlib.crc32(data)
            checksums.add(checksum)
            print(f"Run {i+1}  {elapsed[-1]:.3f} ms  CRC32 {checksum:08x}", flush=True)
    if len(checksums) != 1:
        raise RuntimeError("first frames differ on a static test pattern")
    print(f"PASS STREAMON request to first DQBUF, median {median(elapsed):.3f} ms, "
          f"range {min(elapsed):.3f}..{max(elapsed):.3f} ms, startup retries {retries}")


def check_pause(w, h, number):
    """Exercise the high-rate MMAP queue with a stalled pipe consumer."""
    verify = runpy.run_path(str(CHART))["verify"]
    frame = bytearray(2*w*h)
    frames, checksums = 0, set()
    cmd = [sys.executable, CLI, "--stream", "-", "--frames", "40"]
    with subprocess.Popen(cmd, stdout=subprocess.PIPE) as proc:
        with proc.stdout:
            while size := proc.stdout.readinto(frame):
                if size != len(frame):
                    raise RuntimeError("short frame during pipe check")
                if not frames:
                    time.sleep(0.1)
                checksum = zlib.crc32(frame)
                if checksum not in checksums:
                    verify(frame, "UYVY", w, h, number)
                    checksums.add(checksum)
                frames += 1
        if proc.wait() or frames != 40 or len(checksums) != 1:
            raise RuntimeError(f"pipe check failed, {frames} frames, {len(checksums)} checksums")
    print("PASS 100 ms reader pause, 40 identical frames")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("id", type=int, help="row ID in tests/data/matrix.csv")
    actions = parser.add_mutually_exclusive_group()
    actions.add_argument("--reference", type=Path, help="only generate the HDMI source chart (PPM)")
    actions.add_argument("--pause", action="store_true",
                         help="test a 100 ms reader pause on a high-rate static chart")
    actions.add_argument("--latency", type=int, metavar="RUNS",
                         help="time repeated starts and verify the first frame on a static chart")
    args = parser.parse_args()
    with REPORT.open(newline="") as f:
        table = {int(row["id"]): row for row in csv.DictReader(f)}
    if args.id not in table:
        parser.error("unknown timing ID")
    row = table[args.id]
    w, h = int(row["width"]), int(row["height"])
    rate = Fraction(row["fraction_Hz"])
    verify = [sys.executable, CHART, str(w), str(h), str(args.id)]
    print(f"Test {args.id}  {w}x{h}  {rate} Hz", flush=True)
    if args.reference:
        subprocess.run([*verify, "--reference", args.reference], check=True)
        return

    tool = runpy.run_path(str(CLI))

    def check_lock():
        _, width, height, current = tool["wait_for_lock"]()
        if (width, height, current) != (w, h, rate):
            raise RuntimeError(f"unexpected input {width}x{height} at {current} Hz")

    if args.latency is not None:
        if args.latency < 1:
            parser.error("--latency needs a positive number of starts")
        check_lock()
        check_latency(w, h, args.id, args.latency)
        check_lock()
        return
    if args.pause:
        if rate < 80:
            parser.error("--pause needs an input running at 80 Hz or higher")
        check_lock()
        check_pause(w, h, args.id)
        check_lock()
        return

    with tempfile.TemporaryDirectory() as tmp:
        lib = Path(tmp) / "liblt6911c-test.so"
        subprocess.run(["cc", "-O3", "-fopenmp", "-fPIC", "-shared",
                        ROOT / "tools/lt6911c-format.c", "-lyuv", "-o", lib], check=True)
        check_lock()
        subprocess.run([sys.executable, CLI, "--check", "60"], check=True, timeout=45)
        check_lock()
        # Keep conversion and chart analysis outside the real-time reader.
        # The four unpadded frames use up to 67.5 MiB at 4096x2160.
        with tempfile.TemporaryFile(dir="/dev/shm") as raw:
            subprocess.run([sys.executable, CLI, "--stream", "-", "--frames", "4"],
                           stdout=raw, check=True, timeout=30)
            if raw.tell() != w*h*2*4:
                raise RuntimeError("unexpected UYVY payload size")
            raw.seek(0)
            subprocess.run([*verify, "--library", lib], stdin=raw, check=True, timeout=30)
        check_lock()
    print(f"PASS mode {args.id}")


if __name__ == "__main__":
    try:
        main()
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        sys.exit(f"verify-mode: {exc}")
