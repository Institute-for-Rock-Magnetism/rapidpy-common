"""Bounded, epoch-scoped storage for immutable passive observations."""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass, fields, is_dataclass, replace
from functools import lru_cache
from math import isfinite
from threading import Lock
from types import UnionType
from typing import Protocol, get_args, get_origin, get_type_hints

from .model import (
    Axis, AxisSample, AxisTrack, CaptureReading, ChangerReading, FieldKind, FieldPhase, FieldReading,
    Mode, MotionPhase, MoveIntent, MoveMode, Provenance, Source, SquidEvent, SquidEventKind, SquidReading,
    Stamp, SusceptibilityReading, TwinGeometry, TwinObservation, TwinSnapshot, VacuumReading,
    ValueKind, WorkflowReading,
)


_BINDINGS = 32
_DEDUPE = 256
_DETAIL = 120
_OBSERVATIONS = get_args(TwinObservation)
_DROP = object()
_REQUEST = {"request", "halt_requested"}
_TERMINAL = {"result", "off", "fault", "stopped"}
_RANK = {ValueKind.MODELLED: 0, ValueKind.REQUESTED: 1, ValueKind.OBSERVED: 2}


class TwinReader(Protocol):
    def snapshot(self) -> TwinSnapshot: ...


def _valid_number(value):
    return type(value) in (int, float) and isfinite(value)


@lru_cache(maxsize=None)
def _validator(annotation):
    origin, args = get_origin(annotation), get_args(annotation)
    if origin is UnionType:
        if len(args) == 2 and args[1] is type(None):
            check = _validator(args[0])
            return lambda value: value is None or check(value)
        checks = tuple(map(_validator, args))
        return lambda value: any(check(value) for check in checks)
    if origin is tuple:
        if args[-1] is Ellipsis:
            check = _validator(args[0])
            return lambda value: type(value) is tuple and all(map(check, value))
        checks = tuple(map(_validator, args))
        return lambda value: type(value) is tuple and len(value) == len(checks) and all(
            check(item) for check, item in zip(checks, value))
    if is_dataclass(annotation):
        checks = tuple((name, _validator(hint)) for name, hint in get_type_hints(annotation).items())
        return lambda value: type(value) is annotation and all(check(getattr(value, name)) for name, check in checks)
    if annotation is float:
        return _valid_number
    if annotation is str:
        return lambda value: type(value) is str and len(value) <= _DETAIL and not any(
            0xD800 <= ord(char) <= 0xDFFF for char in value)
    return lambda value: type(value) is annotation


def _terminal(event):
    if isinstance(event, AxisSample):
        return event.stamp.kind is ValueKind.OBSERVED and event.phase in (MotionPhase.STOPPED, MotionPhase.FAULT)
    if isinstance(event, FieldReading):
        return event.ok is not None or event.output_off_verified is True or event.phase is FieldPhase.FAULT
    if isinstance(event, VacuumReading):
        return event.fault
    if isinstance(event, ChangerReading):
        return event.reference_verified is True or event.specimen_held is not None
    if isinstance(event, WorkflowReading):
        return event.confirmed
    if isinstance(event, SusceptibilityReading):
        return event.ok is not None
    if isinstance(event, SquidEvent):
        return event.kind in (SquidEventKind.RECOVERY_PASSED, SquidEventKind.RECOVERY_FAILED,
                              SquidEventKind.DISCONTINUITY)
    return False


def event_key(event):
    stamp = event.stamp
    return (stamp.t_s, 3 if _terminal(event) else _RANK[stamp.kind],
            stamp.source.name, stamp.source_session, stamp.sequence)


def _newer(event, current):
    return current is None or event_key(event) > event_key(current)


