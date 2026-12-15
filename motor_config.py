"""Pure mapping from station settings to motor controller settings. No I/O."""
from __future__ import annotations

from dataclasses import fields
import math

from rapidpy_common.config import AppConfig
from rapidpy_common.hardware import MotorControllerConfig


def _to_float(value: object, *, default: float) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _to_speed_percent(value: object, *, default: float) -> float:
    val = _to_float(value, default=default)
    if val <= 0:
        return default
    if val > 100:
        return 100.0
    return val


def _scale_motor_speed(base: int, scale_pct: float, *, minimum: int = 100_000) -> int:
    """Scale a motor speed counter using a legacy percent control.

    RapidPy keeps ``changer.speed_xy`` and ``changer.speed_z`` as percentage-like
    fields in the UI for familiar control semantics. To preserve existing defaults,
    a value of ``20`` for ``speed_xy`` keeps ``changer_speed`` unchanged.
    """
    if base <= 0:
        return minimum
    factor = max(0.01, min(100.0, scale_pct)) / 20.0
    scaled = int(base * factor)
    return max(minimum, scaled)


def build_motor_controller_config(config: AppConfig) -> MotorControllerConfig:
    """Map legacy RapidMain changer settings into motor controller settings."""
    defaults = MotorControllerConfig()
    if config.motor_station.calibration_source:
        values = config.motor_station.controller
        known = {item.name for item in fields(MotorControllerConfig)}
        if any(key not in known or not math.isfinite(float(value)) for key, value in values.items()):
            raise ValueError("Invalid native motor calibration.")
        required = {"slot_min", "slot_max", "one_step", "changer_speed", "turner_speed",
                    "turning_motor_full_rotation", "turning_motor_1rps", "lift_speed_slow",
                    "lift_speed_normal", "lift_speed_fast", "lift_acceleration", "meas_pos",
                    "sample_bottom", "sample_height", "updown_torque_factor", "updown_max_torque", "pickup_torque_throttle"}
        if not required.issubset(values):
            raise ValueError("Incomplete native motor calibration: " + ", ".join(sorted(required - values.keys())))
        if values["one_step"] == 0 or values["turning_motor_full_rotation"] == 0 or values["slot_max"] < values["slot_min"]:
            raise ValueError("Invalid native motor travel calibration.")
        positive = required - {"one_step", "turning_motor_full_rotation", "meas_pos", "sample_bottom"}
        if any(values[key] <= 0 for key in positive) or values["pickup_torque_throttle"] > 1 or values["updown_torque_factor"] > 100 or values["updown_max_torque"] > 32767:
            raise ValueError("Invalid native motor speed/torque calibration.")
        fractional = {"one_step", "pickup_torque_throttle"}
        if config.motor_station.use_xy_table is False:
            fractional.add("sample_hole_alignment_offset")
            values = {"sample_hole_alignment_offset": -.02, **values}
        if any(not float(value).is_integer() for key, value in values.items() if key not in fractional):
            raise ValueError("Native motor integer settings must not contain fractional units.")
        values = dict(values, meas_pos=config.motion.meas_pos, sample_bottom=config.motion.sample_bottom,
                      sample_height=config.motion.sample_height)
        return MotorControllerConfig(**{key: float(value) if key in fractional else int(value) for key, value in values.items()})
    xy_pct = _to_speed_percent(config.changer.speed_xy, default=20.0)
    z_pct = _to_speed_percent(config.changer.speed_z, default=15.0)
    return MotorControllerConfig(
        changer_speed=_scale_motor_speed(defaults.changer_speed, xy_pct),
        turner_speed=defaults.turner_speed,
        lift_speed_slow=_scale_motor_speed(defaults.lift_speed_slow, z_pct),
        lift_speed_normal=_scale_motor_speed(defaults.lift_speed_normal, z_pct),
        lift_speed_fast=_scale_motor_speed(defaults.lift_speed_fast, z_pct),
    )
