"""Read-side mapping for existing simulated transitions and capture samples."""
from __future__ import annotations

from math import isfinite

from .model import Axis, AxisSample, MotionPhase, MoveIntent, MoveMode, SquidReading, Stamp, TwinView, Vec3


def simulated_move(stamp: Stamp, axis: Axis, *, operation_id: str, start_raw: float | None,
                   target_raw: float, duration_s: float | None = None,
                   velocity_native: int | None = None, acceleration_native: int | None = None) -> MoveIntent:
    """Describe a simulator move accepted by its existing owner."""
    return MoveIntent(
        stamp, axis, operation_id, start_raw=start_raw, target_raw=target_raw,
        command_raw=target_raw, move_mode=MoveMode.ABSOLUTE, velocity_native=velocity_native,
        acceleration_native=acceleration_native, simulated_duration_s=duration_s,
    )


def simulated_endpoint(stamp: Stamp, axis: Axis, *, operation_id: str, position_raw: float,
                       stopped: bool) -> AxisSample:
    """Use a simulator endpoint only after the owner reports it."""
    phase = MotionPhase.STOPPED if stopped else MotionPhase.MOVING
    return AxisSample(stamp, axis, position_raw, phase, operation_id=operation_id)


def simulated_squid(stamp: Stamp, *, role: str, moment_emu: Vec3,
                    gain: tuple[float | None, ...], range_factor: float | None) -> SquidReading:
    """Apply the same inverse voltage conversion as the baseline monitor."""
    scales = tuple(component * range_factor for component in gain) if (
        range_factor is not None and all(component is not None for component in gain)) else ()
    volts = tuple(-value / scale for value, scale in zip(moment_emu, scales)) if (
        scales and all(isfinite(scale) and scale != 0 for scale in scales)) else None
    return SquidReading(stamp, role=role, dvm_v=volts, moment_emu=moment_emu)


def make_twin_view(case: str = "live", *, now_s: float = 10.0) -> TwinView:
    """Supply deterministic snapshots and views to FRONTEND without a device path."""
    from dataclasses import asdict, replace

    from rapidpy_common.config import AppConfig
    from rapidpy_common.hardware import MotorControllerConfig
    from rapidpy_common.sample_tray import tray_logical_position

    from .geometry import geometry_from_config
    from .model import (
        ChangerReading, FieldKind, FieldPhase, FieldReading, Mode, Provenance, Ramp, Source,
        StationKind, ValueKind, VacuumReading, WorkflowReading,
    )
    from .physics import render_state
    from .store import TwinStore

    if case not in {"live", "simulated", "simulated_stale", "no_data", "stale", "uncalibrated"}:
        raise ValueError(f"Unknown twin fixture {case!r}")
    config = AppConfig()
    station, motion, profile = config.motor_station, config.motion, config.twin_display
    station.use_xy_table = True
    station.hole_slot = 46
    station.xy_home = [0, 0]
    station.xy_positions = {
        str(number): [round(100 * coord) for coord in tray_logical_position(number)]
        for number in range(1, 101)
    }
    motion.sample_bottom, motion.sample_top = -540, -440
    motion.zero_pos, motion.meas_pos = -1000, -3000
    config.af_demag.enabled = True
    config.af_demag.coil_position = -2000
    config.af_demag.axial_calibrated = True
    config.af_demag.axial_calibration = [[1., 5.], [2., 12.]]
    config.af_demag.transverse_calibrated = True
    config.af_demag.transverse_calibration = [[1., 3.], [2., 7.]]
    config.pulse_irm.axial_enabled = True
    config.pulse_irm.coil_position = -2200
    config.irm_arm.arm_enabled = True
    config.susceptibility.enabled = True
    config.susceptibility.coil_position = -1500
    if case not in {"uncalibrated", "simulated_stale"}:
        station.calibration_source = "Fixture survey"
        station.controller = asdict(MotorControllerConfig())
        station.lift_counts_per_cm = 100
        station.lift_min_counts = -3500
        profile.profile_id = "Fixture survey"
        profile.mechanical = {"tube_inner_radius_cm": .6, "rod_radius_cm": .3, "shield_radius_cm": 6.,
                              "dewar_radius_cm": 4., "pickup_radius_cm": 1., "pickup_half_width_cm": 3.,
                              "fixture_length_cm": 35.}
        profile.station_dimensions = {kind.name: [1., 2.] for kind in StationKind if kind is not StationKind.SQUID}
        profile.xy_counts_per_cm = [100, 100]
        profile.changer_pitch_cm = 1.
        profile.velocity_per_native = dict.fromkeys(("LIFT", "TURN", "X", "Y"), .001)
        profile.acceleration_per_native = dict.fromkeys(("LIFT", "TURN", "X", "Y"), .001)

    mode = Mode.SIMULATED if case in {"simulated", "simulated_stale"} else Mode.LIVE
    provenance = Provenance[mode.name]
    store = TwinStore(geometry_from_config(config, revision=1), mode)
    if case == "no_data":
        return render_state(replace(store.snapshot(), revision=1), now_s=now_s)
    timestamp = now_s - (5. if case in {"stale", "simulated_stale"} else .25)
    operation_id = "1:fixture:1"

    def stamp(sequence, *, kind=ValueKind.OBSERVED):
        return Stamp(1, Source.SIMULATOR if mode is Mode.SIMULATED else Source.DIAGNOSTIC,
                     "fixture", sequence, timestamp, provenance, kind)

    events = (
        MoveIntent(stamp(1, kind=ValueKind.REQUESTED), Axis.LIFT, operation_id, -2000, -3000,
                   -3000, MoveMode.ABSOLUTE),
        AxisSample(stamp(2), Axis.LIFT, -2000, MotionPhase.MOVING, operation_id=operation_id),
        AxisSample(stamp(3), Axis.TURN, 43200, MotionPhase.STOPPED),
        ChangerReading(stamp(4), requested_slot=46, observed_slot=46, original_slot=46,
                       specimen_held=True, reference_verified=True, transfer_phase="loaded"),
        VacuumReading(stamp(5), connected=True, pump_on=True, valve_connected=True, pressure_mtorr=5.),
        FieldReading(stamp(6), FieldKind.AF_AXIAL, FieldPhase.UP, operation_id, target_mT=5.,
                     ramp=Ramp(8., 8., 8., 1., 1., 1., mode=2, hold_periods=8, down_periods=1),
                     t_started_s=timestamp),
        SquidReading(stamp(7), moment_emu=(1e-6, -2e-6, 3e-6), angle_deg=90.),
        WorkflowReading(stamp(8), sample_id="Specimen A", step_index=1, step_count=4,
                        label="AF 5 mT", phase="treating", confirmed=True, cup=46),
    )
    for observation in events:
        store.publish(observation)
    return render_state(replace(store.snapshot(), revision=1), now_s=now_s)
