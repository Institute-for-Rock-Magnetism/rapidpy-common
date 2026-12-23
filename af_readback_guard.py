"""AF drive limits, commissioning observations and calibrated readback checks."""

from bisect import bisect_right
from dataclasses import dataclass
import json
import math
import os
from pathlib import Path
from statistics import median
from threading import Lock

from .af_relay_settings import RELAY_MASK_KEYS, station_relay_masks, valid_relay_masks


_RATIO_DRIFT_TOLERANCE = .30


def station_config_path():
    return Path(os.environ.get("RAPID_CONFIG") or Path.home() / ".rapid" / "config.json").expanduser()


def _interpolate(value, xs, ys):
    index = max(0, min(bisect_right(xs, value) - 1, len(xs) - 2))
    return ys[index] + (value - xs[index]) * (ys[index + 1] - ys[index]) / (xs[index + 1] - xs[index])


class AfReadbackAbort(RuntimeError):
    """A plausibility trip after verified output recovery."""


def _within_run_cap(guard, request, drive_v, limit_v):
    # The board searches for the monitor target only below fixed-drive mode 3.
    if guard.run_cap_v is None or request.ramp_mode >= 3:
        return drive_v, limit_v
    return min(drive_v, guard.run_cap_v), min(limit_v, guard.run_cap_v)


def commissioning_warning(coil):
    return f"WARNING  Readback guard in commissioning mode: no accepted drive calibration for {coil}"


class AfCommissioningSession:
    """Keep acknowledgement and early transfer ratios in memory for one app session."""

    def __init__(self, notice=None):
        self.acknowledged = False
        self.notice = notice
        self._ratios = {}
        self._announced = set()
        self._lock = Lock()

    def acknowledge(self):
        self.acknowledged = True

    def announce(self, message):
        with self._lock:
            if message in self._announced:
                return
            self._announced.add(message)
        if self.notice is not None:
            self.notice(message)

    def observe(self, key, ratio, *, seed=True):
        with self._lock:
            baseline = self._ratios.setdefault(key, [])
            if baseline:
                reference = median(baseline)
                if abs(ratio / reference - 1) > _RATIO_DRIFT_TOLERANCE:
                    return (f"AF commissioning ratio drift for {key[0]} at {key[1]:g} Hz: "
                            f"monitor/DAC is {ratio:.3g}, early firing baseline {reference:.3g}.")
            if seed and len(baseline) < 3:
                baseline.append(ratio)
        return None


@dataclass(frozen=True)
class AfCommissioningGuard:
    coil: str
    frequency_hz: float
    cap_v: float
    session: AfCommissioningSession | None
    wiring: tuple
    run_cap_v: float | None = None  # this ramp's own cap (af_drive_cap)

    mode = "commissioning"
    enabled = False

    def require_acknowledgement(self, confirm=None):
        message = commissioning_warning(self.coil)
        if self.session is not None:
            self.session.announce(message)
            if self.session.acknowledged:
                return
            if confirm is not None and confirm(message):
                self.session.acknowledge()
                return
        raise ValueError(message)

    def register_limits(self, request, configured_max_v):
        self.require_acknowledgement()
        if not math.isfinite(configured_max_v) or not 0 < configured_max_v <= 10:
            raise ValueError("AF requires a configured DAC voltage limit in (0, 10] V.")
        if request.active_coil != self.coil or not math.isclose(request.sine_freq_hz, self.frequency_hz, rel_tol=1e-6):
            raise ValueError("AF commissioning guard must match the requested coil and frequency.")
        limit = min(self.cap_v, configured_max_v)
        if request.ramp_peak_voltage > limit:
            raise ValueError(f"AF drive exceeds the {self.coil} DAC limit of {limit:g} V.")
        return _within_run_cap(self, request, request.ramp_peak_voltage, limit)

    def observe_peak(self, monitor_v, drive_v):
        floor_v = 10 * 20 / 65536
        if not math.isfinite(drive_v) or not floor_v <= drive_v < 10 or not math.isfinite(monitor_v) or monitor_v < 0:
            return None
        key = (self.coil, self.frequency_hz, self.wiring)
        if monitor_v < floor_v or monitor_v >= 32767 * 20 / 65536:
            # A dead or railed monitor can show drift but cannot seed the baseline.
            return self.session.observe(key, monitor_v / drive_v, seed=False)
        return self.session.observe(key, monitor_v / drive_v)

    def evidence(self):
        return dict(drive_cap_v=self.cap_v, run_cap_v=self.run_cap_v, enabled=False, ratio_drift_tolerance=_RATIO_DRIFT_TOLERANCE)


