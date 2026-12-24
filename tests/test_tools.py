"""Run with python3 -B -m unittest discover -s tests."""
import contextlib
import csv
import errno
from fractions import Fraction
import io
from pathlib import Path
import runpy
import shutil
import subprocess
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
import zlib

TOOLS = Path(__file__).resolve().parents[1] / "tools"
capture = runpy.run_path(str(TOOLS / "lt6911c-capture.py"))
boot = runpy.run_path(str(TOOLS / "lt6911c-bootenv.py"))
edid = runpy.run_path(str(TOOLS / "lt6911c-edid.py"))
configure = boot["configure"]


class EdidTests(unittest.TestCase):
    def setUp(self):
        data = bytearray(128)
        data[:12] = edid["J2"]
        data[21:23] = bytes([89, 50])
        data[54:56] = bytes.fromhex("02 3a")
        data[72:74] = bytes.fromhex("ad 4a")
        data[93] = 0xfd
        data[95] = 40
        self.native = edid["checksum"](data)

    def test_uhd_timings(self):
        with (Path(__file__).parent / "data/modelines.csv").open(newline="") as f:
            timings = [row for row in csv.DictReader(f) if row["width"] == "3840"]
        self.assertEqual(len(timings), 7)
        clocks = set()
        for rate in edid["CLOCKS"]:
            data = edid["generate"](self.native, rate)
            self.assertTrue(edid["is_generated"](data))
            clock = int.from_bytes(data[54:56], "little") * 10
            clocks.add(clock)
            row, = [r for r in timings if abs(int(r["clock_kHz"]) - clock) <= 5]
            self.assertEqual(3840 + data[57], int(row["htotal"]))
            self.assertEqual(2160 + data[60], int(row["vtotal"]))
            self.assertEqual(data[62:66], bytes([48, 32, 0x35, 0]))
            self.assertEqual(data[71], 0x1a)
            self.assertEqual(data[72:84], self.native[72:84])
            self.assertLess(abs(clock * 1000 / int(row["htotal"]) / int(row["vtotal"]) -
                                capture["parse_rate"](rate)), 0.001)
        self.assertEqual(len(clocks), len(timings))

    def test_refuse_foreign_and_damaged_edids(self):
        generated = edid["generate"](self.native, "30")
        for data in (b"", self.native[:-1], bytes(128), generated, self.native + self.native):
            with self.assertRaises(ValueError):
                edid["generate"](data, "30")
        self.assertFalse(edid["is_generated"](self.native))
        self.assertFalse(edid["is_generated"](generated[:-1] + bytes([generated[-1] ^ 1])))


class EnvironmentTests(unittest.TestCase):
    def test_merge(self):
        original = ('# keep\nfdtfile=rockchip/rk3566-radxa-zero3.dtb\nuser_overlays=uart3\n'
                    'extraargs=cma=256M initcall_blacklist=abc,xyz test="a b"\n')
        edited = configure(original)
        self.assertIn('user_overlays=uart3 radxa-zero3-lt6911c\n', edited)
        self.assertIn('initcall_blacklist=abc,xyz,rkcif_clr_unready_dev', edited)
        self.assertIn('test="a b"', edited)
        self.assertIn('cma=256M', edited)
        self.assertEqual(edited, configure(edited))

    def test_missing_keys(self):
        self.assertEqual(configure(""), "user_overlays=radxa-zero3-lt6911c\n"
                         "extraargs=initcall_blacklist=rkcif_clr_unready_dev\n")

    def test_conflict(self):
        for settings in ("overlays=spi1 camera-v2", "user_overlays=imx415",
                         "user_overlays=one\nuser_overlays=two"):
            with self.subTest(settings=settings), self.assertRaises(ValueError):
                configure(settings)


