"""Run without a display or DRM permissions using unittest discovery."""
import importlib.util
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock

PATH = Path(__file__).resolve().parents[1] / "tools" / "lt6911c_hdcp.py"
spec = importlib.util.spec_from_file_location("lt6911c_hdcp", PATH)
hdcp = importlib.util.module_from_spec(spec)
spec.loader.exec_module(hdcp)
OFF, PENDING, ON = hdcp.Protection


class Link:
    def __init__(self, state=OFF):
        self.state = state
        self.requests = []

    def request(self, enabled):
        self.requests.append(enabled)
        self.state = PENDING if enabled else OFF

    def read(self):
        return self.state


class DemandTests(unittest.TestCase):
    def test_on_demand(self):
        link = Link()
        policy = hdcp.Demand(link)
        self.assertFalse(policy.update(False))
        self.assertEqual(link.requests, [])
        self.assertFalse(policy.update(True))
        self.assertFalse(policy.update(True))
        self.assertEqual(link.requests, [True])
        link.state = ON
        self.assertTrue(policy.update(True))
        self.assertFalse(policy.update(False))
        self.assertFalse(policy.update(False))
        self.assertEqual(link.requests, [True, False])
        self.assertIs(link.state, OFF)

    def test_other_request_is_never_cleared(self):
        for state in (PENDING, ON):
            link = Link(state)
            policy = hdcp.Demand(link)
            self.assertFalse(policy.update(False))
            self.assertEqual(policy.update(True), state == ON)
            self.assertFalse(policy.update(False))
            self.assertEqual(link.requests, [])

    def test_loss_and_reauthentication(self):
        link = Link()
        policy = hdcp.Demand(link)
        self.assertFalse(policy.update(True))
        for state, ready in ((ON, True), (PENDING, False), (ON, True),
                             (None, False), (OFF, False), (ON, True)):
            link.state = state
            self.assertEqual(policy.update(True), ready)
        self.assertEqual(link.requests, [True, True])
        policy.update(False)
        self.assertIs(link.state, OFF)

    def test_invalid_requirement_does_not_release(self):
        link = Link()
        policy = hdcp.Demand(link)
        policy.update(True)
        link.state = ON
        with self.assertRaises(TypeError):
            policy.update(None)
        self.assertIs(link.state, ON)

    def test_dpms_cannot_reuse_stale_enabled(self):
        link = Link()
        policy = hdcp.Demand(link)
        policy.update(True)
        link.state = ON
        self.assertTrue(policy.update(True))
        link.state = None
        self.assertFalse(policy.update(True))
        link.state = ON
        self.assertFalse(policy.update(True))
        self.assertEqual(link.requests, [True, True])
        link.state = ON
        self.assertTrue(policy.update(True))
        link.state = None
        self.assertFalse(policy.update(False))
        self.assertEqual(link.requests, [True, True, False])

    def test_pending_on_wake_is_not_restarted(self):
        link = Link()
        policy = hdcp.Demand(link)
        policy.update(True)
        link.state = None
        self.assertFalse(policy.update(True))
        link.state = PENDING
        self.assertFalse(policy.update(True))
        self.assertEqual(link.requests, [True])

    def test_failed_request_has_no_ownership(self):
        link = Link()
        link.request = Mock(side_effect=PermissionError)
        policy = hdcp.Demand(link)
        with self.assertRaises(PermissionError):
            policy.update(True)
        link.state = ON
        self.assertFalse(policy.update(False))
        link.request.assert_called_once_with(True)

    def test_failed_release_can_retry(self):
        link = Link()
        policy = hdcp.Demand(link)
        policy.update(True)
        original = link.request
        link.request = Mock(side_effect=OSError)
        with self.assertRaises(OSError):
            policy.update(False)
        link.request = original
        self.assertFalse(policy.update(False))
        self.assertIs(link.state, OFF)


class ObservationTests(unittest.TestCase):
    def test_full_cycle(self):
        for sequence in ((OFF, PENDING, ON, OFF), (OFF, ON, PENDING, ON, OFF)):
            cycle = hdcp.Cycle()
            self.assertFalse(any(cycle.observe(s) for s in sequence[:-1]))
            self.assertTrue(cycle.observe(sequence[-1]))

    def test_no_authentication_or_disconnected(self):
        for sequence in ((OFF, PENDING, OFF), (PENDING, ON, OFF),
                         (OFF, ON, None, OFF), (OFF, PENDING, None, ON, OFF)):
            cycle = hdcp.Cycle()
            self.assertFalse(any(cycle.observe(s) for s in sequence))

    def test_explicit_and_ambiguous_card(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            outputs = [root / f"card{n}-HDMI-A-1" for n in (2, 10)]
            for item in outputs:
                item.mkdir()
                (item / "status").write_text("connected\n")
            with self.assertRaises(RuntimeError):
                hdcp.find_output(None, "HDMI-A-1", root)
            self.assertEqual(hdcp.find_output("/dev/dri/card2", "HDMI-A-1", root), outputs[0])
            (outputs[0] / "status").write_text("disconnected\n")
            self.assertEqual(hdcp.find_output(None, "HDMI-A-1", root), outputs[1])
            with self.assertRaises(ValueError):
                hdcp.find_output(None, "../*", root)
