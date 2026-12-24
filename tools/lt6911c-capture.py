#!/usr/bin/env python3
"""Inspect HDMI timings, check RKCIF delivery, take snapshots or stream raw video."""
import argparse
import errno
import fcntl
from fractions import Fraction
import os
import math
from pathlib import Path
import re
import select
import signal
import struct
import subprocess
import sys
import tempfile
import time
import zlib

os.environ["LC_ALL"] = "C"
PROC = Path("/proc/rkcif_mipi_lvds")
HELPER = Path(__file__).resolve().with_name("lt6911c-stream")


FORMATS = ("UYVY", "YUYV", "VYUY", "YVYU", "NV16", "NV61", "NV12", "NV21",
           "I422", "I420", "YV12", "GRAY", "RGB24", "BGR24")


class NoSignal(RuntimeError):
    pass


class StartupError(RuntimeError):
    """No stable frames have been delivered yet. The input may still be training."""


class EmptyCapture(StartupError):
    """HDMI reports lock but RKCIF has received no frames."""


def warmup_frames(rate):
    # At 85 and 120 Hz the receiver can still resynchronize ~280 ms
    # after STREAMON. Check that interval before handing out a first frame.
    return max(8, math.ceil(rate / (2 if rate >= 80 else 4)))


def stride(w):
    return (w * 2 + 7) & ~7


def unpad(data, w, h):
    step = stride(w)
    if len(data) != step * h:
        raise RuntimeError("incorrect snapshot length")
    if step == w*2:
        return data
    return b"".join(data[pos:pos+w*2] for pos in range(0, step*h, step))


def output_bytes(fmt, w, h):
    if fmt not in FORMATS:
        raise ValueError("unknown pixel format")
    if fmt in ("NV12", "NV21", "I420", "YV12"):
        if h % 2:
            raise ValueError("4:2:0 requires even height")
        return w*h*3//2
    return w*h*({"GRAY": 1, "RGB24": 3, "BGR24": 3}.get(fmt, 2))


def pad_ioctl(fd, command, *inputs):
    # Linux 6.1 arm64 UAPI. The reserved/stream fields are zero for pad 0.
    n = (command >> 16 & 0x3fff) // 4
    buf = bytearray(n * 4)
    struct.pack_into(f"={len(inputs)}I", buf, 0, *inputs)
    fcntl.ioctl(fd, command, buf)
    return struct.unpack(f"={n}I", buf)


def decode_timings(dv):
    """Decode one packed v4l2_dv_timings on little-endian arm64."""
    kind, w, h, interlaced, _, low, high = dv[:7]
    clock = low | (high << 32)
    if kind or interlaced or not (w and h and clock):
        raise NoSignal("no supported progressive HDMI timing")
    total = (w + sum(dv[7:10])) * (h + sum(dv[10:13]))
    rate = Fraction(clock, total)
    if dv[17] & 4:  # V4L2_DV_FL_REDUCED_FPS
        rate *= Fraction(1000, 1001)
    if (w, h) == (2560, 1600) and abs(rate - 40) < Fraction(1, 1000):
        rate = Fraction(40)  # Match the driver's rounded EDID timing.
    return w, h, rate


def query_mode(fd):
    # A source change between media-ctl and G_FRAME_INTERVAL could combine
    # an old size with a new rate. QUERY_DV_TIMINGS gives one locked snapshot.
    try:
        return decode_timings(pad_ioctl(fd, 0x80845663))
    except OSError as exc:
        if exc.errno not in (errno.ENOLINK, errno.ENOLCK, errno.ERANGE, errno.EAGAIN):
            raise
        raise NoSignal("no supported HDMI signal locked") from exc


def enum_formats(node):
    # VIDIOC_SUBDEV_ENUM_FRAME_SIZE / INTERVAL, UYVY8_2X8, ACTIVE.
    code = 0x2006
    with open(node, "rb", buffering=0) as fd:
        for i in range(256):
            try:
                fields = pad_ioctl(fd, 0xc040564a, i, 0, code, 0, 0, 0, 0, 1)
            except OSError as exc:
                if i and exc.errno == errno.EINVAL:
                    return
                raise
            w, h = fields[3], fields[5]
            rates = set()
            for j in range(256):
                try:
                    fields = pad_ioctl(fd, 0xc040564b, j, 0, code, w, h, 0, 0, 1)
                except OSError as exc:
                    if j and exc.errno == errno.EINVAL:
                        break
                    raise
                rates.add(Fraction(fields[6], fields[5]))
            yield w, h, sorted(rates)


