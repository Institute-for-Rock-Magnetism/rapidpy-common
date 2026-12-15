"""The USB-234 valves and XYZ Control may run together. Nothing else may join them."""
import os
import threading
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from rapidpy_common.hardware_safety import HardwareSafetyError, HardwareSafetyStore
from rapidpy_common.startup_closeout import describe_pending

XYZ = {"action": "move", "helper": "xyz_control", "owner_app": "xyz_control"}
VALVE = {"action": "hold_output", "helper": "usb234_output_test", "owner_app": "usb234_output_test"}


class ValveSharingTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.other = HardwareSafetyStore(Path(folder.name) / "hardware_safety.json")
        self.xyz = HardwareSafetyStore(self.other.path, shares_valves=True)
        self.valves = self.other.valves

    def assert_refused(self, lease, message=""):
        with self.assertRaisesRegex(HardwareSafetyError, message), lease:
            self.fail("The lease was granted.")

    def test_valves_and_xyz_overlap_in_either_order(self):
        with self.xyz.operation_lease():
            self.xyz.begin("motion_diagnostic", XYZ, {})
            with self.valves.operation_lease():
                self.valves.begin("station_diagnostic", VALVE, {})
        self.assertNotEqual(self.valves.path, self.other.path)
        self.assertEqual(describe_pending("xyz_control", self.xyz).kind, "own")

    def test_a_valve_test_blocks_every_other_app(self):
        with self.valves.operation_lease():
            self.assert_refused(self.other.operation_lease(), "updating")
            self.valves.begin("station_diagnostic", VALVE, {})
            self.assert_refused(self.other.operation_lease(), "USB-234 Output Test")
            with self.xyz.operation_lease():
                pass
            status = describe_pending("rapid_main", self.other)
            self.assertEqual((status.kind, status.owner.app_id), ("foreign", "usb234_output_test"))
            self.assertEqual(describe_pending("xyz_control", self.xyz).kind, "none")

    def test_an_interrupted_valve_test_still_blocks_other_apps(self):
        with self.valves.operation_lease():
            self.valves.begin("station_diagnostic", VALVE, {})
        with patch("rapidpy_common.hardware_safety.owner_alive", return_value=False):
            self.assert_refused(self.other.operation_lease(), "unfinished operation")

    def test_every_other_app_blocks_the_valves(self):
        with self.other.operation_lease():
            self.assert_refused(self.valves.operation_lease(), "updating")
            self.other.begin("af_diagnostic", {"action": "manual_output", "owner_app": "adwin_comms"}, {})
            self.assert_refused(self.valves.operation_lease(), "ADwin Communication Tester")

    def test_an_interrupted_xyz_move_blocks_the_valves(self):
        self.xyz.begin("motion_diagnostic", XYZ, {})
        with patch("rapidpy_common.hardware_safety.owner_alive", return_value=False):
            self.assert_refused(self.valves.operation_lease(), "XYZ Control")

    @unittest.skipUnless(os.name == "nt", "The lock probe is passive on Windows only.")
    def test_probing_the_lock_never_makes_its_owner_fail(self):
        done = threading.Event()
        seen = set()

        def probe():
            while not done.is_set():
                seen.add(self.other.lease_held())

        with self.other.file_lease():
            self.assertTrue(self.other.lease_held())
        thread = threading.Thread(target=probe)
        thread.start()
        try:
            for _ in range(500):
                with self.other.file_lease():
                    pass
        finally:
            done.set()
            thread.join()
        self.assertFalse(self.other.lease_held())
        self.assertTrue(seen)


if __name__ == "__main__":
    unittest.main()
