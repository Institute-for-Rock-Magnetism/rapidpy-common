"""Project accepted station settings into a read-only display geometry."""
from __future__ import annotations

from dataclasses import asdict, fields, replace
from hashlib import sha256
import json
import math
from typing import TYPE_CHECKING

from rapidpy_common.hardware import sample_dropoff_position
from rapidpy_common.sample_tray import (
    TRAY_CENTER_DROP_HOLE, TRAY_GRID_COLS, TRAY_GRID_ROWS, tray_logical_position,
)

from .model import (
    AXIS_UNITS, Axis, AxisGeometry, CalibrationFlag, ChangerGeometry, ChangerKind,
    CoilGeometry, FieldKind, GeometryIssue as Issue, MechanicalProfile, Station,
    StationKind, TraySlot, TwinGeometry,
)

if TYPE_CHECKING:
    from rapidpy_common.config import AppConfig, TwinDisplayConfig


def finite(value: object) -> float | None:
    if type(value) in (int, float):
        try:
            number = float(value)
            if math.isfinite(number):
                return number
        except OverflowError:
            pass
    return None


def positive(value: object) -> float | None:
    number = finite(value)
    return number if number is not None and number > 0 else None


def to_axis_units(raw: float | None, axis: AxisGeometry) -> float | None:
    if raw is None or axis.unit_per_count is None:
        return None
    return finite((raw - axis.raw_at_zero) * axis.unit_per_count)


def _flag(calibrated: bool) -> CalibrationFlag:
    return CalibrationFlag.CALIBRATED if calibrated else CalibrationFlag.UNCALIBRATED


def _pair(value, convert):
    if isinstance(value, (tuple, list)) and len(value) == 2:
        first, second = map(convert, value)
        if first is not None and second is not None:
            return first, second
    return None


def _profile(profile: TwinDisplayConfig, issues: set[Issue]):
    def mapping(value, keys, convert):
        if not isinstance(value, dict):
            issues.add(Issue.PROFILE_INVALID)
            return {}
        result = {}
        for key, entry in value.items():
            converted = convert(entry)
            if key in keys and converted is not None:
                result[key] = converted
            else:
                issues.add(Issue.PROFILE_INVALID)
        return result

    dimension_names = {item.name for item in fields(MechanicalProfile)} - {
        "profile_id", "source", "station_dimensions",
    }
    dimensions = mapping(profile.mechanical, dimension_names, positive)
    station = mapping(profile.station_dimensions, StationKind.__members__, lambda pair: _pair(pair, positive))
    velocity = mapping(profile.velocity_per_native, Axis.__members__, positive)
    acceleration = mapping(profile.acceleration_per_native, Axis.__members__, positive)
    xy = _pair(profile.xy_counts_per_cm, lambda value: finite(value) or None)
    if xy is not None and not all(math.isfinite(1 / scale) for scale in xy):
        xy = None
    pitch = positive(profile.changer_pitch_cm)
    profile_id = profile.profile_id if isinstance(profile.profile_id, str) else ""
    if (getattr(profile, "_invalid_section", False) or not isinstance(profile.profile_id, str)
            or (profile.xy_counts_per_cm != [] and xy is None)
            or (profile.changer_pitch_cm is not None and pitch is None)):
        issues.add(Issue.PROFILE_INVALID)
    mechanical = MechanicalProfile(
        profile_id=profile_id,
        station_dimensions=tuple((kind, *station[kind.name]) for kind in StationKind if kind.name in station),
        source="twin_display" if dimensions or station else "",
        **dimensions,
    )
    return mechanical, xy, pitch, velocity, acceleration


def _integer(value):
    number = finite(value)
    return int(number) if number is not None and number.is_integer() else None