class CaptureTests(unittest.TestCase):
    def test_empty_sessions_wait_for_kernel_relock(self):
        mode = ("/dev/video0", 3840, 2160, Fraction(30))
        lost = capture["EmptyCapture"]("no frames")
        for changed in (False, True):
            read = Mock(side_effect=[lost, lost, None])
            probe = Mock(side_effect=[mode, None if changed else mode, mode])
            with patch.dict(capture["capture_checked"].__globals__, capture=read,
                            wait_for_lock=probe), patch("time.sleep"), \
                    contextlib.redirect_stderr(io.StringIO()):
                if changed:
                    with self.assertRaisesRegex(RuntimeError, "HDMI changed"):
                        capture["capture_checked"](mode, 60, None)
                else:
                    capture["capture_checked"](mode, 60, None)

    def test_uhd_low_latency(self):
        args = SimpleNamespace(size=None, fps=None, fit=False, format="UYVY",
                               matrix=None, low_latency=True)
        mode = ("/dev/video0", 4096, 2160, Fraction(25))
        with patch("os.access", return_value=True), contextlib.redirect_stderr(io.StringIO()):
            cmd, w, h, length = capture["stream_command"](mode, args, 3)
            self.assertEqual((w, h, length), (4096, 2160, 17694720))
            self.assertEqual(cmd[11], "0")
            self.assertEqual(cmd[-2:], ["601-limited", "--low-latency"])
            args.low_latency = False
            args.matrix = "709-full"
            cmd = capture["stream_command"](mode, args, 3)[0]
            self.assertEqual(cmd[11], "8")
            self.assertEqual(cmd[-1], "709-full")

    def test_diagnostic_retry_scope(self):
        mode = ("/dev/video0", 1280, 800, Fraction(85))
        startup = capture["StartupError"]("no first frame")
        for errors, expect, calls in (([startup, None], None, 2),
                                      ([startup]*3, "no first frame", 3),
                                      ([RuntimeError("dropped frame")], "dropped frame", 1)):
            read = Mock(side_effect=errors)
            with patch.dict(capture["capture_checked"].__globals__, capture=read,
                            wait_for_lock=lambda: mode), patch("time.sleep"), \
                    contextlib.redirect_stderr(io.StringIO()):
                if expect:
                    with self.assertRaisesRegex(RuntimeError, expect):
                        capture["capture_checked"](mode, 60, None)
                else:
                    capture["capture_checked"](mode, 60, None)
                self.assertEqual(read.call_count, calls)

    def test_reconnect_limits(self):
        modes = [(800, 600, [Fraction(11999, 100)]), (1920, 1080, [60]), (2560, 1600, [40])]
        args = SimpleNamespace(size="1920x1080", fps=Fraction(60), format="NV12")
        with patch.dict(capture["check_reconnect_size"].__globals__, enum_formats=lambda _: modes,
                        bridge_name=lambda: Path("v4l-subdev2")):
            capture["check_reconnect_size"](args)
            args.fps = None
            capture["check_reconnect_size"](args)
            args.fps = Fraction(75)
            with self.assertRaisesRegex(ValueError, "no supported input"):
                capture["check_reconnect_size"](args)
            args.size, args.fps = "640x480", Fraction(119)
            capture["check_reconnect_size"](args)
            args.fps = Fraction(120)
            with self.assertRaisesRegex(ValueError, "no supported input"):
                capture["check_reconnect_size"](args)

    def test_reference_bars(self):
        check = runpy.run_path(str(TOOLS.parent / "tests" / "check-formats.py"))
        for w, h, number in ((640, 480, 0), (1366, 768, 53), (1920, 1080, 18)):
            ppm = check["reference_ppm"](w, h, number)
            rgb = ppm.split(b"\n", 3)[3]
            check["verify"](rgb, "RGB24", w, h, number)
            with self.assertRaisesRegex(ValueError, "RGB24"):
                check["verify"](rgb, "RGB24", w, h, number ^ 128)

    @unittest.skipUnless(shutil.which("cc") and Path("/usr/include/libyuv/convert.h").exists(),
                         "requires a C compiler and libyuv-dev")
    def test_native_conversions(self):
        # Include a partial SIMD block at the end of each row.
        w, h, number = 334, 240, 53
        check = runpy.run_path(str(TOOLS.parent / "tests/check-formats.py"))
        rgb = bytes(check["reference_ppm"](w, h, number).split(b"\n", 3)[3])
        colors = {bytes(255 if mask & b else 0 for b in (4, 2, 1)): bytes((u, y, v, y))
                  for mask, (y, u, v) in zip((7, 6, 3, 2, 5, 4, 1, 0), check["YUV"])}
        frame = b"".join(colors[rgb[i:i+3]] for i in range(0, len(rgb), 6))
        with TemporaryDirectory() as core:
            lib = Path(core) / "libtest.so"
            subprocess.run(["cc", "-O2", "-fopenmp", "-fPIC", "-shared",
                            TOOLS / "lt6911c-format.c", "-lyuv", "-o", lib], check=True)
            check["convert_all"](frame, lib, w, h, number)

    def test_warmup(self):
        self.assertEqual([capture["warmup_frames"](x) for x in
                          (Fraction(24000, 1001), 40, 60, 75, Fraction(8484, 100),
                           85, Fraction(11997, 100))], [8, 10, 15, 19, 43, 43, 60])

    def test_alignment(self):
        unpad = capture["unpad"]
        row = bytes(range(256))*10 + bytes(range(172))
        self.assertEqual(capture["stride"](1366), 2736)
        self.assertEqual(unpad((row + b"junk")*3, 1366, 3), row*3)
        with self.assertRaises(RuntimeError):
            unpad(row, 1366, 1)

    def test_output_lengths(self):
        length = capture["output_bytes"]
        for name in capture["FORMATS"]:
            bpp = (12 if name in ("NV12", "NV21", "I420", "YV12") else
                   24 if name in ("RGB24", "BGR24") else 8 if name == "GRAY" else 16)
            self.assertEqual(length(name, 640, 480), 640*480*bpp//8)
            if bpp == 12:
                with self.assertRaises(ValueError):
                    length(name, 100, 11)
        with self.assertRaises(ValueError):
            length("UNKNOWN", 128, 128)

    def test_reconnect_preserves_count(self):
        mode = ("/dev/video0", 1920, 1080, Fraction(60))
        small = ("/dev/video0", 640, 480, Fraction(60))
        lost = capture["NoSignal"]("unplugged")
        args = SimpleNamespace(frames=15, size="1280x720", fps=Fraction(30), low_latency=False)
        probe = Mock(side_effect=[lost, mode, small, lost, mode])
        run = Mock(side_effect=[(75, 4, False), (0, 11, False)])
        command = Mock(return_value=(["capture"], 0, 0, 0))
        with patch.dict(capture["reconnect"].__globals__, probe=probe, run_segment=run,
                        stream_command=command):
            with patch("time.sleep"), contextlib.redirect_stderr(io.StringIO()):
                capture["reconnect"](args, None)
        self.assertEqual([c.args[2] for c in command.call_args_list], [15, 11])

    def test_reconnect_retries_without_private_sysfs(self):
        mode = ("/dev/video0", 1920, 1080, Fraction(60))
        args = SimpleNamespace(frames=1, size="1280x720", fps=Fraction(30), low_latency=True)
        with patch.dict(capture["reconnect"].__globals__, probe=Mock(return_value=mode),
                        run_segment=Mock(side_effect=[(75, 0, True)] * 4 + [(0, 1, False)]),
                        stream_command=Mock(return_value=(["capture"], 0, 0, 0))):
            with patch("time.sleep"), contextlib.redirect_stderr(io.StringIO()):
                capture["reconnect"](args, None)

    def test_uyvy(self):
        # Full-range black, white, and two red pixels.
        png = capture["png_bytes"](bytes([128, 0, 128, 255, 85, 76, 255, 76]), 4, 1)
        self.assertEqual(png[:8], b"\x89PNG\r\n\x1a\n")
        decoded = zlib.decompress(png[png.index(b"IDAT")+4:])
        self.assertEqual(decoded, bytes([0, 0, 0, 0, 255, 255, 255, 254, 0, 0, 254, 0, 0]))

    def test_current_is_not_lock(self):
        graph = ("Media device information\n"
                 "- entity 1: stream_cif_mipi_id0 (1 pad, 4 links)\n"
                 "  device node name /dev/video4\n"
                 "- entity 43: m00_b_lt6911c 2-002b (1 pad, 1 link)\n"
                 "  device node name /dev/v4l-subdev3\n"
                 "  [dv.current:BT.656/1120 1920x1080p60]\n")
        graph += "  [dv.detect:BT.656/1120 1920x1080p60]\n"
        # Another media device can fail to print a graph. A stale media-ctl
        # listing is not evidence of a lock, even if dv.detect is present.
        run = Mock(side_effect=[SimpleNamespace(stdout=s) for s in ("", graph, "", graph)])
        dv = (0, 2560, 1600, 0, 3, 191170000, 0, 200, 32, 160, 10, 3, 6, 0, 0, 0, 0, 0)
        ioctl = Mock(side_effect=[OSError(errno.ENOLINK, "lost"), dv])
        with patch.object(Path, "glob", return_value=[Path("/dev/media0"), Path("/dev/media2")]), \
                patch.object(subprocess, "run", run), contextlib.redirect_stderr(io.StringIO()), \
                patch("builtins.open"), patch.dict(capture["probe"].__globals__, pad_ioctl=ioctl):
            with self.assertRaisesRegex(RuntimeError, "signal"):
                capture["probe"]()
            self.assertEqual(capture["probe"](), ("/dev/video4", 2560, 1600, 40))
        self.assertEqual([c.args[1] for c in ioctl.call_args_list], [0x80845663]*2)

    def test_fractional_timing(self):
        dv = [0, 1920, 1080, 0, 3, 148500000, 0, 88, 44, 148, 4, 5, 36, 0, 0, 0, 3, 4]
        self.assertEqual(capture["decode_timings"](dv), (1920, 1080, Fraction(60000, 1001)))
        dv[17] = 0
        self.assertEqual(capture["decode_timings"](dv), (1920, 1080, 60))
        dv[3] = 1
        with self.assertRaises(capture["NoSignal"]):
            capture["decode_timings"](dv)

    def test_query_error_scope(self):
        for err in (errno.ENOLINK, errno.ENOLCK, errno.ERANGE, errno.EAGAIN, errno.EACCES):
            ioctl = Mock(side_effect=OSError(err, "test"))
            expected = OSError if err == errno.EACCES else capture["NoSignal"]
            with self.subTest(errno=err), patch.dict(capture["query_mode"].__globals__, pad_ioctl=ioctl):
                with self.assertRaises(expected):
                    capture["query_mode"](None)

    def test_mode_tables(self):
        data = Path(__file__).parent / "data"
        with (data / "matrix.csv").open(newline="") as f:
            matrix = list(csv.DictReader(f))
        with (data / "modelines.csv").open(newline="") as f:
            timings = list(csv.DictReader(f))
        self.assertEqual(len(matrix), 79)
        self.assertEqual(len(timings), len(matrix))
        self.assertEqual(len({(r["width"], r["height"]) for r in matrix}), 24)
        for i, (row, timing) in enumerate(zip(matrix, timings)):
            self.assertEqual(row["id"], str(i))
            self.assertEqual(row["result"], "PASS")
            for key in ("id", "width", "height", "clock_kHz"):
                self.assertEqual(row[key], timing[key])
            self.assertEqual(row["total_width"], timing["htotal"])
            self.assertEqual(row["total_height"], timing["vtotal"])

    def test_rate_conversion(self):
        fmt = capture["output_format"]
        mode = ("/dev/video0", 1920, 1080, Fraction(60))
        self.assertEqual(fmt(mode, "1280x720", 30), (1280, 720, Fraction(1, 2)))
        for hz, numerator in [("23.976", 24000), ("29.97", 30000), ("59.94", 60000)]:
            target = capture["parse_rate"](hz)
            self.assertEqual(target, Fraction(numerator, 1001))
            self.assertEqual(fmt(mode, None, target)[2], target / 60)
        self.assertEqual(capture["parse_rate"]("30000/1001"), Fraction(30000, 1001))
        for size, fps in [("1279x720", 30), ("2000x1080", 30), ("1x0", 30),
                          ("0x0", 30), ("bad", 30), ("1280x720", 61)]:
            with self.subTest(size=size, fps=fps), self.assertRaises(ValueError):
                fmt(mode, size, fps)

    def test_subdev_intervals(self):
        def ioctl(fd, command, index, *args):
            if command == 0xc040564a and index == 0:
                return [0, 0, 0x2006, 1280, 1280, 720, 720]
            if command == 0xc040564b and index in (0, 1):
                return [index, 0, 0x2006, 1280, 720, *[(1, 60), (1001, 60000)][index]]
            raise OSError(errno.EINVAL, "end of list")

        with patch.dict(capture["enum_formats"].__globals__, pad_ioctl=ioctl):
            self.assertEqual(list(capture["enum_formats"]("/dev/null")),
                             [(1280, 720, [Fraction(60000, 1001), Fraction(60)])])

    def test_fit(self):
        fit = capture["fit_size"]
        self.assertEqual(fit(2560, 1600, 1920, 1080), (1728, 1080))
        self.assertEqual(fit(1920, 1080, 640, 480), (640, 360))
        self.assertEqual(fit(1920, 1080, 1280, 720), (1280, 720))
        self.assertEqual(fit(1920, 1080, 1280, 640), (1138, 640))
        for w in (2, 16, 640, 998, 1920):
            for h in (1, 240, 477, 900, 1080):
                aw, ah = fit(1920, 1080, w, h)
                self.assertTrue(0 < aw <= w and aw % 2 == 0 and 0 < ah <= h)
                self.assertTrue(aw == w or ah == h)

    def test_crc_delta(self):
        snapshot = ("lanes:4\nformat:UYVY8_2X8/1920x1080@60\nformat:UYVY/3840x1080(0,0)\n"
                    "err crc:1\nerr ecc2:0\ncsi size err:0\nall err count:0\n")
        with contextlib.redirect_stdout(io.StringIO()):
            capture["check_counters"](snapshot, snapshot, 1920, 1080)
            with self.assertRaisesRegex(RuntimeError, "errors changed"):
                capture["check_counters"](snapshot, snapshot.replace("crc:1", "crc:2"), 1920, 1080)


if __name__ == "__main__":
    unittest.main()