def _motion(track, event, event_kind, reference_reset_s):
    last, previous, intent = track.last, track.previous, track.intent
    if event.stamp.t_s < reference_reset_s:
        return track
    if isinstance(event, MoveIntent):
        if not _newer(event, intent):
            return track
        if last is not None and _terminal(last) and last.stamp.t_s >= event.stamp.t_s:
            return track
        start, target = event.start_raw, event.target_raw
        matching = (last is not None and last.stamp.t_s <= event.stamp.t_s
                    and last.stamp.source is event.stamp.source
                    and last.stamp.source_session == event.stamp.source_session
                    and last.stamp.kind is not ValueKind.REQUESTED)
        if start is None and matching:
            start = last.position_raw
        if event.move_mode is MoveMode.RELATIVE and start is None:
            target = None
        elif target is None and event.command_raw is not None:
            if event.move_mode is MoveMode.ABSOLUTE:
                target = event.command_raw
            elif event.move_mode is MoveMode.RELATIVE:
                target = start + event.command_raw
                if not _valid_number(target):
                    target = None
        if event.phase is MotionPhase.HALT_REQUESTED:
            target = intent.target_raw if intent is not None else target
        return replace(track, intent=replace(event, start_raw=start, target_raw=target))
    if not _newer(event, last):
        return track
    if event_kind == "reference_reset":
        return AxisTrack(track.axis, last=event)
    if intent is not None and event.stamp.t_s < intent.stamp.t_s:
        if _terminal(event):
            return track
        # An earlier readback can still give the new request a position.
        return replace(track, previous=last, last=event)

    if intent is not None:
        unrelated = event.operation_id != intent.operation_id
        if event.phase is MotionPhase.STOPPED and (
                not unrelated or (intent.phase is MotionPhase.HALT_REQUESTED and event.operation_id is None)):
            intent = None
        elif unrelated and event.phase is not MotionPhase.UNKNOWN:
            if event.operation_id is not None and _terminal(event):
                return track
            # A diagnostic readback can update the encoder without completing the operation.
            event = replace(event, phase=MotionPhase.UNKNOWN)
    if (last is not None and intent is None and last.phase is MotionPhase.STOPPED
            and event.phase is MotionPhase.UNKNOWN and event.position_raw == last.position_raw):
        event = replace(event, phase=last.phase, homed=last.homed)
    if last is not None and last.phase is MotionPhase.FAULT and not (
            event.phase is MotionPhase.STOPPED and event.stamp.kind is ValueKind.OBSERVED):
        event = replace(event, phase=MotionPhase.FAULT)
    if last is not None and last.limit_hit is True and not (
            event.limit_hit is False or event.phase is MotionPhase.STOPPED and event.stamp.kind is ValueKind.OBSERVED):
        event = replace(event, limit_hit=True)
    if previous is not None and previous.stamp.t_s == event.stamp.t_s:
        previous = None
    elif last is not None and last.stamp.t_s < event.stamp.t_s:
        previous = last
    return AxisTrack(track.axis, previous, event, intent)


@dataclass(slots=True)
class _Fields:
    recent: tuple[FieldReading, ...] = ()
    request: FieldReading | None = None
    start: FieldReading | None = None
    result: FieldReading | None = None
    off: FieldReading | None = None
    active: FieldReading | None = None

    def values(self):
        values = list(self.recent)
        for event in (self.request, self.start, self.result, self.off):
            if event is not None and event not in values:
                values.append(event)
        return tuple(sorted(values, key=event_key))

    def offer(self, event, event_kind):
        active = self.active
        advances = _newer(event, active)
        if active is not None and active.operation_id != event.operation_id:
            if not advances or event_kind in _TERMINAL or event.phase in (FieldPhase.OFF, FieldPhase.FAULT):
                return False
            self.request = self.start = self.off = None
            if self.result is not None and not (self.result.ok is False or self.result.phase is FieldPhase.FAULT):
                self.result = None
        markers = (self.request, self.start, self.result, self.off)
        if (event_kind in _REQUEST or event.phase is FieldPhase.REQUESTED) and _newer(event, self.request):
            self.request = event
        is_start = event_kind == "start" or (event.t_started_s is not None and event.ramp is not None
                                              and event.stamp.kind is not ValueKind.REQUESTED)
        if is_start and (self.start is None or event_key(event) < event_key(self.start)):
            self.start = event
        if (event_kind == "result" or event.ok is not None or event.phase is FieldPhase.FAULT) and _newer(event, self.result):
            was_fault = self.result is not None and (self.result.ok is False or self.result.phase is FieldPhase.FAULT)
            if not was_fault or event.ok is not None or event.phase is FieldPhase.FAULT:
                self.result = event
        if event.output_off_verified is not None and _newer(event, self.off):
            self.off = event
        if advances:
            self.recent = (*self.recent[-15:], event)
            self.active = event
        return advances or markers != (self.request, self.start, self.result, self.off)


