"""VB6's calibrated and uncalibrated AF ramps, planned from the station's saved AF settings.

References: frmAF_2G.FindXCalibValue, modAF_DAQ.FindFieldFromVolts and
frmADWIN_AF.SetPeakValues/GetUpSlope/GetDownSlope. ``cfg`` is an AfDemagConfig.
The planned drive is where the board starts looking for the monitor voltage. The
sineout process keeps raising it until the monitor gets there or the drive
reaches its limit. This module never opens hardware.
"""
from __future__ import annotations

from dataclasses import dataclass
import math

from .af_relay_settings import valid_relay_masks


def _positive(name: str, value: float) -> float:
    number = float(value)
    if not math.isfinite(number) or number <= 0:
        raise ValueError(f"AF {name} must be finite and positive.")
    return number


@dataclass(frozen=True)
class CalibratedAfRamp:
    label: str
    coil: str
    field_mT: float
    monitor_peak_v: float
    ramp_peak_v: float
    frequency_hz: float
    slope_up_vps: float
    slope_down_vps: float
    hold_ms: int
    io_rate_hz: float
    calibration_source: str
    ramp_mode: int = 2  # legacy CalRamp=True; mode 3 is CLIPTEST


def _calibration_points(coil, cfg):
    try:
        points = [(float(p[0]), float(p[1])) for p in getattr(cfg, f"{coil}_calibration") if len(p) == 2]
        if len(points) != len(getattr(cfg, f"{coil}_calibration")):
            raise ValueError("Each calibration point requires voltage and field.")
    except (TypeError, ValueError, IndexError) as exc:
        raise ValueError(f"Invalid {coil} AF calibration table.") from exc
    if len(points) < 2 or any(not math.isfinite(x) or not math.isfinite(y) or x < 0 or y <= 0 for x, y in points):
        raise ValueError(f"Invalid {coil} AF calibration table.")
    if any(b[1] <= a[1] or b[0] < a[0] for a, b in zip(points, points[1:])):
        raise ValueError(f"{coil} AF calibration fields must increase and voltages must not decrease.")
    # VB6 uses its zero-initialized element 0 for the first interval, and the
    # final two points for extrapolation bounded by the configured field max.
    return [(0.0, 0.0), *points]


def _starting_drive(coil, monitor, cfg):
    monitor_max = _positive(f"{coil} monitor limit", getattr(cfg, f"{coil}_monitor_max_v"))
    ramp_max = _positive(f"{coil} ramp limit", getattr(cfg, f"{coil}_ramp_max_v"))
    if monitor_max > 10 or ramp_max > 10 or not 0 <= monitor <= monitor_max:
        raise ValueError("AF calibration exceeds ADwin monitor/ramp voltage limits.")
    # The /2 transverse factor is explicitly present in UpdateFields.
    return monitor / monitor_max * ramp_max / (2 if coil == "transverse" else 1)


def plan_calibrated_af_ramp(label: str, field_mT: float, coil: str, cfg) -> CalibratedAfRamp:
    """VB6's Calibrated Ramp: the field sets the monitor voltage to reach."""
    if coil not in {"axial", "transverse"}:
        raise ValueError("AF coil must be axial or transverse.")
    if not cfg.enabled or cfg.system.upper() != "ADWIN":
        raise ValueError("An enabled ADWIN AF system is required.")
    if not cfg.calibration_source.strip() or not getattr(cfg, f"{coil}_calibrated"):
        raise ValueError(f"Accepted {coil} AF calibration is required.")
    if not valid_relay_masks(cfg.axial_relay_mask, cfg.transverse_relay_mask):
        raise ValueError("AF coil relay masks must be distinct integer output words in 1..63.")
    requested = float(field_mT)
    maximum = _positive(f"{coil} maximum field", getattr(cfg, f"{coil}_max_mT"))
    minimum = float(getattr(cfg, f"{coil}_min_mT"))
    if not math.isfinite(minimum) or not 0 <= minimum <= maximum:
        raise ValueError(f"Invalid {coil} AF field limits.")
    if not math.isfinite(requested) or requested < 0 or requested > maximum or (requested != 0 and requested < minimum):
        raise ValueError(f"AF field {requested:g} mT is outside the {coil} calibration limits {minimum:g}..{maximum:g} mT.")
    points = _calibration_points(coil, cfg)
    low, high = points[-2:]
    for low_candidate, high_candidate in zip(points, points[1:]):
        if requested <= high_candidate[1]:
            low, high = low_candidate, high_candidate
            break
    monitor = low[0] + (requested - low[1]) * (high[0] - low[0]) / (high[1] - low[1])
    ramp = _starting_drive(coil, monitor, cfg)
    frequency, slope_up, slope_down, hold_ms, rate = _ramp_dynamics(coil, ramp, cfg)
    return CalibratedAfRamp(label, coil, requested, monitor, ramp, frequency, slope_up, slope_down,
                            hold_ms, rate, cfg.calibration_source)