def probe(list_modes=False, quiet=False):
    for media in sorted(Path("/dev").glob("media[0-9]*")):
        topology = subprocess.run(["media-ctl", "-d", media, "-p"],
                                  text=True, stdout=subprocess.PIPE)
        entities = topology.stdout.split("- entity ")[1:]
        bridge = next((e for e in entities if "_lt6911c " in e.partition("\n")[0]), None)
        stream = next((e for e in entities if ": stream_cif_mipi_id0 " in e.partition("\n")[0]), None)
        if not (bridge and stream):
            continue
        subdev = re.search(r"device node name (/dev/v4l-subdev\d+)", bridge)
        node = re.search(r"device node name (/dev/video\d+)", stream)
        if not (subdev and node):
            raise RuntimeError("incomplete LT6911C media graph")
        if list_modes:
            print("Driver timing candidates (actual HDMI modes depend on source and EDID)")
            for w, h, rates in sorted(enum_formats(subdev[1])):
                print(f"{w}x{h}  " + "  ".join(f"{float(r):.3f}".rstrip("0").rstrip(".")
                                                for r in rates))
            return
        if not quiet:
            print(f"{media}  {subdev[1]} -> {node[1]}  {bridge.split(' (')[0]}", file=sys.stderr)
        with open(subdev[1], "rb", buffering=0) as fd:
            w, h, fps = query_mode(fd)
        if not quiet:
            print(f"HDMI {w}x{h}p{float(fps):.6g} ({fps} Hz)  UYVY  stride={stride(w)}  "
                  f"bytes/frame={stride(w)*h}", file=sys.stderr)
        return node[1], w, h, fps
    raise RuntimeError("LT6911C and stream_cif_mipi_id0 not found on the same media device")


def wait_for_lock(seconds=3):
    """Allow the firmware to finish training after a recent source switch."""
    deadline = time.monotonic() + seconds
    while True:
        try:
            mode = probe(quiet=True)
        except NoSignal:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.5)
            continue
        video, w, h, rate = mode
        print(f"{video}  HDMI {w}x{h}p{float(rate):.6g} ({rate} Hz)  UYVY  "
              f"stride={stride(w)}  bytes/frame={stride(w)*h}", file=sys.stderr)
        return mode


def bridge_name():
    names = [p for p in Path("/sys/class/video4linux").glob("v4l-subdev*/name")
             if "_lt6911c " in p.read_text()]
    if len(names) != 1:
        raise RuntimeError("expected one LT6911C subdevice")
    return names[0].parent


def monitor():
    """Read idle V4L2 source change events without opening a video stream."""
    node = "/dev/" + bridge_name().name
    with open(node, "rb", buffering=0) as fd:
        pad_ioctl(fd, 0x4020565a, 5)  # VIDIOC_SUBSCRIBE_EVENT, SOURCE_CHANGE
        poller = select.poll()
        poller.register(fd, select.POLLPRI)
        previous = None
        while True:
            try:
                w, h, fps = query_mode(fd)
                current = f"locked {w}x{h} {fps} Hz"
            except NoSignal:
                current = "no supported signal"
            if current != previous:
                print(time.strftime("%Y-%m-%d %H:%M:%S"), current, flush=True)
                previous = current
            if not poller.poll()[0][1] & select.POLLPRI:
                raise RuntimeError("subdevice unavailable")
            pad_ioctl(fd, 0x80885659)  # VIDIOC_DQEVENT


