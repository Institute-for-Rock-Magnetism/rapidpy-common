"""Schema 1 projection for the additive Companion instrument twin."""
from __future__ import annotations

import json

from .geometry import finite, to_axis_units
from .model import (
    AXIS_UNITS, AlarmCode, Axis, CalibrationFlag, ChangerKind, Channel, FieldKind, FieldPhase,
    GeometryIssue, Mode, MotionPhase, Provenance, Severity, StationKind, TwinView, ValueKind,
)
from .physics import current_field_events


MAX_TWIN_BYTES = 8 * 1024
MAX_UINT = 2**53 - 1


def _number(value):
    number = finite(value)
    if number is None:
        return None
    rounded = round(number, 6)
    return rounded or 0.


def _age(value):
    number = _number(value)
    return number if number is not None and number >= 0 else None


def _uint(value, *, minimum=0):
    return value if type(value) is int and minimum <= value <= MAX_UINT else None


def _enum(value, enum_type):
    if type(value) is not enum_type:
        raise ValueError(f"Invalid {enum_type.__name__}")
    return value.name


def _text(value, *, limit=80):
    if not isinstance(value, str):
        return None
    # Drop control codes and isolated surrogates. Preserve ordinary Unicode text.
    characters = []
    for char in value:
        code = ord(char)
        if code >= 32 and not (127 <= code < 160 or 0xD800 <= code <= 0xDFFF):
            characters.append(char)
            if len(characters) >= limit:
                break
    return "".join(characters) or None


def _bool(value):
    return value if type(value) is bool else None


def _required(value):
    if value is None:
        raise ValueError("Missing required twin field")
    return value


def _geometry(geometry):
    lift = next(axis for axis in geometry.axes if axis.axis is Axis.LIFT)
    travel = None
    if lift.limits_raw is not None:
        endpoints = [_number(to_axis_units(raw, lift)) for raw in lift.limits_raw]
        if len(endpoints) == 2 and None not in endpoints:
            travel = sorted(endpoints)
    stations = {station.kind: station for station in geometry.stations}
    if len(stations) != len(geometry.stations) or any(type(row.kind) is not StationKind for row in geometry.stations):
        raise ValueError("Duplicate station")
    changer = geometry.changer
    bounds = changer.slot_bounds
    if bounds is None and changer.slots:
        numbers = [_uint(slot.number, minimum=1) for slot in changer.slots]
        if None not in numbers:
            bounds = (min(numbers), max(numbers))
    lo, hi = (_uint(value, minimum=1) for value in bounds) if bounds is not None else (None, None)
    if lo is None or hi is None or lo > hi:
        lo = hi = None
    layout = "UNKNOWN"
    if changer.kind is ChangerKind.CHAIN:
        layout = "CHAIN"
    elif changer.kind is ChangerKind.TRAY and changer.default_tray_layout:
        layout = "DEFAULT_10X10"
    return {
        "profile_id": _text(geometry.mechanical.profile_id),
        "calibration": _enum(geometry.calibration, CalibrationFlag),
        "issues": sorted({_enum(issue, GeometryIssue) for issue in geometry.issues}),
        "travel_cm": travel,
        "stations": [{
            "station": kind.name,
            "enabled": _required(_bool(stations[kind].enabled)),
            "center_z_cm": _number(stations[kind].center_z_cm),
            "radius_cm": _number(stations[kind].radius_cm),
            "half_width_cm": _number(stations[kind].half_width_cm),
            "calibration": _enum(stations[kind].calibration, CalibrationFlag),
        } for kind in StationKind],
        "changer_kind": _enum(changer.kind, ChangerKind),
        "tray_layout": layout,
        "slot_min": lo,
        "slot_max": hi,
        "load_slot": _uint(changer.load_slot, minimum=1),
        "changer_pitch_cm": _number(changer.pitch_cm),
    }


def _axis(view, axis, unit):
    position = _number(view.position)
    target = _number(view.target)
    age, stale = _age(view.age_s), _required(_bool(view.stale))
    provenance = _enum(view.provenance, Provenance)
    kind = _enum(view.kind, ValueKind) if view.kind is not None else None
    if view.provenance is Provenance.NO_DATA:
        position = target = age = kind = None
        stale = False
    elif position is None and target is not None:
        kind = ValueKind.REQUESTED.name
    if view.axis is not axis or view.unit is not unit:
        raise ValueError("Unexpected axis unit")
    return {
        "axis": axis.name, "position": position, "target": target, "unit": unit.name,
        "age_s": age, "stale": stale, "phase": _enum(view.phase, MotionPhase),
        "provenance": provenance, "kind": kind,
    }