def plan_uncalibrated_af_ramp(label: str, monitor_v: float, coil: str, cfg) -> CalibratedAfRamp:
    """VB6's Uncalibrated Ramp: the operator gives the monitor voltage to reach.

    The field is what the saved table gives for that voltage, or 0 without one.
    """
    if coil not in {"axial", "transverse"}:
        raise ValueError("AF coil must be axial or transverse.")
    if not cfg.enabled or cfg.system.upper() != "ADWIN":
        raise ValueError("An enabled ADWIN AF system is required.")
    if not valid_relay_masks(cfg.axial_relay_mask, cfg.transverse_relay_mask):
        raise ValueError("AF coil relay masks must be distinct integer output words in 1..63.")
    monitor = _positive("peak monitor voltage", monitor_v)
    ramp = _starting_drive(coil, monitor, cfg)
    frequency, slope_up, slope_down, hold_ms, rate = _ramp_dynamics(coil, ramp, cfg)
    return CalibratedAfRamp(label, coil, field_for_monitor(coil, monitor, cfg) or 0.0, monitor, ramp, frequency,
                            slope_up, slope_down, hold_ms, rate, cfg.calibration_source)


def field_for_monitor(coil: str, monitor_v: float, cfg) -> float | None:
    """The field in mT that the saved table gives for a monitor voltage (VB6 FindFieldFromVolts)."""
    if not getattr(cfg, f"{coil}_calibrated"):
        return None
    points = _calibration_points(coil, cfg)
    low, high = points[-2:]
    for low_candidate, high_candidate in zip(points, points[1:]):
        if monitor_v <= high_candidate[0]:
            low, high = low_candidate, high_candidate
            break
    if high[0] <= low[0]:
        return high[1]
    return low[1] + (monitor_v - low[0]) * (high[1] - low[1]) / (high[0] - low[0])


def _ramp_dynamics(coil, ramp, cfg):
    frequency = _positive(f"{coil} resonance frequency", getattr(cfg, f"{coil}_frequency_hz"))
    rate = _positive("IO rate", cfg.io_rate_hz)
    if rate > 50000:
        raise ValueError("AF IO rate exceeds the shipped sineout process's 50 kHz limit.")
    if rate / frequency < 4:
        raise ValueError("AF IO rate must provide at least four samples per period.")
    min_ms = _positive("minimum ramp-up duration", cfg.ramp_up_min_ms)
    max_ms = _positive("maximum ramp-up duration", cfg.ramp_up_max_ms)
    if max_ms < min_ms:
        raise ValueError("AF ramp-up duration bounds are reversed.")
    up_duration_ms = round(ramp / _positive(f"{coil} ramp-up rate", getattr(cfg, f"{coil}_ramp_up_vps")) * 1000)
    up_duration_ms = min(max_ms, max(min_ms, up_duration_ms))
    min_periods = _positive("minimum ramp-down periods", cfg.ramp_down_min_periods)
    max_periods = _positive("maximum ramp-down periods", cfg.ramp_down_max_periods)
    if max_periods < min_periods:
        raise ValueError("AF ramp-down period bounds are reversed.")
    periods = min(max_periods, max(min_periods, round(_positive("ramp-down periods per volt", cfg.ramp_down_periods_per_v) * ramp)))
    hold_ms = max(100, int(_positive("peak hold periods", cfg.hold_peak_periods) / frequency * 1000))
    return frequency, ramp / (up_duration_ms / 1000), ramp / (periods / frequency), hold_ms, rate