def _changer(station, controller, accepted, xy, pitch, issues):
    if station.use_xy_table is True:
        home = _pair(station.xy_home, _integer)
        if xy is None or home is None:
            issues.add(Issue.XY_SCALE_UNKNOWN)
        coordinates = {}
        for key, value in station.xy_positions.items():
            raw = _pair(value, _integer)
            if isinstance(key, str) and key.isascii() and key.isdecimal() and len(key) <= 10 and raw is not None:
                slot = int(key)
                if slot > 0:
                    coordinates[slot] = raw
        tray_size = TRAY_GRID_ROWS * TRAY_GRID_COLS
        load = _integer(station.hole_slot) or None
        # The native Berkeley profile may include a separate exchange/home index.
        default = set(range(1, tray_size + 1)).issubset(coordinates) and load == TRAY_CENTER_DROP_HOLE
        slots = tuple(
            TraySlot(slot, tray_logical_position(slot) if slot <= tray_size else None, raw,
                     _pair(tuple((count - origin) / scale for count, origin, scale in zip(raw, home, xy)), finite)
                     if home is not None and xy is not None else None)
            for slot, raw in sorted(coordinates.items())
        )
        bounds = (slots[0].number, slots[-1].number) if slots else None
        return ChangerGeometry(ChangerKind.TRAY, slots, home, load, pitch, source="motor_station",
                               slot_bounds=bounds, default_tray_layout=default)
    if station.use_xy_table is False:
        supported = (accepted and controller.slot_min == 1 and 1 <= controller.slot_max <= 32767
                     and abs(controller.sample_hole_alignment_offset) < .5
                     and abs(controller.one_step) * controller.slot_max < 2**31)
        one_step = (finite(controller.one_step) or None) if supported else None
        bounds = (controller.slot_min, controller.slot_max) if one_step is not None else None
        if one_step is None:
            issues.add(Issue.CHAIN_REFERENCE_UNKNOWN)
        if pitch is None:
            issues.add(Issue.CHAIN_PITCH_UNKNOWN)
        return ChangerGeometry(
            ChangerKind.CHAIN, load_slot=_integer(station.hole_slot) or None, pitch_cm=pitch,
            chain_counts_per_slot=one_step, source="motor_station", slot_bounds=bounds,
            chain_alignment_offset=controller.sample_hole_alignment_offset if accepted else 0.,
        )
    return ChangerGeometry(ChangerKind.UNKNOWN)


def _knots(raw) -> tuple[tuple[float, float], ...]:
    if not isinstance(raw, (tuple, list)):
        return ()
    pairs = [_pair(row, finite) for row in raw]
    if any(pair is None or min(pair) < 0 for pair in pairs):
        return ()
    ordered = tuple(sorted(pairs))
    if not ordered or any(x2 <= x1 or y2 <= y1 for (x1, y1), (x2, y2) in zip(ordered, ordered[1:])):
        return ()
    if ordered[0][0] > 0 and ordered[0][1] > 0:
        ordered = ((0., 0.), *ordered)
    return ordered if len(ordered) >= 2 and ordered[0] == (0., 0.) else ()


def _coils(config):
    af, pulse, arm = config.af_demag, config.pulse_irm, config.irm_arm

    def build(kind, cfg, name, *, af_coil):
        knots = _knots(getattr(cfg, name + "_calibration")) if getattr(cfg, name + "_calibrated") else ()
        return CoilGeometry(
            kind, positive(getattr(cfg, name + "_min_mT")), positive(getattr(cfg, name + "_max_mT")),
            positive(getattr(af, name + "_ramp_max_v") if af_coil else pulse.control_max_v),
            positive(getattr(af, name + "_monitor_max_v") if af_coil
                     else getattr(pulse, name + "_capacitor_max_v")),
            positive(getattr(af, name + "_frequency_hz")) if af_coil else None,
            knots, _flag(bool(knots)), cfg.calibration_source,
        )

    axial = build(FieldKind.AF_AXIAL, af, "axial", af_coil=True)
    transverse = build(FieldKind.AF_TRANSVERSE, af, "transverse", af_coil=True)
    irm_variants = tuple(
        (name.upper(), build(FieldKind.IRM, pulse, name, af_coil=False))
        for name in ("axial", "transverse") if getattr(pulse, name + "_enabled")
    )
    if len(irm_variants) == 1:
        irm = irm_variants[0][1]
    else:
        # A shared channel cannot assume which enabled IRM coil was selected.
        irm = CoilGeometry(FieldKind.IRM, drive_max_v=positive(pulse.control_max_v),
                           source=pulse.calibration_source)
    bias = CoilGeometry(
        FieldKind.ARM_BIAS, field_max_mT=positive(arm.arm_bias_max_mT),
        drive_max_v=positive(arm.arm_voltage_max),
        calibration=_flag(bool(arm.arm_enabled and positive(arm.arm_voltage_per_mT))),
        source=arm.arm_calibration_source,
    )
    return (axial, transverse, irm, bias), irm_variants