@dataclass(frozen=True)
class AfReadbackGuard:
    drive_v: tuple[float, ...]
    monitor_v: tuple[float, ...]
    field_mT: tuple[float, ...]
    cap_v: float
    tolerance: float
    settle_s: float
    enabled: bool
    source: str
    run_cap_v: float | None = None  # this ramp's own cap (af_drive_cap)

    mode = "calibrated"

    def register_limits(self, request, configured_max_v):
        # Legacy firmware increments before checking its limits. Reserve two
        # timer steps plus two DAC counts for float and DAC rounding.
        if not math.isfinite(configured_max_v) or not 0 < configured_max_v <= 10:
            raise ValueError("AF requires a configured DAC voltage limit in (0, 10] V.")
        ticks = max(800, round(40_000_000 / request.io_rate_hz))
        ceiling = min(self.cap_v, 32767 * 20 / 65536)
        trigger = ceiling - 2 * (request.slope_up * ticks * 25e-9 + 20 / 65536)
        if trigger <= 0:
            raise ValueError("AF drive cap leaves no room for this ramp-up step.")
        fixed_limit = min(trigger, configured_max_v)
        if request.ramp_mode == 3 and request.ramp_peak_voltage > fixed_limit:
            raise ValueError(f"AF fixed drive exceeds the guarded limit of {fixed_limit:.6g} V. Reduce the requested drive.")
        return _within_run_cap(self, request, min(request.ramp_peak_voltage, trigger),
                               min(configured_max_v, trigger) if request.ramp_mode < 3 else configured_max_v)

    def mismatch(self, monitor_v, drive_before_v, drive_after_v):
        if (any(not math.isfinite(v) or v < 0 for v in (monitor_v, drive_before_v, drive_after_v))
                or drive_after_v < drive_before_v):
            return "AF readback guard received invalid ADwin peak telemetry."
        if drive_after_v > self.cap_v:
            return f"AF readback guard saw {drive_after_v:.6g} V drive above the {self.cap_v:.6g} V cap."
        if not self.enabled:
            return None
        expected_low = _interpolate(drive_before_v, self.drive_v, self.monitor_v)
        expected_high = _interpolate(drive_after_v, self.drive_v, self.monitor_v)
        # Ten ADC counts of absolute allowance for offset, noise and low drive.
        floor_v = 10 * 20 / 65536
        low = expected_low * (1 - self.tolerance) - floor_v
        high = expected_high * (1 + self.tolerance) + floor_v
        if not low <= monitor_v <= high:
            direction = "low" if monitor_v < low else "high"
            return (f"AF readback guard: monitor too {direction} ({monitor_v:.6g} V, expected "
                    f"{max(0., low):.6g}–{high:.6g} V at {drive_before_v:.6g}–{drive_after_v:.6g} V DAC).")
        return None

    def evidence(self):
        return dict(source=self.source, drive_cap_v=self.cap_v, run_cap_v=self.run_cap_v, tolerance=self.tolerance,
                    settle_s=self.settle_s, enabled=self.enabled, drive_to_monitor_and_field=list(
                        zip(self.drive_v, self.monitor_v, self.field_mT)))


def accepted_guard(config, coil, frequency_hz, *, session=None):
    """Use the accepted 908A transfer when present, otherwise the station DAC limit."""
    source = config.get("calibration_source", "")
    if (not math.isfinite(frequency_hz) or frequency_hz <= 0
            or coil not in {"axial", "transverse"} or config.get("enabled") is not True
            or str(config.get("system", "")).upper() != "ADWIN"):
        raise ValueError("AF requires an enabled ADwin station, a supported coil and a positive frequency.")
    points = None
    if isinstance(source, str) and source.strip() and config.get(f"{coil}_calibrated") is True:
        try:
            points = config.get(f"{coil}_drive_calibration") if math.isclose(
                float(config.get(f"{coil}_frequency_hz", 0)), frequency_hz, rel_tol=1e-6) else None
            if points in (None, [], ()):
                for hz, curve in config.get(f"{coil}_drive_calibration_by_hz", {}).items():
                    if math.isclose(float(hz), frequency_hz, rel_tol=1e-6):
                        points = curve
                        break
        except (AttributeError, TypeError, ValueError) as exc:
            raise ValueError(f"Invalid accepted {coil} AF drive calibration frequency settings.") from exc
    if points in (None, [], ()):
        cap = config.get(f"{coil}_ramp_max_v", 0)
        if isinstance(cap, bool) or not isinstance(cap, (int, float)) or not 0 < cap <= 10:
            raise ValueError(f"{commissioning_warning(coil)}. Configure a DAC voltage limit in (0, 10] V.")
        masks = station_relay_masks(config)
        if not valid_relay_masks(*masks):
            raise ValueError("Commissioning requires distinct AF relay masks in 1..63.")
        wiring = (int(config.get("board") or 1), config.get("ramp_dac_chan", 1),
                  config.get("monitor_adc_chan"), *masks)
        return AfCommissioningGuard(coil, frequency_hz, cap, session, wiring)
    try:
        curve = [(0., 0., 0.), *_drive_calibration_points(points)]
        drive, monitor, field = zip(*curve)
        field_cap = float(config[f"{coil}_max_mT"])
        margin = float(config.get("guard_drive_margin", 1.0))
        window = float(config.get("guard_settle_s", .1))
        tolerance = config.get("guard_tolerance")
        if tolerance is None:
            residuals = [
                abs(_interpolate(drive[i], (drive[i - 1], drive[i + 1]), (monitor[i - 1], monitor[i + 1]))
                    / monitor[i] - 1)
                for i in range(1, len(curve) - 1)
            ]
            tolerance = min(.30, max(.15, 3 * median(residuals)))
        tolerance = float(tolerance)
        enabled = config.get("guard_enabled", True)
        if (not math.isfinite(field_cap) or field_cap <= 0 or not 0 < margin <= 1
                or not math.isfinite(window) or window < 0 or not 0 < tolerance < 1 or type(enabled) is not bool):
            raise ValueError("Invalid AF guard field cap, margin, settle time or tolerance.")
    except (KeyError, TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"Invalid accepted {coil} AF drive calibration or guard settings: {exc}") from exc
    cap = _interpolate(min(field_cap, field[-1]), field, drive) * margin
    return AfReadbackGuard(drive, monitor, field, cap, tolerance, max(window, 3 / frequency_hz), enabled, source)