def png_bytes(data, w, h, rgb=False):
    # The J2 bridge sends full-range BT.601 UYVY, including for HD inputs.
    def chunk(tag, payload):
        return (struct.pack(">I", len(payload)) + tag + payload +
                struct.pack(">I", zlib.crc32(tag + payload)))

    rows = bytearray()
    clip = bytes(256) + bytes(range(256)) + b"\xff" * 256
    for row in range(h):
        rows.append(0)
        if rgb:
            rows.extend(data[row*w*3:(row+1)*w*3])
            continue
        for u, y0, v, y1 in struct.iter_unpack("4B", data[row*w*2:(row+1)*w*2]):
            u, v = u - 128, v - 128
            r = 256 + ((359*v + 128) >> 8)
            g = 256 + ((128 - 88*u - 183*v) >> 8)
            b = 256 + ((454*u + 128) >> 8)
            rows.extend((clip[y0+r], clip[y0+g], clip[y0+b],
                         clip[y1+r], clip[y1+g], clip[y1+b]))
    return (b"\x89PNG\r\n\x1a\n" +
            chunk(b"IHDR", struct.pack(">2I5B", w, h, 8, 2, 0, 0, 0)) +
            chunk(b"IDAT", zlib.compress(rows, 3)) + chunk(b"IEND", b""))


def check_counters(start, end, w, h):
    if not (start and end):
        raise RuntimeError("no active RKCIF statistics during capture")
    keys = r"all err count|csi over flow|csi bandwidth lack|csi size err|err [^:\n]+"

    def counters(snapshot):
        return {key: int(val) for key, val in re.findall(rf"({keys}):\s*(\d+)", snapshot)}

    initial, final = counters(start), counters(end)
    for line in end.splitlines():
        if line.strip().startswith(("src subdev:", "lanes:", "format:", "fps:", "frame out:")):
            print(line.strip())
    if ("lanes:4" not in end or not any(f"format:UYVY/{row}x{h}(" in end for row in (w*2, stride(w))) or
            f"format:UYVY8_2X8/{w}x{h}@" not in end):
        raise RuntimeError("RKCIF lanes or format mismatch")
    if not {"all err count", "err crc", "err ecc2", "csi size err"} <= final.keys():
        raise RuntimeError("missing RKCIF error counters")
    for key, value in final.items():
        print(f"{key}: {initial.get(key)} -> {value}")
    if initial != final:
        raise RuntimeError("RKCIF errors changed during steady capture")


def capture(node, w, h, fps, count, output):
    fps = float(fps)
    skip = warmup_frames(fps)
    # Only save one frame for snapshots. The long test never writes raw video to disk.
    with tempfile.TemporaryDirectory() as folder, tempfile.TemporaryFile() as log:
        raw = Path(folder) / "frame.uyvy"
        cmd = ["v4l2-ctl", "-d", node, "--verbose",
               f"--set-fmt-video=width={w},height={h},pixelformat=UYVY",
               "--stream-mmap=6", f"--stream-skip={skip}", f"--stream-count={count}",
               f"--stream-to={raw if output else os.devnull}"]
        start = time.monotonic()
        timeout = start + 6 + (count + skip) * 1.6 / fps
        startup_deadline = start + (3 if h == 2160 else 6) + skip / fps
        last_count, progress = 0, start
        received = False
        first = last = None
        with subprocess.Popen(cmd, stdout=log, stderr=subprocess.STDOUT) as proc:
            try:
                if output:
                    proc.wait(timeout=10)
                else:
                    time.sleep((skip + 4) / fps)
                    while proc.poll() is None:
                        now = time.monotonic()
                        stats = PROC.read_text()
                        frames = re.search(r"frame out:\s*(\d+)", stats)
                        if frames and int(frames[1]):
                            received = True
                        if frames and int(frames[1]) > skip:
                            first = first or stats
                            last = stats
                            if int(frames[1]) != last_count:
                                last_count, progress = int(frames[1]), now
                        if first is None and now > startup_deadline:
                            if not received:
                                raise EmptyCapture("no video buffers")
                            raise StartupError("timed out starting HDMI capture")
                        if now > timeout or (first is not None and now - progress > 2):
                            raise RuntimeError("timed out during HDMI capture")
                        time.sleep(0.1)
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait()
        log.seek(0)
        text = log.read().decode(errors="replace")
        records = re.findall(r"cap dqbuf:.*?seq:\s*(\d+) bytesused:\s*(\d+) ts:\s*([\d.]+)", text)
        if proc.returncode or len(records) != count + skip:
            raise RuntimeError(f"received {len(records)}/{count + skip} buffers\n{text[-600:]}")
        # A long interval while locking the receiver can indicate lost
        # synchronization, even if the next buffer has the correct size.
        warmup = [float(ts) for _, _, ts in records[:skip+1]]
        if any(not 0.5 < (b-a)*fps < 1.5 for a, b in zip(warmup, warmup[1:])):
            raise StartupError("unstable timestamps during stream startup")
        records = records[skip:]
        if any(int(size) != stride(w)*h for _, size, _ in records):
            raise RuntimeError("short or oversized UYVY buffer")
        if output:
            data = unpad(raw.read_bytes(), w, h)
            if output.suffix.lower() == ".png":
                data = png_bytes(data, w, h)
            with output.open("xb") as dest:
                dest.write(data)
            print(f"Saved {output}")
            return
        ts = [float(t) for _, _, t in records]
        seq = [int(number) for number, _, _ in records]
        gaps = sum(b != a + 1 for a, b in zip(seq, seq[1:]))
        delta = [b-a for a, b in zip(ts, ts[1:])]
        irregular = sum(not 0.5 < dt*fps < 1.5 for dt in delta)
        rate = (count-1) / (ts[-1]-ts[0]) if ts[-1] > ts[0] else 0
        print(f"frames={count}  bytes={count*stride(w)*h}  fps={rate:.4f}  seq_gaps={gaps}  "
              f"irregular={irregular}  dt_ms={min(delta)*1000:.3f}..{max(delta)*1000:.3f}")
        check_counters(first, last, w, h)
        if gaps or irregular or abs(rate - fps) > fps * 0.02:
            raise RuntimeError("unstable frame delivery")
        print("PASS")