class _Epoch:
    def __init__(self, geometry, mode, epoch):
        self.snapshot = TwinSnapshot(epoch, 0, mode, geometry, tuple(AxisTrack(axis) for axis in Axis))
        self.drops = deque(maxlen=65535)
        self.sequences: dict[tuple[Source, str], int] = {}
        self.emitted: dict[tuple[Source, str, str], None] = {}
        self.fields = {kind: _Fields() for kind in FieldKind}
        self.references = dict.fromkeys(Axis, float("-inf"))

    def apply(self, event, event_kind):
        snapshot = self.snapshot
        if isinstance(event, (AxisSample, MoveIntent)):
            index = tuple(Axis).index(event.axis)
            updated = _motion(snapshot.axes[index], event, event_kind, self.references[event.axis])
            if updated == snapshot.axes[index]:
                return {}
            if event_kind == "reference_reset":
                self.references[event.axis] = event.stamp.t_s
            return {"axes": (*snapshot.axes[:index], updated, *snapshot.axes[index + 1:])}
        if isinstance(event, FieldReading):
            if self.fields[event.kind].offer(event, event_kind):
                return {"fields": tuple(row for kind in FieldKind for row in self.fields[kind].values())}
            return {}
        if isinstance(event, SquidEvent):
            recent = snapshot.squid_events
            if recent and not _newer(event, recent[-1]):
                return {}
            retained = (*recent[-31:], event)
            # High-rate status replies must not erase unresolved recovery/fault proof.
            proof = next((item for item in reversed(recent) if _terminal(item)), None)
            started = next((item for item in reversed(recent) if item.kind is SquidEventKind.RECOVERY_STARTED), None)
            if event.kind in (SquidEventKind.LATCH, SquidEventKind.RANGE, SquidEventKind.RESET):
                markers = tuple(item for item in (proof, started) if item is not None and item not in retained)
                if markers:
                    tail = tuple(item for item in retained if item not in (proof, started))
                    markers = tuple(item for item in (proof, started) if item is not None)
                    retained = tuple(sorted((*markers, *tail[-(32 - len(markers)):]), key=event_key))
            return {"squid_events": retained}
        if isinstance(event, CaptureReading):
            if not event.points:
                return {}
            retained = sorted((*snapshot.pickup_observed, *event.points), key=lambda point: point.t_s)[-256:]
            return {"pickup_observed": tuple(retained)}

        attribute = {
            ChangerReading: "changer", VacuumReading: "vacuum", SquidReading: "squid",
            SusceptibilityReading: "susceptibility", WorkflowReading: "workflow",
        }[type(event)]
        if isinstance(event, SquidReading) and event.moment_emu is None:
            attribute = "squid_raw"
        current = getattr(snapshot, attribute)
        if not _newer(event, current):
            return {}
        if isinstance(event, WorkflowReading) and current is not None:
            if current.confirmed and current.phase.lower() == "error" and not event.confirmed:
                return {}
            if event_kind == "workflow_context" and current.confirmed and current.sample_id == event.sample_id:
                if event.phase == current.phase:
                    return {attribute: replace(current, cup=event.cup, queue_index=event.queue_index,
                                               queue_count=event.queue_count)}
                if event.phase == "idle" and current.phase in {"complete", "halted"}:
                    return {}
            returned = event.confirmed and event.phase.lower() in ("returned", "complete", "idle")
            if returned:
                event = replace(event, sample_height_counts=None)
            elif current.sample_id == event.sample_id:
                event = replace(event, sample_height_counts=(current.sample_height_counts
                                if event.sample_height_counts is None else event.sample_height_counts),
                                cup=(current.cup if event_kind != "workflow_context" and event.cup is None else event.cup))
        if isinstance(event, ChangerReading) and current is not None:
            failed_move = event_kind == "result" and event.transfer_phase == "unverified"
            event = replace(
                event,
                observed_slot=(current.observed_slot if event.observed_slot is None and not failed_move
                               else event.observed_slot),
                original_slot=current.original_slot if event.original_slot is None else event.original_slot,
                reference_verified=(current.reference_verified if event.reference_verified is None and not failed_move
                                    else event.reference_verified),
                specimen_held=(current.specimen_held if event.specimen_held is None
                               and event.transfer_phase != "unverified" else event.specimen_held),
                transfer_phase=event.transfer_phase or current.transfer_phase,
            )
        if isinstance(event, VacuumReading) and current is not None and event.connected is True and not event.fault:
            if event_kind == "pump_status":
                event = replace(event, valve_connected=current.valve_connected)
            elif event_kind == "valve_status":
                event = replace(event, pump_on=current.pump_on)
            elif event_kind == "snapshot":
                event = replace(event, valve_connected=current.valve_connected)
        if isinstance(event, VacuumReading) and event.pressure_telemetry_available is False:
            event = replace(event, pressure_mtorr=None)
        if isinstance(event, VacuumReading) and current is not None and current.fault and not event.fault:
            if event.stamp.kind is not ValueKind.OBSERVED or event.connected is not True:
                event = replace(event, fault=True)
        if (isinstance(event, SusceptibilityReading) and current is not None and current.ok is False
                and event.ok is None):
            event = replace(event, ok=False)
        return {attribute: event}


@dataclass(frozen=True, slots=True)
class _Reader:
    _store: TwinStore

    def snapshot(self) -> TwinSnapshot:
        return self._store.snapshot()


