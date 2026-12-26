"""Static contract checks for the kernel-only LT6911C driver."""
from pathlib import Path
import re
import unittest


SOURCE = Path(__file__).resolve().parents[1] / "dkms" / "lt6911c-0.6" / "lt6911c.c"


class DriverContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.source = SOURCE.read_text()

    def test_no_userspace_timing_parameters(self):
        self.assertNotRegex(self.source, r"\bmodule_param(?:_named|_string)?\s*\(")
        self.assertNotIn("train_ms", self.source)
        self.assertNotRegex(self.source, r"\bsettle_ms\s*=|\btrain_ms\s*=")

    def test_recovery_is_internal(self):
        self.assertNotIn("DEVICE_ATTR", self.source)
        self.assertNotIn("dev_attr_recover", self.source)
        self.assertNotIn("recover_store", self.source)
        self.assertIn("lt_recover(lt)", self.source)

    def test_rockchip_standard_ioctls(self):
        skip = re.search(r"case RKMODULE_GET_SKIP_FRAME:.*?\*\(u32 \*\)arg = 0;", self.source,
                         re.S)
        self.assertIsNotNone(skip)
        self.assertIn("RKMODULE_GET_START_STREAM_SEQ", self.source)
        self.assertIn("RK_HDMIRX_CMD_GET_SIGNAL_STABLE_STATUS", self.source)
        self.assertIn("v4l2_async_register_subdev_sensor", self.source)

    def test_subdev_format_state_is_initialized(self):
        self.assertIn("static int lt_init_cfg", self.source)
        self.assertIn("v4l2_subdev_get_try_format", self.source)
        self.assertIn("static int lt_get_selection", self.source)
        self.assertIn(".get_selection = lt_get_selection", self.source)

    def test_vendor_default_format_guard(self):
        self.assertIn("rkcif_set_fmt", self.source)
        self.assertIn("V4L2_PIX_FMT_SRGGB10", self.source)
        self.assertIn("V4L2_PIX_FMT_UYVY", self.source)
        # Format fields are corrected after the vendor callbacks return. A
        # kretprobe is required because a normal kprobe post-handler runs
        # after the first instruction, before the callback has finished.
        self.assertIn("register_kretprobe", self.source)

    def test_fixed_four_lane_endpoint_contract(self):
        self.assertIn("lt->bus.num_data_lanes != LT_LANES", self.source)
        self.assertIn("static const u8 lanes[] = { 1, 2, 3, 4 }", self.source)


if __name__ == "__main__":
    unittest.main()
