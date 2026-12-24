#!/usr/bin/env python3
"""Validate UYVY bars and all 14 output layouts."""
import argparse
import ctypes as ct
from pathlib import Path
import runpy
import sys

TOOLS = Path(__file__).resolve().parents[1] / "tools"
cli = runpy.run_path(str(TOOLS / "lt6911c-capture.py"))
# Expected YUV values for white, yellow, cyan, green, magenta, red, blue, black.
YUV = [(255, 128, 128), (226, 0, 149), (179, 172, 0), (150, 42, 19),
       (105, 214, 237), (76, 84, 255), (29, 255, 107), (0, 128, 128)]


def pixel(frame, name, w, h, x, y):
    n, k = w*h, y*w+x
    start = 2*k
    if name in ("UYVY", "YUYV", "VYUY", "YVYU"):
        order = name.replace("Y", "L", 1)
        return tuple(frame[start + order.index(c)] for c in "LUV")
    if name == "GRAY":
        return (frame[k],)
    if name in ("RGB24", "BGR24"):
        rgb = frame[k*3:k*3+3]
        return tuple(rgb if name == "RGB24" else rgb[::-1])
    step = 2 if name in ("NV12", "NV21", "I420", "YV12") else 1
    c = (y//step)*w+x
    if name.startswith("NV"):
        u, v = frame[n+c:n+c+2]
    else:
        u, v = frame[n+c//2], frame[n+n//(2*step)+c//2]
    if name in ("NV61", "NV21", "YV12"):
        u, v = v, u
    return (frame[k], u, v)


def verify(frame, name, w, h, number):
    length = cli["output_bytes"](name, w, h)
    if len(frame) != length:
        raise ValueError(f"{name} length {len(frame)} != {length}")
    mid = list(range(8))
    identifier = [0 if number & (1 << k) else 7 for k in mid]
    # Include the first and last rows and both ends of each stripe to expose
    # stale frames, line wrap and incorrect chroma offsets.
    for y, bars in [(0, [0]*8), (h//16, mid[::-1]), (h//4, mid), (h//2, mid),
                    (11*h//16, identifier), (15*h//16, mid[3:]+mid[:3]), (h-1, [0]*8)]:
        for k, color in enumerate(bars):
            for position in (1, 2, 3):
                x = ((4*k+position)*w//32) & ~1
                actual = pixel(frame, name, w, h, x, y)
                expected = YUV[color][:len(actual)]
                if name in ("RGB24", "BGR24"):
                    expected = tuple(255 if (7, 6, 3, 2, 5, 4, 1, 0)[color] & bit else 0 for bit in (4, 2, 1))
                if max(abs(v-t) for v, t in zip(actual, expected)) > 34:
                    raise ValueError(f"{name} ({x},{y}) {actual} != {expected}")


class Output(ct.Structure):
    _fields_ = [("w", ct.c_uint), ("h", ct.c_uint), ("code", ct.c_uint32),
                ("length", ct.c_size_t), ("data", ct.c_void_p), ("scratch", ct.c_void_p),
                ("matrix", ct.c_void_p)]


def convert_all(frame, library, w, h, number):
    lib = ct.CDLL(str(library.resolve()))
    lib.lt_output_init.argtypes = [ct.POINTER(Output), ct.c_char_p, ct.c_uint, ct.c_uint, ct.c_char_p]
    lib.lt_convert.argtypes = [ct.POINTER(Output), ct.c_char_p]
    lib.lt_convert.restype = ct.c_void_p
    lib.lt_output_free.argtypes = [ct.POINTER(Output)]
    lib.lt_output_free.restype = None
    # Derive a reference matrix from the known white and red bars.
    white = pixel(frame, "UYVY", w, h, w//16 & ~1, h//2)[0]
    red = pixel(frame, "UYVY", w, h, (w*11//16) & ~1, h//2)[0]
    matrix = ("709" if red < 69 else "601") + ("-limited" if white < 246 else "-full")
    for name in cli["FORMATS"]:
        out = Output()
        if lib.lt_output_init(ct.byref(out), name.encode(), w, h, matrix.encode()):
            raise ValueError(f"could not initialize {name}")
        try:
            ptr = lib.lt_convert(ct.byref(out), frame)
            if not ptr:
                raise ValueError(f"failed to convert {name}")
            verify(ct.string_at(ptr, out.length), name, w, h, number)
        finally:
            lib.lt_output_free(ct.byref(out))


def reference_ppm(w, h, number):
    """Source-side RGB reference. Display pixel-for-pixel with no scaling."""
    colors = [bytes(255 if mask & bit else 0 for bit in (4, 2, 1))
              for mask in (7, 6, 3, 2, 5, 4, 1, 0)]
    middle = list(range(8))
    bits = [0 if number & (1 << k) else 7 for k in middle]

    def row(indices):
        line = bytearray(b"".join(colors[indices[x*8//w]] for x in range(w)))
        line[:12] = line[-12:] = colors[0]*4
        return line

    result = bytearray(f"P6\n{w} {h}\n255\n".encode())
    for start, stop, pattern in (
            (0, 4, [0]*8), (4, h//8, middle[::-1]), (h//8, 5*h//8, middle),
            (5*h//8, 6*h//8, bits), (6*h//8, 7*h//8, middle),
            (7*h//8, h-4, middle[3:]+middle[:3]), (h-4, h, [0]*8)):
        result.extend(row(pattern) * (stop-start))
    return result


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("width", type=int)
    p.add_argument("height", type=int)
    p.add_argument("number", type=int)
    p.add_argument("--format", choices=cli["FORMATS"], default="UYVY")
    p.add_argument("--library", type=Path, help="test all conversions on first UYVY frame")
    p.add_argument("--reference", type=Path, help="write the HDMI source pattern as a new PPM file")
    args = p.parse_args()
    if not (320 <= args.width <= 4096 and 200 <= args.height <= 2160 and
            args.width % 2 == 0 and 0 <= args.number < 256):
        p.error("invalid picture size or eight-bit test number")
    if args.reference:
        with args.reference.open("xb") as dest:
            dest.write(reference_ppm(args.width, args.height, args.number))
        return
    if args.library and args.format != "UYVY":
        p.error("--library requires UYVY input")
    n = 0
    length = cli["output_bytes"](args.format, args.width, args.height)
    frame = bytearray(length)
    while count := sys.stdin.buffer.readinto(frame):
        if count != length:
            raise SystemExit(f"partial final frame ({count}/{length})")
        verify(frame, args.format, args.width, args.height, args.number)
        if not n and args.library:
            convert_all(bytes(frame), args.library, args.width, args.height, args.number)
        n += 1
    if not n:
        raise SystemExit("empty input")
    print(f"verified {n} {args.format} frames, conversions={len(cli['FORMATS']) if args.library else 0}")


if __name__ == "__main__":
    main()
