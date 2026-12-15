import os
from pathlib import Path
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6 import QtCore, QtTest, QtWidgets

import sys

# Source checkout: the shared backend and sibling modules sit next to this repository.
sys.path[:0] = [str(p) for p in Path(__file__).resolve().parents[2:3]]

from rapidpy_common import safety_ui
from rapidpy_common.hardware_safety import HardwareSafetyError, HardwareSafetyStore
from rapidpy_common.startup_closeout import (
    APPS, CloseoutResult, Owner, PendingStatus, SafeStateResult, SafetyLifecycle,
    describe_pending, owner_of,
)


def fake_record(verified=True):
    return SimpleNamespace(
        safe_state_confirmed=verified,
        simulated=False,
        to_dict=lambda: {"safe_state_confirmed": verified, "simulated": False},
    )


class OwnerTests(unittest.TestCase):
    def test_af_operation_plans(self):
        cases = (
            ({"action": "manual_output", "initial_request": {}}, "adwin_comms"),
            ({"action": "explicit_board_boot", "boot_file": "", "bin_folder": ""}, "adwin_comms"),
            ({"action": "sine_loopback", "request": {}}, "adwin_comms"),
            ({"action": "io_self_test", "dac_channel": 1, "adc_channel": 1}, "adwin_comms"),
            ({"action": "verify_outputs_off"}, "adwin_comms"),
            ({"action": "auto_tune_sweep", "coil": "axial", "low_hz": 50, "high_hz": 100}, "af_tuner"),
            ({"action": "dense_capture", "coil": "axial", "request": {}}, "af_tuner"),
            ({"action": "clipping_scan", "coil": "transverse", "config": {}}, "af_clip_test"),
        )
        for plan, app_id in cases:
            with self.subTest(plan=plan):
                self.assertEqual(owner_of({"family": "af_diagnostic", "plan": plan,
                                           "profile": {"adwin_board": {}, "limits": {}}}),
                                 Owner(app_id, panel="Recover Outputs Off"))
        self.assertEqual(owner_of({"family": "af_diagnostic",
                                   "plan": {"action": "relay_test", "coil": "axial"}}),
                         Owner(None, ("af_tuner", "af_clip_test")))

    def test_helpers_in_saved_profiles_and_plans(self):
        cases = (
            ("af_diagnostic", "clean_coils", "rapid_main_clean_coils", "rapid_main", "Clean Coils"),
            ("motion_diagnostic", "measurement_z_scan", "updown_control", "updown_control",
             "Recover: Verify Stopped In Place"),
            ("motion_diagnostic", "verify_stopped_in_place", "updown_control", "updown_control",
             "Recover: Verify Stopped In Place"),
            ("motion_diagnostic", "move_motor", "rapid_main_dc_motors", "rapid_main", "DC Motors"),
            ("motion_diagnostic", "verify_dc_motors_stopped", "rapid_main_dc_motors", "rapid_main", "DC Motors"),
            ("station_diagnostic", "updown_vacuum_hold", "updown_control", "updown_control",
             "Recover Held Vacuum / Lift Outputs"),
            ("station_diagnostic", "rapid_main_vacuum_hold", "rapid_main_vacuum", "rapid_main", "Vacuum"),
            ("station_diagnostic", "release", "rapid_main_mcc_vacuum_off", "rapid_main", "Vacuum"),
            ("station_diagnostic", "transverse_probe_scan", "rapid_main_transverse_probe",
             "rapid_main", "Transverse Probe Scan"),
            ("station_diagnostic", "transverse_probe_apply", "rapid_main_transverse_probe",
             "rapid_main", "Transverse Probe Scan"),
            ("station_diagnostic", "af_field_calibration", "rapid_main_transverse_probe",
             "rapid_main", "Transverse Probe Scan"),
            ("station_diagnostic", "autocal_af_curve", "rapid_main_transverse_probe",
             "rapid_main", "Automated Calibration"),
            ("station_diagnostic", "autocal_af_verify", "rapid_main_transverse_probe",
             "rapid_main", "Automated Calibration"),
        )
        for family, action, helper, app_id, panel in cases:
            for marker_location in ("plan", "profile"):
                with self.subTest(action=action, marker_location=marker_location):
                    state = {"family": family, "plan": {"action": action}, "profile": {}}
                    state[marker_location]["helper"] = helper
                    self.assertEqual(owner_of(state), Owner(app_id, panel=panel))

    def test_treatment_and_queue_families(self):
        for family in ("pulse", "rrm", "af", "arm"):
            with self.subTest(family=family):
                self.assertEqual(owner_of({"family": family, "plan": {}, "profile": {}}),
                                 Owner("rapid_main", panel="Treatment Recovery"))
        self.assertEqual(owner_of({"family": "queue", "plan": {}, "profile": {"helper": "rapid_main_queue"},
                                   "active_stage": {"plan": {"owner_app": "updown_control"}}}),
                         Owner("rapid_main", panel="Recover Interrupted Queue"))

    def test_explicit_owner_wins_and_can_supply_panel(self):
        for app_id, (_, control) in APPS.items():
            with self.subTest(app_id=app_id):
                plan = {"owner_app": app_id, "action": "relay_test"}
                self.assertEqual(owner_of({"family": "af_diagnostic", "plan": plan}),
                                 Owner(app_id, panel=control))
        self.assertEqual(owner_of({"family": "af_diagnostic", "plan": {
            "owner_app": "af_clip_test", "action": "dense_capture", "recovery_panel": "Clipping controls"}}),
            Owner("af_clip_test", panel="Clipping controls"))
        self.assertEqual(owner_of({"family": "station_diagnostic", "plan": {
            "owner_app": "rapid_main", "action": "autocal_af_curve"},
            "profile": {"helper": "rapid_main_transverse_probe"}}),
            Owner("rapid_main", panel="Automated Calibration"))

    def test_invalid_owner_and_unproven_legacy_owner(self):
        self.assertEqual(owner_of({"family": "af_diagnostic", "plan": {"owner_app": "typo",
                                                                     "action": "dense_capture"}}).app_id,
                         "af_tuner")
        for state in (
            {"family": "af_diagnostic", "plan": {}, "profile": {"adwin_board": {}}},
            {"family": "station_diagnostic", "plan": {"action": "autocal_af_verify"}},
            {"family": "motion_diagnostic", "plan": {"owner_app": []}},
            {"family": "motion_diagnostic", "plan": {"helper": "updown_control"},
             "profile": {"helper": "rapid_main_dc_motors"}},
            {"family": "future_family", "plan": {"owner_app": "typo"}},
        ):
            with self.subTest(state=state):
                self.assertEqual(owner_of(state), Owner(None))


class LifecycleTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "hardware_safety.json"
        self.store = HardwareSafetyStore(self.path)
        self.recover = Mock(side_effect=self.verify_record)
        self.release = Mock()
        self.holding = Mock(return_value=False)
        self.stop = Mock(return_value=True)
        self.lifecycle = SafetyLifecycle("af_tuner", store=self.store, recover_own=self.recover,
                                         release_held=self.release, is_holding=self.holding,
                                         stop_workers=self.stop)

    def begin(self, action="dense_capture"):
        return self.store.begin("af_diagnostic", {"action": action}, {"board": "fake"})

    def verify_record(self, state):
        self.store.finish(state["token"], state["profile"], fake_record())

    def test_empty_and_verified_snapshots(self):
        self.assertEqual(describe_pending("af_tuner", self.store).kind, "none")
        result = self.lifecycle.startup()
        self.assertTrue(result.ok)
        self.assertEqual(result.message, "No unfinished operation. Outputs are not held by this app.")
        self.assertEqual(list(self.path.parent.iterdir()), [])
        self.begin()
        self.verify_record(self.store.pending())
        self.assertEqual(describe_pending("af_tuner", self.store).kind, "none")
        self.recover.assert_not_called()
        self.release.assert_not_called()

    def test_own_pending_status_is_read_only_and_startup_verifies(self):
        token = self.begin()
        before = self.path.read_bytes()
        status = describe_pending("af_tuner", self.store)
        self.assertEqual((status.kind, status.state["token"]), ("own", token))
        self.assertEqual(status.owner.app_id, "af_tuner")
        self.assertEqual(self.path.read_bytes(), before)

        self.assertTrue(self.lifecycle.startup().ok)
        self.recover.assert_called_once_with(status.state)
        self.assertIsNone(self.store.pending())

    def test_failed_startup_is_attempted_once_and_explicit_recovery_retries(self):
        token = self.begin()
        self.recover.side_effect = HardwareSafetyError("The original board did not respond.")
        first = self.lifecycle.startup()
        self.assertFalse(first.ok)
        self.assertEqual(first.kind, "own")
        self.assertIn("Outputs NOT verified off", first.message)
        self.assertIn("original board did not respond", first.message)
        self.assertIn("Recover now", self.lifecycle.startup().message)
        self.assertEqual(self.recover.call_count, 1)
        self.assertEqual(self.store.pending()["token"], token)

        self.assertFalse(self.lifecycle.recover_now().ok)
        self.recover.side_effect = self.verify_record
        self.assertTrue(self.lifecycle.recover_now().ok)
        self.assertEqual(self.recover.call_count, 3)
        self.assertIsNone(self.store.pending())

        self.begin()
        self.assertFalse(self.lifecycle.startup().ok)
        self.assertEqual(self.recover.call_count, 3)

    def test_foreign_record_never_calls_recovery_or_release(self):
        token = self.begin("clipping_scan")
        status = describe_pending("af_tuner", self.store)
        self.assertEqual(status.kind, "foreign")
        self.assertIn("Open AF Clip Test and use Recover Outputs Off", status.message)
        for method in (self.lifecycle.startup, self.lifecycle.prepare_output, self.lifecycle.recover_now):
            result = method()
            self.assertEqual(result, SafeStateResult(False, "foreign", status.message))
        self.assertTrue(self.lifecycle.closeout().can_close)
        self.recover.assert_not_called()
        self.release.assert_not_called()
        self.assertEqual(self.store.pending()["token"], token)

    def test_ambiguous_record_names_candidates_and_blocks_recovery(self):
        self.begin("relay_test")
        status = describe_pending("af_tuner", self.store)
        self.assertEqual(status.kind, "ambiguous")
        self.assertIn("AF Tuner or AF Clip Test", status.message)
        self.assertFalse(self.lifecycle.startup().ok)
        self.assertFalse(self.lifecycle.closeout().can_close)
        self.recover.assert_not_called()
        self.release.assert_not_called()

    def test_ambiguous_record_of_other_apps_does_not_block_unrelated_close(self):
        self.begin("relay_test")
        lifecycle = SafetyLifecycle("updown_control", store=self.store, recover_own=self.recover)
        self.assertTrue(lifecycle.closeout().can_close)
        self.recover.assert_not_called()

    def test_unreadable_record_names_file_and_blocks_recovery(self):
        self.path.write_text("invalid safety state", encoding="utf-8")
        status = describe_pending("af_tuner", self.store)
        self.assertEqual(status.kind, "unreadable")
        self.assertIn(self.path.name, status.message)
        self.assertIsNone(status.state)
        self.assertFalse(self.lifecycle.startup().ok)
        self.assertFalse(self.lifecycle.closeout().can_close)
        self.recover.assert_not_called()
        self.release.assert_not_called()

    def test_lease_contention_reports_busy_and_keeps_pending(self):
        token = self.begin()

        def leased_recovery(state):
            with self.store.operation_lease():
                self.verify_record(state)

        self.recover.side_effect = leased_recovery
        with self.store.operation_lease():
            self.assertEqual(describe_pending("af_tuner", self.store).kind, "own")
            result = self.lifecycle.startup()
        self.assertFalse(result.ok)
        self.assertEqual(result.kind, "busy")
        self.assertIn("Outputs NOT verified off", result.message)
        self.assertIn("Wait and try again", result.message)
        self.assertEqual(self.store.pending()["token"], token)
        self.assertTrue(self.lifecycle.recover_now().ok)

    def test_busy_store_error_during_pending_read(self):
        with patch.object(self.store, "pending", side_effect=HardwareSafetyError(
                "Another process is updating the hardware safety latch.")):
            self.assertEqual(describe_pending("af_tuner", self.store).kind, "busy")
            self.assertFalse(self.lifecycle.startup().ok)
        self.recover.assert_not_called()

    def test_prepare_output_releases_held_and_recovers_own_pending(self):
        self.begin()
        self.holding.return_value = True
        calls = Mock()
        calls.attach_mock(self.release, "release")
        calls.attach_mock(self.recover, "recover")

        def release_held():
            self.holding.return_value = False

        self.release.side_effect = release_held
        self.assertTrue(self.lifecycle.prepare_output().ok)
        self.assertEqual([call[0] for call in calls.mock_calls], ["release", "recover"])
        self.assertIsNone(self.store.pending())

    def test_recover_now_releases_held_even_without_pending(self):
        self.holding.side_effect = (True, False)
        self.assertTrue(self.lifecycle.recover_now().ok)
        self.release.assert_called_once_with()
        self.recover.assert_not_called()

    def test_release_exception_and_uncleared_hold_block_output(self):
        self.holding.return_value = True
        self.release.side_effect = RuntimeError("The output did not turn off.")
        result = self.lifecycle.prepare_output()
        self.assertFalse(result.ok)
        self.assertIn("Outputs NOT verified off. The output did not turn off.", result.message)
        self.release.side_effect = None
        result = self.lifecycle.prepare_output()
        self.assertFalse(result.ok)
        self.assertIn("still holds outputs", result.message)
        self.recover.assert_not_called()

    def test_missing_release_callback_keeps_closeout_blocked(self):
        lifecycle = SafetyLifecycle("af_tuner", store=self.store, recover_own=self.recover,
                                    is_holding=lambda: True)
        output = lifecycle.prepare_output()
        self.assertFalse(output.ok)
        self.assertFalse(output.can_recover)
        closeout = lifecycle.closeout()
        self.assertFalse(closeout.can_close)
        self.assertIn("no release control", closeout.message)
        self.recover.assert_not_called()

    def test_closeout_waits_for_workers_then_releases_and_recovers(self):
        self.begin()
        self.holding.return_value = True
        self.stop.side_effect = (False, True)
        calls = Mock()
        calls.attach_mock(self.stop, "stop")
        calls.attach_mock(self.holding, "holding")
        calls.attach_mock(self.release, "release")
        calls.attach_mock(self.recover, "recover")

        def release_held():
            self.holding.return_value = False

        self.release.side_effect = release_held
        result = self.lifecycle.closeout()
        self.assertFalse(result.can_close)
        self.assertTrue(result.waiting)
        self.assertEqual([call[0] for call in calls.mock_calls], ["stop"])
        result = self.lifecycle.closeout()
        self.assertTrue(result.can_close)
        self.assertFalse(result.waiting)
        self.assertEqual([call[0] for call in calls.mock_calls],
                         ["stop", "stop", "holding", "release", "holding", "recover", "holding"])

    def test_closeout_failure_keeps_the_record_pending(self):
        token = self.begin()
        self.recover.side_effect = RuntimeError("Stop confirmation was missing.")
        result = self.lifecycle.closeout()
        self.assertFalse(result.can_close)
        self.assertFalse(result.waiting)
        self.assertTrue(result.can_recover)
        self.assertIn("Outputs NOT verified off. Stop confirmation was missing.", result.message)
        self.assertEqual(self.store.pending()["token"], token)

    def test_returning_without_finishing_verified_recovery_fails(self):
        self.begin()

        def unverified_record(state):
            self.store.finish(state["token"], state["profile"], fake_record(verified=False))

        self.recover.side_effect = unverified_record
        self.assertFalse(self.lifecycle.recover_now().ok)
        self.assertFalse(self.lifecycle.closeout().can_close)
        self.assertIsNotNone(self.store.pending())


