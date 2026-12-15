"""Immutable values exchanged by the passive twin."""
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum


Vec3 = tuple[float, float, float]
Curve = tuple[tuple[float, float], ...]


class _Name(str, Enum):
    @staticmethod
    def _generate_next_value_(name, start, count, last_values):
        return name


Mode = _Name("Mode", "LIVE SIMULATED")
Provenance = _Name("Provenance", "LIVE SIMULATED NO_DATA")
ValueKind = _Name("ValueKind", "OBSERVED REQUESTED MODELLED")
CalibrationFlag = _Name("CalibrationFlag", "CALIBRATED UNCALIBRATED")
Axis = _Name("Axis", "LIFT TURN X Y CHAIN")
Unit = _Name("Unit", "CM DEG SLOT")
ChangerKind = _Name("ChangerKind", "TRAY CHAIN UNKNOWN")
StationKind = _Name("StationKind", "LOAD ZERO SQUID AF_AXIAL AF_TRANSVERSE IRM ARM SUSCEPTIBILITY")
MoveMode = _Name("MoveMode", "ABSOLUTE RELATIVE")
MotionPhase = _Name("MotionPhase", "UNKNOWN REQUESTED MOVING HALT_REQUESTED STOPPED FAULT")
FieldKind = _Name("FieldKind", "AF_AXIAL AF_TRANSVERSE IRM ARM_BIAS")
FieldPhase = _Name("FieldPhase", "REQUESTED UP HOLD DOWN CHARGE FIRE DISCHARGE RESET OFF FAULT UNKNOWN")
Severity = _Name("Severity", "INFO WARNING FAULT")
Source = _Name("Source", "MOTOR CHANGER VACUUM AF IRM ARM SQUID SUSCEPTIBILITY WORKFLOW DIAGNOSTIC IDLE CAPTURE SIMULATOR")
SquidEventKind = _Name("SquidEventKind", "LATCH RANGE RESET RECOVERY_STARTED RECOVERY_PASSED RECOVERY_FAILED DISCONTINUITY")
Channel = _Name("Channel", "LIFT TURN X Y CHAIN CHANGER VACUUM AF_AXIAL AF_TRANSVERSE IRM ARM_BIAS SQUID SUSCEPTIBILITY WORKFLOW GEOMETRY FEED")
AlarmCode = _Name("AlarmCode", "MOTION_LIMIT MOTION_FAULT MOTION_STALE REFERENCE_UNKNOWN GEOMETRY_UNCALIBRATED VACUUM_FAULT PRESSURE_HIGH FIELD_FAULT FIELD_OFF_UNVERIFIED SQUID_RECOVERY SQUID_DISCONTINUITY RUN_FAILED FEED_ERROR")
GeometryIssue = _Name("GeometryIssue", "LIFT_SCALE_UNKNOWN TRAVEL_UNKNOWN TURN_SCALE_UNKNOWN XY_SCALE_UNKNOWN CHAIN_REFERENCE_UNKNOWN CHAIN_PITCH_UNKNOWN STATION_POSITION_UNKNOWN STATION_DIMENSIONS_UNKNOWN PICKUP_DIMENSIONS_UNKNOWN NATIVE_RATES_UNKNOWN PROFILE_INVALID")

AXIS_UNITS = (Unit.CM, Unit.DEG, Unit.CM, Unit.CM, Unit.SLOT)


@dataclass(frozen=True, slots=True)
class Stamp:
    epoch: int
    source: Source
    source_session: str
    sequence: int
    t_s: float
    provenance: Provenance
    kind: ValueKind


@dataclass(frozen=True, slots=True)
class AxisGeometry:
    axis: Axis
    unit: Unit
    raw_at_zero: float = 0.
    unit_per_count: float | None = None
    native_velocity_to_unit_s: float | None = None
    native_accel_to_unit_s2: float | None = None
    default_speed_native: int | None = None
    default_accel_native: int | None = None
    limits_raw: tuple[float, float] | None = None
    calibration: CalibrationFlag = CalibrationFlag.UNCALIBRATED
    source: str = ""


@dataclass(frozen=True, slots=True)
class Station:
    kind: StationKind
    enabled: bool
    center_z_cm: float | None = None
    center_raw: int | None = None
    half_width_cm: float | None = None
    radius_cm: float | None = None
    calibration: CalibrationFlag = CalibrationFlag.UNCALIBRATED
    source: str = ""


@dataclass(frozen=True, slots=True)
class CoilGeometry:
    kind: FieldKind
    field_min_mT: float | None = None
    field_max_mT: float | None = None
    drive_max_v: float | None = None
    monitor_max_v: float | None = None
    frequency_hz: float | None = None
    knots: Curve = ()
    calibration: CalibrationFlag = CalibrationFlag.UNCALIBRATED
    source: str = ""