def _stations(config, mechanical, lift_scale, changer, issues):
    motion, af, pulse = config.motion, config.af_demag, config.pulse_irm
    nominal = positive(motion.sample_height)
    load = None
    if changer.kind is not ChangerKind.UNKNOWN and nominal is not None and motion.sample_bottom != 0:
        load = sample_dropoff_position(motion.sample_bottom, motion.sample_height,
                                       use_xy_table=changer.kind is ChangerKind.TRAY) - nominal / 2
    entries = (
        (True, load, "motion"),
        (True, motion.zero_pos or None, "motion"),
        (True, motion.meas_pos or None, "motion"),
        (af.enabled, af.coil_position or None, af.calibration_source or "af_demag"),
        (af.enabled, af.coil_position or None, af.calibration_source or "af_demag"),
        (pulse.axial_enabled or pulse.transverse_enabled, pulse.coil_position or None,
         pulse.calibration_source or "pulse_irm"),
        (config.irm_arm.arm_enabled and af.enabled, af.coil_position or None, af.calibration_source or "af_demag"),
        (config.susceptibility.enabled, config.susceptibility.coil_position or None, "susceptibility"),
    )
    dimensions = {kind: (half_width, radius) for kind, half_width, radius in mechanical.station_dimensions}
    stations = []
    for kind, (enabled, raw, source) in zip(StationKind, entries):
        half_width, radius = dimensions.get(kind, (None, None))
        if kind is StationKind.SQUID:
            half_width = half_width or mechanical.pickup_half_width_cm
            radius = radius or mechanical.pickup_radius_cm
            if half_width is None or radius is None:
                issues.add(Issue.PICKUP_DIMENSIONS_UNKNOWN)
        center = finite(raw * lift_scale) if enabled and raw is not None and lift_scale is not None else None
        if enabled and raw is None:
            issues.add(Issue.STATION_POSITION_UNKNOWN)
        if enabled and (half_width is None or radius is None):
            issues.add(Issue.STATION_DIMENSIONS_UNKNOWN)
        # Keep the exact midpoint in cm; the secondary raw landmark uses whole counts.
        stations.append(Station(kind, enabled, center, math.floor(raw) if enabled and raw is not None else None,
                                half_width, radius,
                                _flag(center is not None), source))
    return tuple(stations), nominal