def retry_startup(mode, empty):
    # The kernel driver owns relock and recovery.  A diagnostic retry only
    # waits for its standard source-change path and never writes a device
    # private sysfs control.
    time.sleep(0.4)
    if wait_for_lock() != mode:
        raise RuntimeError("HDMI changed during startup, use --reconnect")


def capture_checked(mode, count, output):
    # Only restart on a failed warm-up. A gap after warm-up, a counter
    # increment, a write failure or a change of mode must fail the check.
    empty = 0
    for attempt in range(3):
        try:
            return capture(*mode, count, output)
        except StartupError as exc:
            if attempt == 2:
                raise
            print(f"Unstable startup ({exc}), retrying", file=sys.stderr)
            empty = empty + 1 if isinstance(exc, EmptyCapture) else 0
            retry_startup(mode, empty)


def parse_rate(value):
    aliases = {"23.976": "24000/1001", "29.97": "30000/1001", "59.94": "60000/1001"}
    try:
        fps = Fraction(aliases.get(value, value))
    except (ValueError, ZeroDivisionError) as exc:
        raise argparse.ArgumentTypeError("invalid frame rate") from exc
    if not 1 <= fps <= 240 or fps.denominator > 100000:
        raise argparse.ArgumentTypeError("use a rate between 1 and 240 Hz")
    return fps


def output_format(mode, size, fps):
    _, iw, ih, rate = mode
    w, h = iw, ih
    if size is not None:
        found = re.fullmatch(r"(\d+)x(\d+)", size)
        if not found:
            raise ValueError("expected --size WIDTHxHEIGHT")
        w, h = map(int, found.groups())
        if not (0 < w <= iw and 0 < h <= ih and w % 2 == 0):
            raise ValueError("need a positive downscale size with even width")
    target = fps if fps is not None else rate
    if target > rate:
        raise ValueError(f"output rate exceeds HDMI rate ({float(rate):.6g} Hz)")
    ratio = Fraction(target) / Fraction(rate)
    if ratio.denominator > 0xffffffff:
        raise ValueError("rate denominator too large")
    return w, h, ratio


def check_reconnect_size(args):
    # A smaller or slower signal can be temporary. Impossible combinations
    # should fail immediately even when HDMI is currently disconnected.
    w, h, _ = output_format((None, 4096, 2160, Fraction(120)), args.size, args.fps)
    output_bytes(args.format, w, h)
    for iw, ih, rates in enum_formats("/dev/" + bridge_name().name):
        if w <= iw and h <= ih and any(args.fps is None or args.fps <= rate for rate in rates):
            return
    raise ValueError("no supported input can supply this output size and frame rate")