@dataclass(frozen=True, slots=True)
class TraySlot:
    number: int
    logical_xy: tuple[float, float] | None = None
    raw_xy: tuple[int, int] | None = None
    xy_cm: tuple[float, float] | None = None


@dataclass(frozen=True, slots=True)
class ChangerGeometry:
    kind: ChangerKind
    slots: tuple[TraySlot, ...] = ()
    home_raw: tuple[int, int] | None = None
    load_slot: int | None = None
    pitch_cm: float | None = None
    chain_counts_per_slot: float | None = None
    source: str = ""
    slot_bounds: tuple[int, int] | None = None
    chain_alignment_offset: float = 0.
    default_tray_layout: bool = False


@dataclass(frozen=True, slots=True)
class MechanicalProfile:
    profile_id: str = ""
    tube_inner_radius_cm: float | None = None
    rod_radius_cm: float | None = None
    shield_radius_cm: float | None = None
    dewar_radius_cm: float | None = None
    pickup_radius_cm: float | None = None
    pickup_half_width_cm: float | None = None
    fixture_length_cm: float | None = None
    irm_pulse_width_s: float | None = None
    station_dimensions: tuple[tuple[StationKind, float, float], ...] = ()
    source: str = ""


@dataclass(frozen=True, slots=True)
class TwinGeometry:
    revision: int
    settings_sha256: str
    axes: tuple[AxisGeometry, ...]
    stations: tuple[Station, ...]
    coils: tuple[CoilGeometry, ...]
    changer: ChangerGeometry
    mechanical: MechanicalProfile
    lift_speed_native: tuple[int, int, int]
    lift_sample_height_cm: float | None
    squid_gain: tuple[float | None, float | None, float | None]
    range_factor: float | None
    vacuum_warn_mtorr: float | None
    vacuum_poll_s: float | None
    calibration: CalibrationFlag
    issues: tuple[GeometryIssue, ...]
    # IRM has one wire channel, but individual coils may have different curves.
    irm_coils: tuple[tuple[str, CoilGeometry], ...] = ()


@dataclass(frozen=True, slots=True)
class AxisSample:
    stamp: Stamp
    axis: Axis
    position_raw: float
    phase: MotionPhase = MotionPhase.UNKNOWN
    velocity_raw: float | None = None
    position_error_raw: int | None = None
    torque_raw: int | None = None
    limit_hit: bool | None = None
    homed: bool | None = None
    operation_id: str | None = None
    detail: str = ""


@dataclass(frozen=True, slots=True)
class MoveIntent:
    stamp: Stamp
    axis: Axis
    operation_id: str
    start_raw: float | None = None
    target_raw: float | None = None
    command_raw: float | None = None
    move_mode: MoveMode | None = None
    phase: MotionPhase = MotionPhase.REQUESTED
    velocity_native: int | None = None
    acceleration_native: int | None = None
    simulated_duration_s: float | None = None


@dataclass(frozen=True, slots=True)
class AxisTrack:
    axis: Axis
    previous: AxisSample | None = None
    last: AxisSample | None = None
    intent: MoveIntent | None = None


@dataclass(frozen=True, slots=True)
class AxisView:
    axis: Axis
    position: float | None
    target: float | None
    speed: float | None
    direction: int
    last_readback_raw: float | None
    unit: Unit
    age_s: float | None
    stale: bool
    phase: MotionPhase
    provenance: Provenance
    kind: ValueKind | None


@dataclass(frozen=True, slots=True)
class ChangerReading:
    stamp: Stamp
    requested_slot: int | None = None
    observed_slot: int | None = None
    original_slot: int | None = None
    specimen_held: bool | None = None
    reference_verified: bool | None = None
    transfer_phase: str = ""


@dataclass(frozen=True, slots=True)
class VacuumReading:
    stamp: Stamp
    connected: bool | None = None
    pump_on: bool | None = None
    valve_connected: bool | None = None
    pressure_mtorr: float | None = None
    fault: bool = False
    detail: str = ""
    pressure_telemetry_available: bool | None = None


@dataclass(frozen=True, slots=True)
class Ramp:
    frequency_hz: float
    up_v_s: float
    down_v_s: float
    hold_s: float
    drive_peak_v: float
    monitor_target_v: float | None = None
    monitor_peak_v: float | None = None
    drive_actual_peak_v: float | None = None
    io_rate_hz: float | None = None
    mode: int = 0
    hold_periods: int = 0
    down_periods: int = 0
    monitor_ceiling_v: float | None = None
    monitor_readback_v: float | None = None