class CloseWindow(QtWidgets.QWidget):
    def closeEvent(self, event):
        self.guard.handle_close(event)


class SafetyUiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def wait_for(self, predicate):
        deadline = time.monotonic() + 3
        while not predicate() and time.monotonic() < deadline:
            QtTest.QTest.qWait(5)
        self.assertTrue(predicate())

    def test_banner_visibility_and_recovery_signal(self):
        banner = safety_ui.SafetyBanner()
        self.addCleanup(banner.deleteLater)
        self.assertTrue(banner.isHidden())
        for kind, app_id, visible, allow_recovery in (
            ("none", None, False, False),
            ("own", "af_tuner", True, True),
            ("foreign", "af_clip_test", True, False),
            ("ambiguous", None, True, False),
            ("unreadable", None, True, False),
            ("busy", None, True, False),
        ):
            with self.subTest(kind=kind):
                banner.show_status(PendingStatus(kind, "Safety message", Owner(app_id), None))
                self.assertEqual(banner.isVisible(), visible)
                self.assertEqual(banner.recover_button.isVisible(), allow_recovery)
                self.assertEqual(banner.label.text(), "Safety message")
        requested = QtTest.QSignalSpy(banner.recover_requested)
        banner.show_status(SafeStateResult(False, "busy", "Outputs NOT verified off.", can_recover=True))
        self.assertTrue(banner.recover_button.isVisible())
        banner.show_status(SafeStateResult(False, "held", "Outputs NOT verified off."))
        self.assertTrue(banner.isVisible())
        banner.recover_button.click()
        self.assertEqual(requested.count(), 1)
        banner.show_status(SafeStateResult(True, "none", "Outputs verified off."))
        self.assertTrue(banner.isHidden())
        self.assertTrue(banner.recover_button.isHidden())

    def test_runner_refuses_overlap_and_delivers_on_gui_thread(self):
        runner = safety_ui.LifecycleRunner()
        release = threading.Event()
        results = []
        gui_thread = threading.get_ident()
        runner.finished.connect(lambda result: results.append((result, threading.get_ident())))

        def work():
            release.wait(3)
            return threading.get_ident()

        try:
            self.assertTrue(runner.start(work))
            self.assertFalse(runner.start(work))
        finally:
            release.set()
        self.wait_for(lambda: len(results) == 1)
        worker, delivery = results[0]
        self.assertNotEqual(worker, gui_thread)
        self.assertEqual(delivery, gui_thread)

        self.assertTrue(runner.start(Mock(side_effect=RuntimeError("failure"))))
        self.wait_for(lambda: len(results) == 2)
        self.assertIsInstance(results[1][0], RuntimeError)

    def test_ask_close_unverified_choices(self):
        message_box = QtWidgets.QMessageBox
        for label, choice in (
            ("Retry", "retry"),
            ("Close anyway (outputs NOT verified)", "close_anyway"),
            ("Cancel", "cancel"),
            (None, "cancel"),
        ):
            with self.subTest(choice=choice):
                selected = []

                def fake_exec(box):
                    self.assertEqual(box.defaultButton().text(), "Cancel")
                    self.assertEqual(box.escapeButton().text(), "Cancel")
                    self.assertIn("Outputs are not verified off", box.informativeText())
                    self.assertEqual(box.text(), "The original board did not respond.")
                    selected.append(next((button for button in box.buttons() if button.text() == label), None))
                    if label is not None:
                        self.assertIsNotNone(selected[0])

                with (patch.object(message_box, "exec", fake_exec),
                      patch.object(message_box, "clickedButton", lambda box: selected[0])):
                    self.assertEqual(safety_ui.ask_close_unverified(None, "The original board did not respond."),
                                     choice)

    def guard_window(self, *results):
        window = CloseWindow()
        banner = safety_ui.SafetyBanner(window)
        lifecycle = SimpleNamespace(closeout=Mock(side_effect=results), stop_workers=Mock(return_value=None))
        log = Mock()
        window.guard = safety_ui.CloseoutGuard(window, lifecycle, banner=banner, log=log)
        self.addCleanup(window.deleteLater)
        window.show()
        return window, banner, lifecycle.closeout, log

    def test_direct_qt_exit_and_ctrl_c_both_wait_for_window_verification(self):
        import signal
        previous = signal.getsignal(signal.SIGINT)
        for direct in (True, False):
            window, _, closeout, _ = self.guard_window(
                CloseoutResult(False, True, "Settling worker"),
                CloseoutResult(True, False, "Outputs verified off."),
            )
            def request():
                if direct:
                    self.app.exit(7)
                else:
                    signal.getsignal(signal.SIGINT)(signal.SIGINT, None)
            QtCore.QTimer.singleShot(0, request)
            status = safety_ui.exec_with_closeout(window)
            self.assertEqual(status, 7 if direct else 0)
            self.assertTrue(window.isHidden())
            self.assertEqual(closeout.call_count, 2)
            self.assertIs(signal.getsignal(signal.SIGINT), previous)

    def test_direct_qt_exit_waits_for_modal_worker_before_releasing_owner(self):
        steps = []

        class Dialog(QtWidgets.QDialog):
            def closeEvent(self, event):
                event.ignore()
                steps.append("stop")
                QtCore.QTimer.singleShot(10, self.settled)

            def settled(self):
                steps.append("verified")
                self.reject()

        dialog = Dialog()
        self.addCleanup(dialog.deleteLater)
        def launch():
            QtCore.QTimer.singleShot(0, lambda: self.app.exit(7))
            safety_ui.exec_with_closeout(dialog, modal=True)
            steps.append("released")
        QtCore.QTimer.singleShot(0, launch)
        self.app.exec()
        self.assertEqual(steps, ["stop", "verified", "released"])

        steps.clear()
        dialog.show()
        QtCore.QTimer.singleShot(0, lambda: self.app.exit(7))
        safety_ui.exec_with_closeout(dialog)
        self.assertEqual(steps, ["stop", "verified"])

    def test_closeout_guard_waits_then_retries_on_operator_request(self):
        window, _, closeout, log = self.guard_window(
            CloseoutResult(False, True, "Waiting for this app's work to stop."),
            CloseoutResult(False, False, "Outputs NOT verified off. Check the original board.", True),
            CloseoutResult(True, False, "Outputs verified off."),
        )
        with patch.object(safety_ui, "ask_close_unverified", return_value="retry") as ask:
            self.assertFalse(window.close())
            self.assertTrue(window.isVisible())
            self.assertFalse(window.close())
            self.wait_for(window.isHidden)
        self.assertEqual(closeout.call_count, 3)
        ask.assert_called_once_with(window, "Outputs NOT verified off. Check the original board.")
        log.assert_not_called()

    def test_closeout_guard_close_anyway_logs(self):
        message = "Outputs NOT verified off. The original board did not respond."
        window, _, closeout, log = self.guard_window(CloseoutResult(False, False, message, True))
        with patch.object(safety_ui, "ask_close_unverified", return_value="close_anyway") as ask:
            self.assertFalse(window.close())
            self.wait_for(window.isHidden)
        ask.assert_called_once_with(window, message)
        closeout.assert_called_once_with(workers_stopped=True)
        log.assert_called_once_with(f"Closing anyway. {message}")

    def test_closeout_guard_cancel_keeps_window_open_with_recovery_banner(self):
        message = "Outputs NOT verified off. The original board did not respond."
        window, banner, closeout, log = self.guard_window(
            CloseoutResult(False, False, message, True),
            CloseoutResult(True, False, "Outputs verified off."),
        )
        with patch.object(safety_ui, "ask_close_unverified", return_value="cancel"):
            self.assertFalse(window.close())
            self.wait_for(banner.isVisible)
        self.assertTrue(window.isVisible())
        self.assertTrue(banner.recover_button.isVisible())
        self.assertEqual(banner.label.text(), message)
        log.assert_not_called()
        self.assertFalse(window.close())
        self.wait_for(window.isHidden)
        self.assertEqual(closeout.call_count, 2)