def geometry_from_config(config: AppConfig, *, revision: int) -> TwinGeometry:
    # The existing motor settings projection is Qt-free and performs no I/O.
    from rapidpy_common.motor_config import build_motor_controller_config

    issues: set[Issue] = set()
    mechanical, xy, pitch, velocity, acceleration = _profile(config.twin_display, issues)
    station = config.motor_station
    accepted = bool(station.calibration_source)
    try:
        controller = build_motor_controller_config(config)
    except (TypeError, ValueError, OverflowError):
        config_without_native_calibration = replace(config, motor_station=replace(station, calibration_source=""))
        controller = build_motor_controller_config(config_without_native_calibration)
        accepted = False
    changer = _changer(station, controller, accepted, xy, pitch, issues)

    lift_counts = positive(station.lift_counts_per_cm)
    lift_scale = finite(1 / lift_counts) if lift_counts is not None else None
    turn_scale = -360 / controller.turning_motor_full_rotation if accepted else None
    if accepted:
        velocity.setdefault("TURN", 360 / abs(controller.turning_motor_1rps))
    if lift_scale is None:
        issues.add(Issue.LIFT_SCALE_UNKNOWN)
    if turn_scale is None:
        issues.add(Issue.TURN_SCALE_UNKNOWN)
    depth = finite(station.lift_min_counts)
    floor = finite(station.lift_floor_counts)
    if depth is not None and floor is not None:
        depth = max(depth, floor)
    limits = (depth, 0.) if depth is not None and depth < 0 else None
    if limits is None:
        issues.add(Issue.TRAVEL_UNKNOWN)
    speeds = (controller.lift_speed_slow, controller.lift_speed_normal, controller.lift_speed_fast)
    x_scale, y_scale = (1 / xy[0], 1 / xy[1]) if xy and changer.home_raw is not None else (None, None)
    x_origin, y_origin = changer.home_raw or (0., 0.)
    chain_scale = finite(1 / changer.chain_counts_per_slot) if changer.chain_counts_per_slot else None

    axes = tuple(
        AxisGeometry(axis, unit, origin, scale, velocity.get(axis.name), acceleration.get(axis.name),
                     speed, accel, axis_limits, _flag(scale is not None), source)
        for axis, unit, (origin, scale, speed, accel, axis_limits, source) in zip(Axis, AXIS_UNITS, (
            (0., lift_scale, speeds[1], controller.lift_acceleration, limits, "motor_station"),
            (0., turn_scale, controller.turner_speed, None, None, "motor_station" if accepted else ""),
            (x_origin, x_scale, controller.changer_speed, None, None, "twin_display" if x_scale else ""),
            (y_origin, y_scale, controller.changer_speed, None, None, "twin_display" if y_scale else ""),
            (0., chain_scale, controller.changer_speed, None, None, "motor_station" if accepted else ""),
        ))
    )
    relevant = {Axis.LIFT, Axis.TURN}
    if changer.kind is ChangerKind.TRAY:
        relevant.update((Axis.X, Axis.Y))
    if changer.kind is ChangerKind.CHAIN:
        relevant.add(Axis.CHAIN)
    if any(axis.native_velocity_to_unit_s is None or axis.native_accel_to_unit_s2 is None
           for axis in axes if axis.axis in relevant):
        issues.add(Issue.NATIVE_RATES_UNKNOWN)

    stations, nominal = _stations(config, mechanical, lift_scale, changer, issues)
    coils, irm_coils = _coils(config)
    cal = config.calibration
    geometry = TwinGeometry(
        revision, "", axes, stations, coils, changer, mechanical, speeds,
        finite(nominal * lift_scale) if nominal is not None and lift_scale is not None else None,
        tuple(finite(value) for value in (cal.cal_x, cal.cal_y, cal.cal_z)), finite(cal.range_factor),
        positive(config.vacuum.warn_threshold), positive(config.vacuum.poll_interval),
        _flag(lift_scale is not None and limits is not None and all(
            st.center_z_cm is not None for st in stations if st.enabled)),
        tuple(sorted(issues, key=lambda issue: issue.name)), irm_coils,
    )
    payload = asdict(geometry)
    del payload["revision"], payload["settings_sha256"]
    # Provenance labels may contain the path to an imported station INI.
    def scrub(value):
        if isinstance(value, dict):
            return {key: scrub(item) for key, item in value.items() if key != "source"}
        if isinstance(value, tuple):
            return tuple(map(scrub, value))
        return value

    encoded = json.dumps(scrub(payload), sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    return replace(geometry, settings_sha256=sha256(encoded).hexdigest())
