import math
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest

from rapidpy_common.adwin_af import AdwinRampRequest
from rapidpy_common.af_drive_cap import cap_guard, recent_ratio, run_cap, shortfall
from rapidpy_common.af_history import AfHistory
from rapidpy_common.af_readback_guard import AfCommissioningGuard, AfCommissioningSession


def sineout(request, limit_v, gain, tc=2e-5):
    """The ramp-up logic of VB6/ADwin/sineout.bas. *gain* maps the drive to the monitor."""
    freq, target, start = request.sine_freq_hz, request.peak_monitor_voltage, min(request.ramp_peak_voltage, limit_v)
    window, lsb = int(1 / (freq * tc) + 1), 20 / 65536
    slow, step = min(max(.1 * target, .01), target), request.slope_up * tc
    amp = peak = average = 0.
    count, over, points, periods = 0, False, 0, 0
    while True:
        count += 1
        amp += step
        if not over and amp >= start:
            over = True
        elif over and (peak < average * 1.25 or amp >= limit_v):
            return amp, peak
        peak = max(peak, abs(math.sin(2 * math.pi * freq * count * tc)) * gain(amp))
        points += 1
        if points > window:
            points, periods = 0, periods + 1
            average += (peak - average) / periods
            if peak >= target - 5 * lsb:
                return amp, peak
            if peak >= target - slow:
                step = request.slope_up * tc * ((target - peak) / slow * .9 + .1)


class DriveCapTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.history = AfHistory(Path(folder.name))
        self.minute = 0

    def record(self, drive, monitor, *, coil="axial", hz=877., outcome="ok", **ramp):
        self.minute += 1
        self.history.append(dict(source="adwin_comms", operation="sine_loopback", coil=coil, outcome=outcome,
                                 utc=f"2026-12-22T22:{self.minute:02d}:00+00:00", chain="coil firing", simulated=False,
                                 timestep_s=.001, points_per_period=57., ramp=dict(sine_freq_hz=hz, **ramp)),
                            [32768 + round(monitor * 3276.8 * k) for k in (0, 1, -1)],
                            [32768 + round(drive * 3276.8 * k) for k in (0, 1, -1)])

    def request(self, **changes):
        return AdwinRampRequest(**{**dict(slope_up=.326, slope_down=.19, peak_monitor_voltage=.1755, sine_freq_hz=877.,
                                         ramp_peak_voltage=.1632, active_coil="axial", ramp_mode=2,
                                         io_rate_hz=50000.), **changes})

    def guard(self):
        session = AfCommissioningSession()
        session.acknowledge()
        return AfCommissioningGuard("axial", 877., 9.3, session, ())

    def test_ratio_ignores_dead_wrong_frequency_and_short_runs(self):
        self.record(.5, .215)
        self.record(.2, .001)  # amplifier off
        self.record(.2, .09, hz=316.)
        self.record(.2, .19, coil="transverse")
        self.record(9., .9, ramp_mode=2, peak_monitor_voltage=4.)  # failed readback
        self.record(.5, .4, outcome="fault")
        self.assertAlmostEqual(recent_ratio("axial", 877., history=self.history), .43, places=2)
        self.assertIsNone(recent_ratio("transverse", 316., history=self.history))

    def test_cap_is_half_over_the_expected_drive_and_never_above_the_system_maximum(self):
        self.assertAlmostEqual(run_cap(.1755, .1632, 9.3, .43).cap_v, .1755 / .43 * 1.5)
        self.assertEqual(run_cap(4., 3.7, 9.3, .43).cap_v, 9.3)
        unknown = run_cap(.1755, .1632, 9.3, None)
        self.assertFalse(unknown.measured)
        self.assertAlmostEqual(unknown.cap_v, .1632 * 1.5)

    def test_healthy_ramp_reaches_its_target_and_a_failed_readback_stops_at_the_cap(self):
        self.record(.3, .129)
        request = self.request()
        guard = cap_guard(self.guard(), request, 9.3, history=self.history)
        start, limit = guard.register_limits(request, 9.3)
        self.assertLess(limit, .62)
        drive, peak = sineout(request, limit, lambda v: .43 * v)
        self.assertLess(drive, limit * .97)
        result = SimpleNamespace(ramp_peak_v=drive, adc_peak_v=peak)
        self.assertEqual(shortfall(request, result, guard), "")
        # The signal is lost after the ramp has begun: only a leak of it still rises.
        lost = lambda v: .02 * v
        self.assertGreater(sineout(request, 9.3, lost)[0], 8.)  # what VB6's limit allows
        drive, peak = sineout(request, limit, lost)
        self.assertLessEqual(drive, limit * 1.001)
        problem = shortfall(request, SimpleNamespace(ramp_peak_v=drive, adc_peak_v=peak), guard)
        self.assertIn("The full field was not applied", problem)

    def test_silent_monitor_that_ends_the_ramp_early_is_also_a_shortfall(self):
        guard = cap_guard(self.guard(), self.request(), 9.3, history=self.history)
        problem = shortfall(self.request(), SimpleNamespace(ramp_peak_v=.17, adc_peak_v=.0006), guard)
        self.assertIn("ended early at 0.17 V", problem)

    def test_fixed_drive_runs_are_unchanged(self):
        request = self.request(ramp_mode=3, ramp_peak_voltage=5.)
        guard = self.guard()
        self.assertIs(cap_guard(guard, request, 9.3, history=self.history), guard)
        self.assertEqual(guard.register_limits(request, 9.3), (5., 9.3))
        self.assertEqual(shortfall(request, SimpleNamespace(ramp_peak_v=5., adc_peak_v=.01), guard), "")


if __name__ == "__main__":
    unittest.main()
