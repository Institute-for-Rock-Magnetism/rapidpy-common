"""Cap one monitored AF ramp at 50% over the drive it should need.

VB6's board process raises the drive until the monitor reaches its target. If the
monitor signal fails, nothing else stops it short of the coil's voltage limit. The
expected drive comes from the coil's accepted drive calibration, or from the
monitor/drive ratio of its recent recorded runs.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from statistics import median

from .af_history import AfHistory
from .af_readback_guard import _interpolate

OVERDRIVE = 1.5
_LSB_V = 20 / 65536
_MIN_MONITOR_V = 0.01  # below this the ratio is mostly noise
_MIN_RATIO = 0.05
_RECENT = 5


@dataclass(frozen=True)
class RunCap:
    expected_v: float
    cap_v: float
    measured: bool  # False: VB6's starting drive, because no usable run is recorded


def reached_target(monitor_v: float, target_v: float) -> bool:
    return monitor_v >= target_v * 0.95 - 10 * _LSB_V


def recent_ratio(coil: str, frequency_hz: float, *, history=None) -> float | None:
    """The coil's monitor/drive ratio from its latest good runs, or None."""
    try:
        runs = (history or AfHistory()).list_firings(
            coil=coil, frequency_hz=frequency_hz, outcome="ok", simulated=False, chain="coil firing",
            with_transfer=True, limit=50)
    except Exception:  # an unreadable history must leave the tighter fallback cap in force
        return None
    ratios = []
    for run in runs:
        peak, ratio, ramp = run.get("measured_peak_v") or 0.0, run["readback_drive_ratio"], run.get("ramp") or {}
        monitored = ramp.get("ramp_mode") in (1, 2) and "peak_monitor_voltage" in ramp
        if peak < _MIN_MONITOR_V or ratio < _MIN_RATIO:
            continue
        if monitored and not reached_target(peak, ramp["peak_monitor_voltage"]):
            continue  # a ramp that stopped short must not raise the next one's cap
        ratios.append(ratio)
        if len(ratios) == _RECENT:
            break
    return median(ratios) if ratios else None


def run_cap(monitor_v: float, starting_v: float, limit_v: float, ratio: float | None, *, guard=None) -> RunCap:
    """The cap for one ramp to *monitor_v*, never above *limit_v*."""
    if getattr(guard, "mode", None) == "calibrated":
        expected, measured = _interpolate(monitor_v, guard.monitor_v, guard.drive_v), True
    elif ratio is not None:
        expected, measured = monitor_v / ratio, True
    else:
        expected, measured = starting_v, False
    return RunCap(expected, min(OVERDRIVE * expected, limit_v), measured)


def cap_guard(guard, request, limit_v: float, *, history=None):
    """Return *guard* with this ramp's cap. Fixed-drive runs never search for a target, so they are unchanged."""
    if request.ramp_mode >= 3 or request.peak_monitor_voltage <= 0:
        return guard
    ratio = None if guard.mode == "calibrated" else recent_ratio(
        request.active_coil, request.sine_freq_hz, history=history)
    cap = run_cap(request.peak_monitor_voltage, request.ramp_peak_voltage, limit_v, ratio, guard=guard)
    return replace(guard, run_cap_v=cap.cap_v)


def shortfall(request, result, guard) -> str:
    """Why a monitored ramp did not deliver its peak, or an empty string."""
    if request.ramp_mode >= 3 or request.peak_monitor_voltage <= 0:
        return ""
    target, peak, cap = request.peak_monitor_voltage, result.adc_peak_v, guard.run_cap_v
    at_cap = cap is not None and result.ramp_peak_v >= cap * 0.97
    if reached_target(peak, target) if peak is not None else not at_cap:
        return ""
    reading = "" if peak is None else f" The monitor read {peak:.3f} V of {target:.3f} V."
    where = f"stopped at its {cap:.3g} V drive cap" if at_cap else f"ended early at {result.ramp_peak_v:.3g} V drive"
    return (f"The {request.active_coil} AF ramp {where} before the monitor reached its target.{reading} "
            "The full field was not applied. Check the AF monitor cable and amplifier, then run Constant sine "
            "on this coil in the ADwin tester.")