def load_guard_station(board):
    """Match standalone tuning to the configured station wiring before arming."""
    try:
        cfg = json.loads(station_config_path().read_text(encoding="utf-8"))["af_demag"]
        wiring = board.relay_wiring() if getattr(board, "station_bound", False) else None
        masks = (wiring.axial_mask, wiring.transverse_mask) if wiring is not None else station_relay_masks(cfg)
        if not valid_relay_masks(*masks):
            raise ValueError("Station AF relay masks must be distinct integer output words in 1..63.")
        if (int(cfg.get("board") or 1), cfg.get("ramp_dac_chan", 1), cfg.get("monitor_adc_chan"),
                *masks) != (
                board.board_num, board.ramp_dac_chan, board.monitor_adc_chan, board.axial_relay_mask, board.trans_relay_mask):
            raise ValueError("AF Tuner board, DAC, ADC and coil relays must match the station settings.")
        return dict({key: value for key, value in cfg.items() if key not in RELAY_MASK_KEYS},
                    axial_relay_mask=masks[0], transverse_relay_mask=masks[1])
    except (OSError, KeyError, TypeError, AttributeError) as exc:
        raise ValueError("AF Tuner requires station settings with AF wiring and DAC voltage limits.") from exc


def _drive_calibration_points(points):
    curve = [(0., 0., 0.), *(tuple(map(float, row)) for row in points)]
    if (len(curve) < 3 or any(len(row) != 3 or not all(map(math.isfinite, row)) for row in curve)
            or any(any(a >= b for a, b in zip(previous, row)) for previous, row in zip(curve, curve[1:]))):
        raise ValueError("DAC, monitor and field columns must strictly increase from zero.")
    if any(value > 10 for value in curve[-1][:2]):
        raise ValueError("Calibration exceeds the ADwin voltage range.")
    return curve[1:]


def commissioning_drive_calibration(firings):
    """Build reviewable DAC/monitor/908A triples from (history metadata, signed mT) pairs.

    Use None for mT to use the peak already attached to the history record.
    """
    points = []
    station = frequency = None
    for record, peak_mT in firings:
        if (record.get("guard_mode") != "commissioning" or record.get("outcome") != "ok"
                or record.get("simulated") is not False or record.get("chain") != "coil firing"
                or record.get("coil") not in {"axial", "transverse"}
                or record.get("peak_source") != "adc_samples" or record.get("drive_peak_source") != "dac_command_samples"
                or record.get("capture_truncated") or record.get("readback_diagnostics", {}).get("clipped")):
            raise ValueError("Use completed physical commissioning firings with full, unrailed ADC and DAC captures.")
        if not valid_relay_masks(record.get("axial_relay_mask"), record.get("transverse_relay_mask")):
            raise ValueError("Commissioning records must include the current AF relay masks.")
        binding = tuple(record[key] for key in ("coil", "board", "process", "process_file", "boot_file", "firmware_version",
                                                "ramp_dac_chan", "monitor_adc_chan", "axial_relay_mask", "transverse_relay_mask"))
        # Legacy captures predate per-bit polarity and were all active-high.
        binding += (record.get("safe_off_word", 0),)
        hz = float(record["ramp"]["sine_freq_hz"])
        if not math.isfinite(hz) or hz <= 0:
            raise ValueError("Commissioning records require a positive frequency.")
        if station is None:
            station, frequency = binding, hz
        elif station != binding or not math.isclose(frequency, hz, rel_tol=1e-6):
            raise ValueError("Combine firings from one coil, wiring, firmware and frequency.")
        peak = record.get("gaussmeter_peak_mT") if peak_mT is None else peak_mT
        if peak is None:
            raise ValueError("A paired 908A peak is required for each commissioning firing.")
        points.append((float(record["drive_peak_v"]), float(record["measured_peak_v"]), abs(float(peak))))
    return [list(point) for point in _drive_calibration_points(sorted(points))]


def simulate_guarded_peak(guard, drive_v, *, monitor_scale=1.0):
    """Apply the same envelope cap and plausibility limits to a synthetic peak."""
    drive_v = min(drive_v, guard.cap_v)
    monitor_v = _interpolate(drive_v, guard.drive_v, guard.monitor_v) * monitor_scale
    reason = guard.mismatch(monitor_v, drive_v, drive_v)
    if reason:
        raise AfReadbackAbort(reason)
    return drive_v, monitor_v
