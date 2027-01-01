"""
config.py — Application configuration for RAPID v4.

``AppConfig`` is a dataclass tree that mirrors all settings in the
Settings panel.  It serialises to / deserialises from a single JSON
file so every user preference survives across restarts.

Default path: ``~/.rapid/config.json``  (overridable via env var
``RAPID_CONFIG``).

Usage::

    from rapidpy_common.config import AppConfig

    cfg = AppConfig.load()        # load or create defaults
    cfg.general.operator = "JSmith"
    cfg.save()                    # write back to JSON
"""
from __future__ import annotations

import dataclasses
import json
import math
import os
import re
import tempfile
from dataclasses import dataclass, field, asdict
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

from rapidpy_common.af_relay_settings import AXIAL_RELAY_MASK, TRANSVERSE_RELAY_MASK, station_relay_masks
from rapidpy_common.relay_wiring import load_relay_wiring, preserve_relay_migration
from rapidpy_common.holder_model import (DEFAULT_DRIFT_FACTOR, DEFAULT_SIGMA_FACTOR,
                                     DEFAULT_WARNING_FRACTION, HOLDER_MODELS)


CONFIG_BACKUP_SCHEMA = "rapidpy.config.backup.v1"


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    """Durably publish JSON without exposing a partially written config."""

    path.parent.mkdir(parents=True, exist_ok=True)
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="\n",
            prefix=f".{path.name}.",
            suffix=".tmp",
            dir=path.parent,
            delete=False,
        ) as handle:
            temporary = Path(handle.name)
            json.dump(payload, handle, indent=2, ensure_ascii=False, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    except Exception:
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass
        raise


# ─────────────────────────────────────────────────────────────────────────────
# Sub-configs (one per settings tab)
# ─────────────────────────────────────────────────────────────────────────────

@dataclass
class GeneralConfig:
    data_dir:     str  = ""
    sample_dir:   str  = ""
    backup_dir:   str  = ""
    operator:     str  = ""
    operator_email: str = ""  # VB6 LoginEmail: receives this session's notices
    lab_name:     str  = "Paleomagnetism Laboratory"
    instrument_name: str = ""  # VB6 MailFromName: the name in the sample and .rmg files
    nocomm:       bool = False
    auto_save:    bool = True


#: VB6 ``frmSQUID.Connect`` hardcodes ``MSCommSquid.Settings = "1200,N,8,1"``.
VB6_SQUID_BAUD = 1200
SQUID_RANGE_LABELS = ("1×", "10×", "100×", "1000×")


def normalize_squid_range_label(label: object) -> str:
    """Return the canonical range wording, repairing damaged encodings.

    Older config files stored ``"1×"`` through a lossy encoding (``"1\ufffd"``
    or ``"1Ã—"``).  The leading digits still identify the 2G control rate.
    """

    text = str(label or "").strip()
    if "flux" in text.lower():
        return text
    digits = "".join(ch for ch in text if ch.isdigit())
    for canonical in reversed(SQUID_RANGE_LABELS):  # longest prefix first
        if digits.startswith(canonical[:-1]):
            return canonical
    return SQUID_RANGE_LABELS[0]


@dataclass
class SquidConfig:
    # Defaults follow the VB6 station: COMPortSquids=1, 1200,N,8,1 (hardcoded in
    # frmSQUID), ReadDelay=1 s, and one bracketed block per position (AvgSteps=1).
    port:             str   = "COM1"
    baud:             int   = VB6_SQUID_BAUD
    range_label:      str   = "1×"
    samples_per_pos:  int   = 1
    settle_time:      float = 1.0
    # Continuous read rate (live stream and motion capture).  The latch holds
    # default to the VB6 LatchCount/LatchData pauses; bracketed static reads
    # always keep the VB6 values regardless of these settings.
    stream_interval_ms:         int  = 500
    stream_axes:                str  = "XYZ"
    stream_counts_every:        int  = 1
    stream_latch_count_hold_ms: int  = 100
    stream_latch_data_hold_ms:  int  = 120
    # Opt-in continuous capture while the specimen descends, turns and ascends.
    motion_capture_enabled:     bool = False
    motion_capture_descent:     bool = True
    motion_capture_turns:       bool = True
    motion_capture_ascent:      bool = True
    motion_capture_dir:         str  = ""
    holder_model: str = "moment"
    holder_drift_factor: float = DEFAULT_DRIFT_FACTOR
    holder_sigma_factor: float = DEFAULT_SIGMA_FACTOR
    holder_warning_fraction: float = DEFAULT_WARNING_FRACTION

    def __post_init__(self) -> None:
        self.range_label = normalize_squid_range_label(self.range_label)
        # Includes the previous "physical" setting.
        if self.holder_model not in HOLDER_MODELS:
            self.holder_model = "moment"
        for key, default in (("holder_drift_factor", DEFAULT_DRIFT_FACTOR),
                             ("holder_sigma_factor", DEFAULT_SIGMA_FACTOR),
                             ("holder_warning_fraction", DEFAULT_WARNING_FRACTION)):
            value = getattr(self, key)
            if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
                setattr(self, key, default)

    def holder_fit_options(self) -> dict:
        return dict(holder_model=self.holder_model, drift_factor=self.holder_drift_factor,
                    sigma_factor=self.holder_sigma_factor, warning_fraction=self.holder_warning_fraction)


DEFAULT_CSD_LIMIT_DEG = 8.0  # VB6 RemeasureCSDThreshold


def valid_csd_limit(value: Any) -> bool:
    return type(value) in (int, float) and math.isfinite(value) and 0 < value <= 180


@dataclass
class MeasurementChecksConfig:
    """Limits the operator sets for accepted results.

    Kept apart from ``SquidConfig``: a queue stops if those instrument settings change while
    it runs, but a new limit should just apply from the next specimen.
    """

    csd_limit_deg: float = DEFAULT_CSD_LIMIT_DEG

    def __post_init__(self) -> None:
        if not valid_csd_limit(self.csd_limit_deg):
            self.csd_limit_deg = DEFAULT_CSD_LIMIT_DEG


@dataclass
class IrmArmConfig:
    irm_max_field:  float = 1000.0   # mT
    irm_axis:       str   = "Z (up-axis)"
    irm_ramp:       str   = "Slow (60 s)"
    irm_steps:      int   = 10
    arm_peak_af:    float = 100.0    # mT
    arm_bias:       float = 0.05     # mT
    arm_enabled: bool = False
    arm_bias_max_mT: float = 0.0
    arm_voltage_per_mT: float = 0.0
    arm_voltage_max: float = 0.0
    arm_board: int = -1
    arm_dac_channel: int = -1
    arm_gate_bit: int = -1
    arm_digital_port: int = 1  # MCC AUXPORT
    arm_voltage_range: int = 100  # MCC UNI10VOLTS
    arm_calibration_source: str = ""
    irm_voltage_slope: float = 0.01  # V / mT
    irm_voltage_intercept: float = 0.0  # V
    irm_max_voltage: float = 10.0  # V


@dataclass
class PulseIrmConfig:
    system: str = ""
    calibration_source: str = ""
    axial_enabled: bool = False
    transverse_enabled: bool = False
    backfield_enabled: bool = False
    coil_position: int = 0
    axial_calibrated: bool = False
    transverse_calibrated: bool = False
    axial_calibration: list[list[float]] = field(default_factory=list)  # capacitor V, mT
    transverse_calibration: list[list[float]] = field(default_factory=list)
    axial_min_mT: float = 0
    axial_max_mT: float = 0
    transverse_min_mT: float = 0
    transverse_max_mT: float = 0
    axial_capacitor_max_v: float = 0
    transverse_capacitor_max_v: float = 0
    control_v_per_capacitor_v: float = 0
    feedback_v_per_capacitor_v: float = 0
    control_max_v: float = 0
    asc_boost_at_min: float = 1.5
    asc_boost_at_max: float = 1.13
    trim_on_high: bool = False
    board: int = -1
    dac_channel: int = -1
    capacitor_adc_channel: int = -1
    voltage_range: int = 100
    digital_port: int = 1
    fire_bit: int = -1
    trim_bit: int = -1
    relay_board: int = -1
    irm_relay_bit: int = -1
    axial_relay_mask: int = AXIAL_RELAY_MASK
    transverse_relay_mask: int = TRANSVERSE_RELAY_MASK
    charge_timeout_s: float = 90
    discharge_timeout_s: float = 30
    discharged_max_v: float = 10  # legacy zero-field charge threshold
    poll_s: float = .1
    temperature_channels: list[int] = field(default_factory=list)
    temperature_slope: float = 0
    temperature_offset: float = 0
    temperature_hot_c: float = 0


@dataclass
class AfDemagConfig:
    board:        int   = 0
    peak:         float = 180.0   # mT
    ramp_speed:   str   = "Medium (8 Hz)"
    settle:       float = 1.5     # s
    tumble:       bool  = False
    tumble_pause: float = 0.5     # s
    enabled: bool = False
    system: str = "ADWIN"
    coil_position: int = 0
    calibration_source: str = ""
    axial_calibration: list[list[float]] = field(default_factory=list)  # monitor V, field mT
    transverse_calibration: list[list[float]] = field(default_factory=list)
    axial_drive_calibration: list[list[float]] = field(default_factory=list)  # DAC V, monitor V, 908A mT
    transverse_drive_calibration: list[list[float]] = field(default_factory=list)
    axial_drive_calibration_by_hz: dict[str, list[list[float]]] = field(default_factory=dict)
    transverse_drive_calibration_by_hz: dict[str, list[list[float]]] = field(default_factory=dict)
    guard_enabled: bool = True
    guard_drive_margin: float = 1.0
    guard_settle_s: float = .1
    guard_tolerance: float | None = None
    axial_calibrated: bool = False
    transverse_calibrated: bool = False
    axial_min_mT: float = 0.0
    axial_max_mT: float = 0.0
    transverse_min_mT: float = 0.0
    transverse_max_mT: float = 0.0
    axial_frequency_hz: float = 0.0
    transverse_frequency_hz: float = 0.0
    axial_ramp_max_v: float = 0.0
    transverse_ramp_max_v: float = 0.0
    axial_monitor_max_v: float = 0.0
    transverse_monitor_max_v: float = 0.0
    axial_ramp_up_vps: float = 0.0
    transverse_ramp_up_vps: float = 0.0
    ramp_up_min_ms: float = 0.0
    ramp_up_max_ms: float = 0.0
    ramp_down_min_periods: int = 0
    ramp_down_max_periods: int = 0
    ramp_down_periods_per_v: float = 0.0
    hold_peak_periods: int = 0
    io_rate_hz: float = 0.0
    axial_relay_mask: int = AXIAL_RELAY_MASK
    transverse_relay_mask: int = TRANSVERSE_RELAY_MASK
    bin_folder: str = ""
    boot_file: str = ""
    process_file: str = ""
    ramp_dac_chan: int = 1
    monitor_adc_chan: int = 1
    enable_analysis: bool = False
    temperature_inputs: list[list[int]] = field(default_factory=list)  # MCC board, channel, range
    temperature_slope: float = 58.86
    temperature_offset: float = 289.6
    temperature_hot: float = 40.0
    temperature_max_wait_s: float = 1800.0  # RapidPy limit; VB6 waited indefinitely
    cooler_enabled: bool = False
    cooler_output: list[int] = field(default_factory=list)  # MCC board, port, bit
    axial_hardware_field_cap_mT: float | None = None
    transverse_hardware_field_cap_mT: float | None = None
    axial_calibration_record_id: str | None = None
    transverse_calibration_record_id: str | None = None
    calibration_cool_min_s: float = 5.0
    calibration_cool_max_s: float = 30.0
    calibration_capture_sha256: str = ""  # Qualified mode-2 ADC capture process binary.

    def hardware_field_cap(self, coil: str) -> float:
        explicit = getattr(self, f"{coil}_hardware_field_cap_mT")
        cap = getattr(self, f"{coil}_max_mT") if explicit is None else explicit
        if (type(cap) not in (float, int) or not math.isfinite(cap) or cap < 0
                or (explicit is not None and cap == 0)):
            raise ValueError(f"Invalid {coil} AF hardware field cap.")
        return float(cap)

    def calibration_cooling(self) -> tuple[float, float]:
        low, high = self.calibration_cool_min_s, self.calibration_cool_max_s
        if (any(type(v) not in (int, float) or not math.isfinite(v) for v in (low, high))
                or not 5 <= low <= high <= 300):
            raise ValueError("AF cooling pauses must satisfy 5 <= minimum <= maximum <= 300 seconds.")
        return float(low), float(high)


@dataclass
class VacuumConfig:
    port:            str   = "COM1"
    baud:            int   = 9600
    target_pressure: float = 5.0    # mTorr
    warn_threshold:  float = 20.0   # mTorr
    auto_pump:       bool  = False
    poll_interval:   float = 2.0    # s
    dropoff_delay_s:  float = 1.0    # VB6 DropoffVacuumDelay
    enabled: bool = True
    mcc_outputs: dict[str, list[int]] = field(default_factory=dict)
    output_only_approved: bool = False
    output_only_approver: str = ""
    output_only_date: str = ""

    def output_only_approval(self):
        from datetime import date
        if (self.output_only_approved is not True or not isinstance(self.output_only_approver, str)
                or not self.output_only_approver.strip() or self.output_only_approver.strip().startswith('<')
                or not isinstance(self.output_only_date, str)
                or not isinstance(self.mcc_outputs, dict) or set(self.mcc_outputs) != {'pump', 'valve'}):
            return None
        try:
            approved = date.fromisoformat(self.output_only_date)
        except ValueError:
            return None
        if approved.isoformat() != self.output_only_date or approved > date.today():
            return None
        return dict(approver=self.output_only_approver.strip(), date=self.output_only_date)


@dataclass
class SusceptibilityConfig:
    """Bartington bridge settings mapped from the legacy RAPID INI."""

    enabled:           bool  = False
    port:              str   = ""
    baud:              int   = 1200
    parity:            str   = "N"
    bytesize:          int   = 8
    stopbits:          float = 2.0
    response_timeout:  float = 35.0
    scale_factor:      float = 1.0
    moment_factor_cgs: float = 1.0e-5
    coil_position:     int   = 0


@dataclass
class DataFilesConfig:
    format:       str  = "CSV (comma-separated)"
    naming:       str  = "SampleName_Date"
    decimals:     int  = 6
    auto_save:    bool = True
    auto_append:  bool = False
    backup:       bool = True
    write_header: bool = True
    write_meta:   bool = True


@dataclass
class MotorStationConfig:
    """Native Quicksilver calibration and per-axis serial wiring from the station."""

    calibration_source: str = ""
    ports: dict[str, str] = field(default_factory=dict)
    baud: int = 57600  # VB6 frmDCMotors: 57600,N,8,2
    addresses: dict[str, int] = field(default_factory=dict)
    controller: dict[str, float] = field(default_factory=dict)
    hole_slot: int = 0
    use_xy_table: bool | None = None
    xy_positions: dict[str, list[int]] = field(default_factory=dict)
    xy_home: list[int] = field(default_factory=list)
    lift_counts_per_cm: float | None = None  # legacy UpDownMotor1cm, used for exported specimen height
    lift_min_counts: int | None = None    # MinUpDownPos, deepest reproducible carriage position
    lift_floor_counts: int | None = None  # FloorPos, first obstruction under the lift

    def motor_axis_keys(self):
        keys = ('changer_x', 'turning', 'updown')
        return keys if self.use_xy_table is False else (*keys, 'changer_y')

    def routing_matches(self, axes):
        ignored = {'changer_y'} if self.use_xy_table is False else set()
        return (
            set(axes) == set(self.motor_axis_keys())
            and {key: port for key, port in self.ports.items() if key not in ignored}
            == {key: axis.port for key, axis in axes.items()}
            and {key: address for key, address in self.addresses.items() if key not in ignored}
            == {key: axis.address for key, axis in axes.items()}
        )


@dataclass
class ChangerConfig:
    port:         str   = "COM3"
    baud:         int   = 9600
    speed_xy:     float = 20.0   # %
    speed_z:      float = 15.0   # %
    home_x:       float = 0.0    # mm
    home_y:       float = 0.0    # mm
    home_z:       float = 0.0    # mm
    soft_limits:  bool  = True
    limit_stop:   bool  = True


@dataclass
class MotionPositionsConfig:
    """Lift positions used by the bracketed SQUID measurement block.

    These map directly onto the legacy ``[SteppingMotor]`` INI keys. VB6
    measures at ``ZeroPos + SampleHeight / 2`` and ``MeasPos + SampleHeight / 2``
    where ``SampleHeight = SampleTop - SampleBottom``.

    They default to ``0`` (unconfigured) on purpose: RapidPy must not invent
    lift positions for a physical instrument. Until an operator imports the
    legacy INI or enters real values, hardware-mode preflight blocks.
    """

    zero_pos:      int = 0    # motor steps
    meas_pos:      int = 0    # motor steps
    sample_top:    int = 0    # motor steps
    sample_bottom: int = 0    # motor steps
    sample_bottom_source: dict[str, Any] = field(default_factory=dict)
    meas_pos_source: dict[str, Any] = field(default_factory=dict)      # the height survey MeasPos came from

    @property
    def sample_height(self) -> int:
        """VB6 ``SampleHeight = SampleTop - SampleBottom``."""
        return int(self.sample_top) - int(self.sample_bottom)

    def zero_position(self) -> int:
        """VB6 ``Int(ZeroPos + SampleHeight / 2)``."""
        import math
        return math.floor(self.zero_pos + self.sample_height / 2)

    def measurement_position(self) -> int:
        """VB6 ``Int(MeasPos + SampleHeight / 2)``."""
        import math
        return math.floor(self.meas_pos + self.sample_height / 2)

    @property
    def configured(self) -> bool:
        """True only when both lift positions are set and distinct."""
        return (
            int(self.zero_pos) != 0
            and int(self.meas_pos) != 0
            and self.zero_position() != self.measurement_position()
        )

    def unconfigured_reason(self) -> str:
        if int(self.zero_pos) == 0 or int(self.meas_pos) == 0:
            return (
                "Zero/measurement lift positions are not configured. Import the "
                "legacy INI ([SteppingMotor] ZeroPos/MeasPos/SampleTop/SampleBottom) "
                "or enter the measured positions before running on hardware."
            )
        if self.zero_position() == self.measurement_position():
            return "Zero and measurement lift positions are identical."
        return ""


@dataclass
class CalibrationConfig:
    cal_rod_moment: float = 1.234e-5   # A·m²
    cal_date_iso:   str   = ""         # ISO date string, e.g. "2026-05-12"
    cal_x:          float = 1.0
    cal_y:          float = 1.0
    cal_z:          float = 1.0
    range_factor:   float = 1.0e-5
    bg_x:           float = 0.0
    bg_y:           float = 0.0
    bg_z:           float = 0.0
    bg_subtract:    bool  = False

    def cal_date(self) -> date | None:
        try:
            return date.fromisoformat(self.cal_date_iso) if self.cal_date_iso else None
        except ValueError:
            return None


@dataclass
class SequenceTimesConfig:
    """Per-step-type time estimates in seconds (used by RuntimeEstimator)."""
    NRM:     int = 120
    AF:      int = 180
    TT:      int = 600
    TH:      int = 600
    IRM:     int = 300
    ARM:     int = 240
    RRM:     int = 200
    PTRM:    int = 600
    ZF:      int = 120
    IF:      int = 120
    default: int = 120   # fallback for unknown types

    def as_estimator_dict(self) -> dict[str, int]:
        """Convert to the dict format expected by RuntimeEstimator."""
        return {
            "NRM":     self.NRM,
            "AF":      self.AF,
            "AFMAX":   self.AF,
            "AFZ":     self.AF,
            "TT":      self.TT,
            "TH":      self.TH,
            "TEMP":    self.TT,
            "IRM":     self.IRM,
            "ARM":     self.ARM,
            "RRM":     self.RRM,
            "PTRM":    self.PTRM,
            "ZF":      self.ZF,
            "IF":      self.IF,
            "_default": self.default,
        }


# ─────────────────────────────────────────────────────────────────────────────
# Root config
# ─────────────────────────────────────────────────────────────────────────────

@dataclass
class TwinDisplayConfig:
    """Optional survey and display conversions, independent of hardware control."""

    profile_id: str = ""
    mechanical: dict[str, float] = field(default_factory=dict)
    station_dimensions: dict[str, list[float]] = field(default_factory=dict)
    xy_counts_per_cm: list[float] = field(default_factory=list)
    velocity_per_native: dict[str, float] = field(default_factory=dict)
    acceleration_per_native: dict[str, float] = field(default_factory=dict)
    changer_pitch_cm: float | None = None


@dataclass
class AppConfig:
    general:    GeneralConfig      = field(default_factory=GeneralConfig)
    squid:      SquidConfig        = field(default_factory=SquidConfig)
    measurement_checks: MeasurementChecksConfig = field(default_factory=MeasurementChecksConfig)
    irm_arm:    IrmArmConfig       = field(default_factory=IrmArmConfig)
    pulse_irm:  PulseIrmConfig     = field(default_factory=PulseIrmConfig)
    af_demag:   AfDemagConfig      = field(default_factory=AfDemagConfig)
    vacuum:     VacuumConfig       = field(default_factory=VacuumConfig)
    susceptibility: SusceptibilityConfig = field(default_factory=SusceptibilityConfig)
    data_files: DataFilesConfig    = field(default_factory=DataFilesConfig)
    changer:    ChangerConfig      = field(default_factory=ChangerConfig)
    motor_station: MotorStationConfig = field(default_factory=MotorStationConfig)
    calibration: CalibrationConfig = field(default_factory=CalibrationConfig)
    motion:     MotionPositionsConfig = field(default_factory=MotionPositionsConfig)
    sequence:   SequenceTimesConfig = field(default_factory=SequenceTimesConfig)
    twin_display: TwinDisplayConfig = field(default_factory=TwinDisplayConfig)
    hirst_meter_profile: dict[str, Any] = field(default_factory=dict)

    def instrument_serial_ports(self):
        ports = {
            "SQUID": self.squid.port,
            "susceptibility bridge": self.susceptibility.port,
            "sample changer": (self.changer.port or "COM3").strip(),
            "vacuum": self.vacuum.port,
        }
        ports.update({f"motor axis {axis}": port for axis, port in self.motor_station.ports.items()})
        profile = self.hirst_meter_profile
        if isinstance(profile, dict) and type(profile.get("serial_port")) is int:
            ports["Hirst gaussmeter"] = f"COM{profile['serial_port']}"
        return ports

    # ── Persistence ───────────────────────────────────────────────────────────

    @staticmethod
    def default_path() -> Path:
        env = os.environ.get("RAPID_CONFIG")
        if env:
            return Path(env)
        return Path.home() / ".rapid" / "config.json"

    @classmethod
    def load(cls, path: Path | str | None = None) -> "AppConfig":
        """Load config from *path* (or ``default_path()``).

        Returns a fully-defaulted ``AppConfig`` if the file does not exist or
        is corrupt.
        """
        p = Path(path) if path else cls.default_path()
        if not p.exists():
            return cls()
        try:
            raw: dict[str, Any] = json.loads(p.read_text(encoding="utf-8"))
            return cls._from_dict(raw)
        except Exception:
            return cls()

    def save(self, path: Path | str | None = None) -> None:
        """Save config to *path* (or ``default_path()``)."""
        p = Path(path) if path else self.default_path()
        payload = asdict(self)
        preserve_relay_migration(payload["af_demag"])
        for section in ("af_demag", "pulse_irm"):
            for name in ("axial_relay_mask", "transverse_relay_mask", "irm_relay_bit"):
                payload[section].pop(name, None)
        _atomic_write_json(p, payload)

    # ── Internal helpers ──────────────────────────────────────────────────────

    @classmethod
    def _from_dict(cls, d: dict[str, Any]) -> "AppConfig":
        def _merge(dc_class: type, src: dict) -> Any:
            """Create a dataclass instance, ignoring unknown keys."""
            known = {f.name for f in dataclasses.fields(dc_class)}
            filtered = {k: v for k, v in src.items() if k in known}
            return dc_class(**filtered)

        relay_settings = d.get("af_demag", {})
        try:
            wiring = load_relay_wiring(relay_settings)
            axial, transverse = wiring.axial_mask, wiring.transverse_mask
        except ValueError:
            axial, transverse = station_relay_masks(relay_settings)

        def relay_config(dc_class, src):
            src = dict(src, axial_relay_mask=axial, transverse_relay_mask=transverse)
            src.pop("irm_relay_bit", None)
            return _merge(dc_class, src)

        profile = d.get("twin_display", {})
        twin_display = _merge(TwinDisplayConfig, profile) if isinstance(profile, dict) else TwinDisplayConfig()
        twin_keys = {item.name for item in dataclasses.fields(TwinDisplayConfig)}
        twin_display._invalid_section = not isinstance(profile, dict) or bool(profile.keys() - twin_keys)

        return cls(
            general=    _merge(GeneralConfig,       d.get("general",     {})),
            squid=      _merge(SquidConfig,         d.get("squid",       {})),
            measurement_checks=_merge(MeasurementChecksConfig, d.get("measurement_checks", {})),
            irm_arm=    _merge(IrmArmConfig,        d.get("irm_arm",     {})),
            pulse_irm=  relay_config(PulseIrmConfig,      d.get("pulse_irm",   {})),
            af_demag=   relay_config(AfDemagConfig,       d.get("af_demag",    {})),
            vacuum=     _merge(VacuumConfig,        d.get("vacuum",      {})),
            susceptibility=_merge(SusceptibilityConfig, d.get("susceptibility", {})),
            data_files= _merge(DataFilesConfig,     d.get("data_files",  {})),
            changer=    _merge(ChangerConfig,       d.get("changer",     {})),
            motor_station=_merge(MotorStationConfig, d.get("motor_station", {})),
            calibration=_merge(CalibrationConfig,   d.get("calibration", {})),
            motion=     _merge(MotionPositionsConfig, d.get("motion",    {})),
            sequence=   _merge(SequenceTimesConfig, d.get("sequence",    {})),
            twin_display=twin_display,
            hirst_meter_profile=d.get("hirst_meter_profile", {}),
        )


def serial_port_key(port):
    value = str(port or "").strip().upper().removeprefix("\\\\.\\")
    match = re.fullmatch(r"COM0*([1-9][0-9]*)", value)
    return f"COM{match[1]}" if match else value


def write_config_backup(config: AppConfig, path: Path | str) -> Path:
    """Write a versioned, human-readable snapshot of every application setting."""

    target = Path(path)
    payload: dict[str, Any] = {
        "schema": CONFIG_BACKUP_SCHEMA,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "config": asdict(config),
    }
    _atomic_write_json(target, payload)
    return target


def read_config_backup(path: Path | str) -> AppConfig:
    """Strictly validate and decode a settings backup before any live mutation."""

    source = Path(path)
    try:
        payload = json.loads(source.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"Could not read settings backup: {exc}") from exc
    if not isinstance(payload, dict):
        raise ValueError("Settings backup root must be a JSON object.")
    if payload.get("schema") != CONFIG_BACKUP_SCHEMA:
        raise ValueError(
            f"Unsupported settings backup schema: {payload.get('schema')!r}."
        )
    config_payload = payload.get("config")
    if not isinstance(config_payload, dict):
        raise ValueError("Settings backup does not contain a configuration object.")
    required_sections = {field.name for field in dataclasses.fields(AppConfig)} - {
        "twin_display", "hirst_meter_profile", "measurement_checks"}
    missing = sorted(required_sections - set(config_payload))
    if missing:
        raise ValueError("Settings backup is missing sections: " + ", ".join(missing))
    try:
        config = AppConfig._from_dict(config_payload)
        config.af_demag.calibration_cooling()
        return config
    except (AttributeError, TypeError, ValueError) as exc:
        raise ValueError(f"Settings backup contains invalid values: {exc}") from exc
