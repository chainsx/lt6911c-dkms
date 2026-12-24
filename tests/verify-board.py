#!/usr/bin/env python3
"""Read-only cross-check of LT6911C subdevice enumeration on the RK3566."""
from fractions import Fraction
from pathlib import Path
import csv
import errno
import runpy

tool = runpy.run_path(str(Path(__file__).resolve().parents[1] / "tools" / "lt6911c-capture.py"))
nodes = [p.parent.name for p in Path("/sys/class/video4linux").glob("v4l-subdev*/name")
         if "_lt6911c " in p.read_text()]
if len(nodes) != 1:
    raise SystemExit("expected one LT6911C subdevice")
node = "/dev/" + nodes[0]
sizes = {(w, h): set(rates) for w, h, rates in tool["enum_formats"](node)}
cta = {Fraction(n * 1000, 1001) for n in (24, 30, 60)}
for size in ((1280, 720), (1920, 1080)):
    assert sizes[size] == cta | {24, 25, 30, 50, 60}, (size, sizes[size])
assert sizes[720, 480] == {Fraction(60000, 1001), 60}
assert sizes[720, 576] == {50}
assert sizes[2560, 1600] == {40}
assert sizes[3840, 2160] == {15, 20, 24, 25, 30, Fraction(24000, 1001), Fraction(30000, 1001)}
assert sizes[4096, 2160] == {15, 20, 24, 25, Fraction(24000, 1001)}

dv = {}
modelines = set()
with open(node, "rb", buffering=0) as fd:
    for i in range(256):
        try:
            # VIDIOC_SUBDEV_ENUM_DV_TIMINGS on arm64, BT fields after four
            # header words and the timing type.
            a = tool["pad_ioctl"](fd, 0xc0945662, i)
        except OSError as exc:
            if exc.errno == errno.EINVAL:
                break
            raise
        w, h, interlaced, polarity, clock, high = a[5:11]
        assert not interlaced and high == 0
        total = (w + sum(a[11:14])) * (h + sum(a[14:17]))
        rate = Fraction(clock, total)
        if a[21] & 4:  # V4L2_DV_FL_REDUCED_FPS
            assert a[21] & 2 and a[21] & 512
            rate *= Fraction(1000, 1001)
        # Convert the V4L2 porches and polarity bits into DRM modelines.
        flags = (1 if polarity & 2 else 2) | (4 if polarity & 1 else 8)
        modelines.add((w, h, w+a[11], w+sum(a[11:13]), w+sum(a[11:14]),
                       h+a[14], h+sum(a[14:16]), h+sum(a[14:17]),
                       round(rate * total / 1000), flags))
        if (w, h) == (2560, 1600):
            assert abs(rate - 40) < 0.001
            rate = Fraction(40)
        assert tool["decode_timings"](a[4:]) == (w, h, rate)
        dv.setdefault((w, h), set()).add(rate)
assert sizes == dv, "DV and frame interval enumerations disagree"
report = Path(__file__).resolve().parent / "data/matrix.csv"
with report.open(newline="") as f:
    verified = {(int(row["width"]), int(row["height"]), Fraction(row["fraction_Hz"]))
                for row in csv.DictReader(f) if row["result"] == "PASS"}
assert len(verified) == 79
assert verified == {(w, h, rate) for (w, h), rates in sizes.items() for rate in rates}, \
    "registered modes differ from the tested timing table"
with (report.parent / "modelines.csv").open(newline="") as f:
    entries = csv.reader(f)
    next(entries)
    expected = {tuple(map(int, row[1:])) for row in entries}
assert expected == modelines, f"DRM and V4L2 timing mismatch: {expected ^ modelines}"
print(f"{node}  sizes={len(sizes)} timings={sum(map(len, sizes.values()))}")
for size in ((720, 480), (720, 576), (1280, 720), (1920, 1080), (2560, 1600),
             (3840, 2160), (4096, 2160)):
    print(f"{size[0]}x{size[1]}  " + "  ".join(map(str, sorted(sizes[size]))))
print("PASS (enumeration only)")