def fit_size(iw, ih, w, h):
    """Fit square pixels to the canvas. Packed UYVY requires pairs of pixels."""
    if iw * h > w * ih:
        return w, max(1, (w * ih + iw // 2) // iw)
    return max(2, 2 * ((h * iw + ih) // (2 * ih))), h


def stream_command(mode, args, count):
    node, iw, ih, rate = mode
    w, h, ratio = output_format(mode, args.size, args.fps)
    aw, ah = fit_size(iw, ih, w, h) if args.fit else (w, h)
    fmt = args.format
    length = output_bytes(fmt, w, h)
    if not os.access(HELPER, os.X_OK):
        raise RuntimeError("build the stream helper with tools/lt6911c-build-stream.sh")
    skip = 0 if args.low_latency else warmup_frames(rate)
    matrix = args.matrix or ("601-limited" if ih == 2160 else "601-full")
    cmd = [HELPER, node, *map(str, (iw, ih, w, h, aw, ah, ratio.numerator,
                                    ratio.denominator, count, skip, float(rate))), fmt, matrix]
    if args.low_latency:
        cmd.append("--low-latency")
    details = f", {length} bytes/frame"
    if (w, h) != (aw, ah):
        details += f", picture {aw}x{ah}"
    print(f"Output {w}x{h} {fmt}, {rate*ratio} Hz{details}", file=sys.stderr)
    return cmd, w, h, length


def stream(mode, args):
    # Reopen after transient synchronization failures, only before the first
    # complete output frame. A partial file/pipe is never silently restarted.
    signal.signal(signal.SIGTERM, on_term)
    cmd, w, h, length = stream_command(mode, args, 1 if args.save else args.frames)
    if args.save:
        dest = tempfile.TemporaryFile(dir="/dev/shm")
    elif args.stream != "-":
        dest = open(args.stream, "xb")
    else:
        dest = None
    empty = 0
    try:
        for attempt in range(3):
            status, emitted, starved = run_segment(cmd, dest, watch=False)
            if not status:
                break
            if emitted or attempt == 2:
                raise RuntimeError("capture stopped due to unstable signal")
            print("Unstable startup, retrying", file=sys.stderr)
            empty = empty + 1 if starved else 0
            retry_startup(mode, empty)
        if args.save:
            dest.seek(0)
            data = dest.read()
    finally:
        if dest is not None:
            dest.close()
    if args.save:
        if len(data) != length:
            raise RuntimeError("incorrect converted frame length")
        if args.save.suffix.lower() == ".png":
            data = png_bytes(data, w, h, rgb=True)
        with args.save.open("xb") as dest:
            dest.write(data)
        print(f"Saved {args.save}")


def run_segment(cmd, dest, watch=True):
    # The helper alone writes raw data. Preserve the same pipe across opens.
    proc = subprocess.Popen([*cmd, "--watch"] if watch else cmd, stdout=dest, stderr=subprocess.PIPE,
                            env=dict(os.environ, OMP_WAIT_POLICY="PASSIVE"), text=True)
    log = ""
    try:
        with proc.stderr:
            for line in proc.stderr:
                log += line
                print(line, end="", file=sys.stderr)
        proc.wait()
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(4)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
    if proc.returncode not in (0, os.EX_TEMPFAIL):
        raise RuntimeError(f"capture process exited with status {proc.returncode}")
    match = re.search(r"input=(\d+) output=(\d+)", log)
    return proc.returncode, int(match[2]) if match else 0, "no video buffers" in log


def reconnect(args, dest):
    remaining = args.frames
    waiting = None
    while True:
        try:
            mode = probe(quiet=True)
            output_format(mode, args.size, args.fps)
        except (NoSignal, ValueError) as exc:
            if waiting != str(exc):
                print(f"Waiting for compatible HDMI input ({exc})", file=sys.stderr)
            waiting = str(exc)
            time.sleep(0.15 if args.low_latency else 0.6)
            continue
        waiting = None
        print(f"HDMI locked {mode[1]}x{mode[2]} {mode[3]} Hz", file=sys.stderr)
        cmd, _, _, _ = stream_command(mode, args, remaining)
        status, emitted, starved = run_segment(cmd, dest)
        if remaining:
            remaining -= emitted
            if remaining == 0:
                return
        if not status:
            raise RuntimeError("capture ended before requested output count")
        time.sleep(0.15 if args.low_latency else 0.6)


def on_term(signum, frame):
    raise SystemExit(128 + signum)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_mutually_exclusive_group()
    actions.add_argument("--monitor", action="store_true", help="observe idle HDMI source change events")
    actions.add_argument("--list-modes", action="store_true", help="list input timing candidates")
    actions.add_argument("--check", type=int, metavar="FRAMES", help="check at least 60 input frames")
    actions.add_argument("--save", type=Path, metavar="FILE", help="save .png, .raw or a file named by format")
    actions.add_argument("--stream", metavar="FILE", help="write raw frames to a new file or -")
    parser.add_argument("--frames", type=int, metavar="N", help="output count (default continuous for -)")
    parser.add_argument("--size", metavar="WxH", help="downscale output with libyuv")
    parser.add_argument("--fit", action="store_true", help="keep aspect ratio and pad --size with black")
    parser.add_argument("--fps", type=parse_rate, help="output frame rate, e.g. 30 or 30000/1001")
    parser.add_argument("--format", type=str.upper, choices=FORMATS,
                        help="raw output format (default UYVY)")
    parser.add_argument("--matrix", choices=["601-full", "601-limited", "709-full", "709-limited"],
                        help="YUV interpretation for RGB and padding (601-limited at 2160p, 601-full otherwise)")
    parser.add_argument("--reconnect", action="store_true",
                        help="wait for HDMI and reopen on signal changes (fixed --stream --size)")
    parser.add_argument("--low-latency", action="store_true",
                        help="deliver the first complete buffer without warm-up or a reconnect tail. "
                             "A source change can expose transition frames")
    args = parser.parse_args()
    if args.low_latency and not (args.stream or args.save):
        parser.error("--low-latency requires --stream or --save")
    if args.check is not None and args.check < 60:
        parser.error("--check needs at least 60 frames")
    if (args.format or args.matrix) and not (args.save or args.stream):
        parser.error("--format and --matrix require --save or --stream")
    if args.save:
        suffix = args.save.suffix[1:].upper()
        if suffix not in (*FORMATS, "RAW", "PNG") or args.save.exists():
            parser.error("--save requires a new .png, .raw or format-specific path")
        if suffix != "RAW":
            required = "RGB24" if suffix == "PNG" else suffix
            if args.format and args.format != required:
                parser.error("output format conflicts with filename")
            args.format = required
    args.format = args.format or "UYVY"
    if args.size is not None and not (args.save or args.stream):
        parser.error("--size requires --save or --stream")
    if args.fit and args.size is None:
        parser.error("--fit requires --size")
    if (args.fps is not None or args.frames is not None) and not args.stream:
        parser.error("--fps and --frames require --stream")
    if args.frames is not None and not 1 <= args.frames <= 0xffffffff:
        parser.error("--frames must be positive")
    if args.stream and args.stream != "-" and args.frames is None:
        parser.error("give --frames to bound the output file")
    args.frames = args.frames or 0
    if args.monitor:
        monitor()
        return
    if args.reconnect:
        if not args.stream or not args.size:
            parser.error("--reconnect requires --stream and fixed --size")
        try:
            check_reconnect_size(args)
        except ValueError as exc:
            parser.error(str(exc))
        signal.signal(signal.SIGTERM, on_term)
        if args.stream == "-":
            reconnect(args, None)
        else:
            with open(args.stream, "xb") as dest:
                reconnect(args, dest)
        return
    mode = wait_for_lock() if args.stream or args.save or args.check else probe(args.list_modes)
    fallback = args.save and (args.format == "UYVY" or
                              (args.save.suffix.lower() == ".png" and mode[2] != 2160 and
                               args.matrix in (None, "601-full")))
    if args.stream or (args.save and (args.low_latency or args.size or not fallback or os.access(HELPER, os.X_OK))):
        try:
            stream(mode, args)
        except ValueError as exc:
            parser.error(str(exc))
    elif args.save or args.check:
        capture_checked(mode, args.check or 1, args.save)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(130)
    except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
        sys.exit(f"lt6911c: {exc}")