@dataclass(frozen=True, slots=True)
class FieldReading:
    stamp: Stamp
    kind: FieldKind
    phase: FieldPhase
    operation_id: str
    sample_id: str | None = None
    target_mT: float | None = None
    ramp: Ramp | None = None
    t_started_s: float | None = None
    capacitor_v: float | None = None
    bias_mT: float | None = None
    temperature_c: tuple[float, ...] = ()
    output_off_verified: bool | None = None
    at_load: bool = False
    ok: bool | None = None
    detail: str = ""
    timeout_s: float | None = None
    coil: str | None = None
    bias_axis: str | None = None
    relays_off_verified: bool | None = None
    dac_zero_verified: bool | None = None


@dataclass(frozen=True, slots=True)
class FieldView:
    kind: FieldKind
    phase: FieldPhase
    provenance: Provenance
    age_s: float | None
    requested_mT: float | None
    envelope_mT: float | None
    specimen_envelope_mT: float | None
    trace_mT: Curve
    plot_max_points: int
    stale: bool
    model_basis: str
    trace_normalized: Curve = ()
    bias_mT: float | None = None
    trace_time_normalized: bool = False
    specimen_trace_mT: Curve = ()
    normalized_envelope: float | None = None


@dataclass(frozen=True, slots=True)
class SquidReading:
    stamp: Stamp
    latch_id: str | None = None
    role: str = ""
    range_label: str | None = None
    counts: Vec3 | None = None
    dvm_v: Vec3 | None = None
    moment_emu: Vec3 | None = None
    range_values: Vec3 | None = None
    lift_raw: int | None = None
    angle_deg: float | None = None
    axis: str | None = None
    raw_xyz: Vec3 | None = None
    axis_count: float | None = None
    axis_dvm_v: float | None = None
    axis_range: float | None = None


@dataclass(frozen=True, slots=True)
class SquidEvent:
    stamp: Stamp
    kind: SquidEventKind
    axis: str | None = None
    latch_id: str | None = None
    range_label: str | None = None
    detail: str = ""


@dataclass(frozen=True, slots=True)
class PickupPoint:
    z_cm: float
    t_s: float
    moment_emu: Vec3
    kind: ValueKind
    provenance: Provenance


@dataclass(frozen=True, slots=True)
class CaptureReading:
    stamp: Stamp
    points: tuple[PickupPoint, ...] = ()


@dataclass(frozen=True, slots=True)
class SusceptibilityReading:
    stamp: Stamp
    phase: str = ""
    record_id: str | None = None
    scaled_raw: float | None = None
    corrected_cgs: float | None = None
    reported_units: str | None = None
    ok: bool | None = None
    detail: str = ""


@dataclass(frozen=True, slots=True)
class WorkflowReading:
    stamp: Stamp
    run_id: str | None = None
    sample_id: str | None = None
    step_index: int | None = None
    step_count: int | None = None
    label: str | None = None
    phase: str = ""
    confirmed: bool = False
    queue_index: int | None = None
    queue_count: int | None = None
    cup: int | None = None
    sample_height_counts: int | None = None
    detail: str = ""


@dataclass(frozen=True, slots=True)
class Alarm:
    severity: Severity
    code: AlarmCode
    channel: Channel
    message: str
    t_s: float


@dataclass(frozen=True, slots=True)
class TwinSnapshot:
    epoch: int
    revision: int
    mode: Mode
    geometry: TwinGeometry
    axes: tuple[AxisTrack, ...]
    changer: ChangerReading | None = None
    vacuum: VacuumReading | None = None
    fields: tuple[FieldReading, ...] = ()
    squid: SquidReading | None = None
    squid_events: tuple[SquidEvent, ...] = ()
    pickup_observed: tuple[PickupPoint, ...] = ()
    susceptibility: SusceptibilityReading | None = None
    workflow: WorkflowReading | None = None
    feed_errors: int = 0
    squid_raw: SquidReading | None = None


@dataclass(frozen=True, slots=True)
class TwinView:
    snapshot: TwinSnapshot
    axes: tuple[AxisView, ...]
    fields: tuple[FieldView, ...]
    pickup_modelled: tuple[PickupPoint, ...]
    alarms: tuple[Alarm, ...]
    ages_s: tuple[tuple[Channel, float | None], ...]
    stale_channels: tuple[Channel, ...]
    animating: bool
    specimen_z_cm: float | None = None
    pickup_normalized: bool = False


TwinObservation = (AxisSample | MoveIntent | ChangerReading | VacuumReading | FieldReading
                   | SquidReading | SquidEvent | CaptureReading | SusceptibilityReading | WorkflowReading)