def _field(view, events):
    recent = current_field_events(events)
    last = recent[-1] if recent else None
    output_off = next((row.output_off_verified for row in reversed(recent)
                       if row.output_off_verified is not None), None)
    requested = _number(view.requested_mT)
    envelope = _number(view.envelope_mT)
    specimen = _number(view.specimen_envelope_mT)
    age, stale = _age(view.age_s), _required(_bool(view.stale))
    at_load = _bool(last.at_load) if last is not None else None
    kind = None
    if view.provenance is Provenance.NO_DATA:
        requested = envelope = specimen = age = output_off = at_load = None
        stale = False
    elif envelope is not None or specimen is not None:
        kind = ValueKind.MODELLED.name
    elif requested is not None:
        kind = ValueKind.REQUESTED.name
    elif output_off is not None or last is not None and last.stamp.kind is ValueKind.OBSERVED:
        kind = ValueKind.OBSERVED.name
    return {
        "field": _enum(view.kind, FieldKind), "phase": _enum(view.phase, FieldPhase),
        "requested_mT": requested, "envelope_mT": envelope, "specimen_envelope_mT": specimen,
        "age_s": age, "stale": stale, "provenance": _enum(view.provenance, Provenance),
        "kind": kind, "output_off_verified": _bool(output_off), "at_load": at_load,
    }


def _reading_age(ages, channel, reading):
    return {
        "age_s": _required(_age(ages.get(channel))),
        "provenance": _enum(reading.stamp.provenance, Provenance),
    }


def _workflow(view, ages):
    workflow = view.snapshot.workflow
    if workflow is None:
        return None
    return {
        "phase": _text(workflow.phase) or "",
        "sample_id": _text(workflow.sample_id),
        "step_index": _uint(workflow.step_index, minimum=1),
        "step_count": _uint(workflow.step_count),
        "label": _text(workflow.label),
        "confirmed": _required(_bool(workflow.confirmed)),
        "cup": _uint(workflow.cup, minimum=1),
        **_reading_age(ages, Channel.WORKFLOW, workflow),
        "specimen_z_cm": _number(view.specimen_z_cm),
    }


def _changer(view, ages):
    changer = view.snapshot.changer
    if changer is None:
        return None
    return {
        "requested_slot": _uint(changer.requested_slot, minimum=1),
        "observed_slot": _uint(changer.observed_slot, minimum=1),
        "original_slot": _uint(changer.original_slot, minimum=1),
        "specimen_held": _bool(changer.specimen_held),
        "reference_verified": _bool(changer.reference_verified),
        "transfer_phase": _text(changer.transfer_phase) or "",
        **_reading_age(ages, Channel.CHANGER, changer),
    }


def _vacuum(view, ages):
    vacuum = view.snapshot.vacuum
    if vacuum is None:
        return None
    return {
        "connected": _bool(vacuum.connected),
        "pump_on": _bool(vacuum.pump_on),
        "valve_connected": _bool(vacuum.valve_connected),
        "pressure_mtorr": _number(vacuum.pressure_mtorr),
        "fault": _required(_bool(vacuum.fault)),
        "stale": Channel.VACUUM in view.stale_channels,
        **_reading_age(ages, Channel.VACUUM, vacuum),
    }


def encode_twin(view: TwinView) -> dict[str, object] | None:
    """Return the full bounded schema 1 object, including geometry."""
    try:
        snapshot = view.snapshot
        axes = {axis.axis: axis for axis in view.axes}
        fields = {field.kind: field for field in view.fields}
        if len(axes) != len(view.axes) or len(fields) != len(view.fields):
            return None
        ages = dict(view.ages_s)
        payload = {
            "schema": 1,
            "epoch": _required(_uint(snapshot.epoch)),
            "geometry_revision": _required(_uint(snapshot.geometry.revision)),
            "mode": _enum(snapshot.mode, Mode),
            "geometry": _geometry(snapshot.geometry),
            "axes": [_axis(axes[axis], axis, unit) for axis, unit in zip(Axis, AXIS_UNITS)],
            "fields": [_field(fields[kind], tuple(event for event in snapshot.fields if event.kind is kind))
                       for kind in FieldKind],
            "alarms": [{
                "code": _enum(alarm.code, AlarmCode),
                "channel": _enum(alarm.channel, Channel),
                "severity": _enum(alarm.severity, Severity),
                "message": _text(alarm.message, limit=96) or "",
            } for alarm in view.alarms[:6]],
            "workflow": _workflow(view, ages),
            "changer": _changer(view, ages),
            "vacuum": _vacuum(view, ages),
        }
        encoded = json.dumps(payload, separators=(",", ":"), allow_nan=False).encode("utf-8")
        return payload if len(encoded) <= MAX_TWIN_BYTES else None
    except (AttributeError, KeyError, OverflowError, StopIteration, TypeError, ValueError):
        return None
