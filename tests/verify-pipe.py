#!/usr/bin/env python3
"""Check stalled consumers and immediate reopen on a board with stable HDMI."""
import os
from pathlib import Path
import select
import subprocess
import sys

CLI = Path(__file__).resolve().parents[1] / "tools/lt6911c-capture.py"
CMD = [sys.executable, CLI, "--reconnect", "--stream", "-", "--size", "640x480",
       "--format", "NV12", "--fit", "--fps", "20", "--frames", "16"]


def stall(terminate):
    with subprocess.Popen(CMD, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as proc:
        try:
            if not select.select([proc.stdout], [], [], 15)[0] or not os.read(proc.stdout.fileno(), 512):
                raise RuntimeError("no output from capture helper")
            # Stop reading in the middle of a frame while keeping the pipe open.
            if terminate:
                proc.terminate()
            status = proc.wait(timeout=8)
            log = proc.stderr.read().decode(errors="replace")
            if terminate:
                if status != 143:
                    raise RuntimeError(f"unexpected termination status {status}\n{log}")
            elif status != 1 or "write frame: Connection timed out" not in log or log.count("HDMI locked") != 1:
                raise RuntimeError(f"write failure retried or missed\n{log}")
        finally:
            if proc.poll() is None:
                proc.terminate()
                proc.wait(timeout=6)


if __name__ == "__main__":
    stall(terminate=True)
    stall(terminate=False)
    result = subprocess.run(CMD, check=True, stdout=subprocess.PIPE, timeout=20)
    if len(result.stdout) != 640 * 480 * 3 // 2 * 16:
        sys.exit("short stream after reopening the receiver")
    print("PASS blocked pipe termination, write timeout and reopen")