class TwinStore:
    def __init__(self, geometry: TwinGeometry, mode: Mode) -> None:
        self._lock = Lock()
        self._state = _Epoch(geometry, mode, 1)
        self._reader = _Reader(self)

    @property
    def reader(self) -> TwinReader:
        return self._reader

    def reset(self, *, geometry: TwinGeometry, mode: Mode) -> int:
        with self._lock:
            epoch = self._state.snapshot.epoch + 1
            self._state = _Epoch(geometry, mode, epoch)
            return epoch

    def update_geometry(self, geometry: TwinGeometry) -> None:
        with self._lock:
            state = self._state
            if state.snapshot.geometry != geometry:
                # Raw coordinates retained under an older geometry would be reinterpreted.
                self._state = _Epoch(geometry, state.snapshot.mode, state.snapshot.epoch + 1)

    def snapshot(self) -> TwinSnapshot:
        state = self._state
        snapshot = state.snapshot
        count = len(state.drops)
        return replace(snapshot, feed_errors=count) if count != snapshot.feed_errors else snapshot

    def record_feed_error(self) -> None:
        self._state.drops.append(_DROP)

    def _bind(self, epoch, source, session, provenance):
        with self._lock:
            state = self._state
            if (state.snapshot.epoch != epoch or provenance.name != state.snapshot.mode.name
                    or source is Source.SIMULATOR and provenance is Provenance.LIVE):
                return None
            key = (source, session)
            if key in state.sequences or len(state.sequences) >= _BINDINGS:
                return None
            if type(source) is not Source or not session or not _validator(str)(session):
                return None
            state.sequences[key] = 0
            return state.drops

    def publish(self, observation: TwinObservation) -> bool:
        state = self._state
        if not self._lock.acquire(blocking=False):
            if (stamp := getattr(observation, "stamp", None)) is not None and stamp.epoch == state.snapshot.epoch:
                state.drops.append(_DROP)
            return False
        try:
            return self._publish_locked(observation)
        except Exception:
            state.drops.append(_DROP)
            return False
        finally:
            self._lock.release()

    def _publish_locked(self, event, event_kind="", operation_id=None, expected_stamp=None):
        state = self._state
        if type(event) not in _OBSERVATIONS or type(event.stamp) is not Stamp:
            raise ValueError("Unknown observation")
        stamp = event.stamp
        if (stamp.epoch != state.snapshot.epoch or stamp.provenance.name != state.snapshot.mode.name
                or stamp.source is Source.SIMULATOR and stamp.provenance is Provenance.LIVE):
            return False
        if expected_stamp is not None and stamp != expected_stamp:
            raise ValueError("The builder must use the supplied stamp")
        key = (stamp.source, stamp.source_session)
        if type(stamp.sequence) is not int or stamp.sequence < 1:
            raise ValueError("Invalid source sequence")
        if stamp.sequence <= state.sequences.get(key, 0):
            return False
        if key not in state.sequences and len(state.sequences) >= _BINDINGS:
            return False
        if isinstance(event, CaptureReading) and len(event.points) > 256:
            raise ValueError("Too many capture points")
        if isinstance(event, FieldReading) and len(event.temperature_c) > 32:
            raise ValueError("Too many temperature channels")
        if hasattr(event, "detail") and type(event.detail) is str and len(event.detail) > _DETAIL:
            event = replace(event, detail=event.detail[:_DETAIL])
        if not _validator(type(event))(event) or not stamp.source_session:
            raise ValueError("Invalid observation payload")
        if isinstance(event, CaptureReading) and any(
            point.kind is not ValueKind.OBSERVED or point.provenance is not stamp.provenance
            for point in event.points
        ):
            raise ValueError("Capture requires observed points from this source")
        if isinstance(event, MoveIntent) and (not event.operation_id or event.phase not in (
                MotionPhase.REQUESTED, MotionPhase.HALT_REQUESTED)):
            raise ValueError("Invalid motion intent")
        if isinstance(event, FieldReading) and not event.operation_id:
            raise ValueError("Missing field operation ID")
        if operation_id and (not _validator(str)(operation_id) or not _validator(str)(event_kind)):
            raise ValueError("Invalid operation identity")
        state.sequences[key] = stamp.sequence
        if operation_id:
            dedupe = (stamp.source, operation_id, event_kind)
            if dedupe in state.emitted:
                return False
            if len(state.emitted) == _DEDUPE:
                del state.emitted[next(iter(state.emitted))]
            state.emitted[dedupe] = None
        updates = state.apply(event, event_kind)
        if not updates:
            return False
        snapshot = state.snapshot
        state.snapshot = replace(snapshot, revision=snapshot.revision + 1, feed_errors=len(state.drops), **updates)
        return True
