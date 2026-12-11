"""Accepted AF drive transfer and the host-side readback plausibility check."""

from bisect import bisect_right
from dataclasses import dataclass
import json
import math
import os
from pathlib import Path
from statistics import median


def station_config_path():
    return Path(os.environ.get("RAPID_CONFIG") or Path.home() / ".rapid" / "config.json").expanduser()


def _interpolate(value, xs, ys):
    index = max(0, min(bisect_right(xs, value) - 1, len(xs) - 2))
    return ys[index] + (value - xs[index]) * (ys[index + 1] - ys[index]) / (xs[index + 1] - xs[index])


class AfReadbackAbort(RuntimeError):
    """A plausibility trip after verified output recovery."""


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
        return min(request.ramp_peak_voltage, trigger), min(configured_max_v, trigger) if request.ramp_mode < 3 else configured_max_v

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
        return dict(source=self.source, drive_cap_v=self.cap_v, tolerance=self.tolerance,
                    settle_s=self.settle_s, enabled=self.enabled, drive_to_monitor_and_field=list(
                        zip(self.drive_v, self.monitor_v, self.field_mT)))


def accepted_guard(config, coil, frequency_hz):
    """Build from station settings, including the independently accepted 908A transfer."""
    source = config.get("calibration_source", "")
    missing = f"Accepted {coil} AF DAC/monitor/field calibration is required at {frequency_hz:g} Hz."
    if (not math.isfinite(frequency_hz) or frequency_hz <= 0
            or coil not in {"axial", "transverse"} or config.get("enabled") is not True
            or str(config.get("system", "")).upper() != "ADWIN"
            or not isinstance(source, str) or not source.strip() or config.get(f"{coil}_calibrated") is not True):
        raise ValueError(missing)
    try:
        points = config.get(f"{coil}_drive_calibration") if math.isclose(
            float(config.get(f"{coil}_frequency_hz", 0)), frequency_hz, rel_tol=1e-6) else None
        if not points:
            for hz, curve in config.get(f"{coil}_drive_calibration_by_hz", {}).items():
                if math.isclose(float(hz), frequency_hz, rel_tol=1e-6):
                    points = curve
                    break
    except (AttributeError, TypeError, ValueError) as exc:
        raise ValueError(f"Invalid accepted {coil} AF drive calibration frequency settings.") from exc
    if not points:
        raise ValueError(missing)
    try:
        curve = [(0., 0., 0.), *(tuple(map(float, row)) for row in points)]
        if (len(curve) < 3 or any(len(row) != 3 or not all(map(math.isfinite, row)) for row in curve)
                or any(any(a >= b for a, b in zip(previous, row)) for previous, row in zip(curve, curve[1:]))):
            raise ValueError("DAC, monitor and field columns must strictly increase from zero.")
        drive, monitor, field = zip(*curve)
        if drive[-1] > 10 or monitor[-1] > 10:
            raise ValueError("Calibration exceeds the ADwin voltage range.")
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
    """Match standalone tuning to the accepted station wiring before arming."""
    try:
        cfg = json.loads(station_config_path().read_text(encoding="utf-8"))["af_demag"]
        if (int(cfg.get("board") or 1), cfg.get("ramp_dac_chan", 1), cfg.get("monitor_adc_chan"),
                cfg.get("axial_relay_bit"), cfg.get("transverse_relay_bit")) != (
                board.board_num, board.ramp_dac_chan, board.monitor_adc_chan, board.axial_relay_bit, board.trans_relay_bit):
            raise ValueError("AF Tuner board, DAC, ADC and coil relays must match the accepted station settings.")
        return cfg
    except (OSError, KeyError, TypeError) as exc:
        raise ValueError("AF Tuner requires accepted AF drive calibration in the station settings.") from exc


def simulate_guarded_peak(guard, drive_v, *, monitor_scale=1.0):
    """Apply the same envelope cap and plausibility limits to a synthetic peak."""
    drive_v = min(drive_v, guard.cap_v)
    monitor_v = _interpolate(drive_v, guard.drive_v, guard.monitor_v) * monitor_scale
    reason = guard.mismatch(monitor_v, drive_v, drive_v)
    if reason:
        raise AfReadbackAbort(reason)
    return drive_v, monitor_v
