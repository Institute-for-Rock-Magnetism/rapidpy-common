"""Translate existing producer evidence into the epoch-scoped twin feed."""
from __future__ import annotations

from contextlib import nullcontext
from contextvars import ContextVar
from functools import wraps

from .model import (
    Axis, AxisSample, Channel, FieldKind, FieldReading, MoveIntent, MoveMode,
    MotionPhase, Provenance, Ramp, SquidEvent, ValueKind,
)


_pinned = ContextVar("twin_producer_epoch", default=())


def feed_for(owner):
    # Some unavailable adapters handle every unknown attribute as a device error.
    feed = getattr(owner, "__dict__", {}).get("_twin_feed")
    for bound_owner, bound_feed in reversed(_pinned.get()):
        if bound_owner is owner:
            return bound_feed
        if feed is not None and bound_feed is not None and not feed.same_epoch_as(bound_feed):
            return None
    return feed


def pin_epoch(operation):
    """Keep an in-flight operation on the binding it started with."""
    @wraps(operation)
    def pinned(owner, *args, **kwargs):
        feed = feed_for(owner)
        token = _pinned.set((*_pinned.get(), (owner, feed)))
        try:
            return operation(owner, *args, **kwargs)
        finally:
            _pinned.reset(token)
    return pinned


def emit(owner, event, build, *, kind=ValueKind.OBSERVED, operation_id=None, simulated=None):
    feed = feed_for(owner)
    if feed is None:
        return
    if simulated is None:
        simulated = getattr(type(owner), "simulated", None)
        if isinstance(simulated, property):
            simulated = owner.__dict__.get("_simulated")
    if simulated is None or (feed.provenance is Provenance.SIMULATED) == simulated:
        feed.emit(event, build, kind=kind, operation_id=operation_id)


def scope(owner, channel, role, *, child=False):
    feed = feed_for(owner)
    return feed.operation_scope(channel, role, child=child) if feed is not None else nullcontext(None)


def squid_event(owner, event_kind, *, kind=ValueKind.OBSERVED, operation_id=None, **details):
    emit(owner, event_kind.name.lower(), lambda stamp: SquidEvent(stamp, event_kind, **details),
         kind=kind, operation_id=operation_id)


def field_event(owner, event, field, phase, operation_id, *, kind=ValueKind.OBSERVED, **details):
    if operation_id is not None:
        emit(owner, event, lambda stamp: FieldReading(stamp, field, phase, operation_id, **details),
             kind=kind, operation_id=operation_id)


def af_kind(coil):
    return FieldKind.AF_AXIAL if coil == "axial" else FieldKind.AF_TRANSVERSE


def af_event(owner, event, request, phase, operation_id, *, result=None, monitor_captured=False,
             kind=ValueKind.OBSERVED, **details):
    if operation_id is not None:
        emit(owner, event, lambda stamp: FieldReading(
            stamp, af_kind(request.active_coil), phase, operation_id,
            ramp=af_ramp(request, result, monitor_captured=monitor_captured),
            t_started_s=stamp.t_s if event == "start" else None, **details,
        ), kind=kind, operation_id=operation_id)


def af_ramp(request, result=None, *, monitor_captured=False):
    frequency = request.sine_freq_hz
    return Ramp(
        frequency_hz=frequency,
        up_v_s=request.slope_up,
        down_v_s=request.slope_down,
        hold_s=request.hold_ms / 1000,
        drive_peak_v=request.ramp_peak_voltage,
        monitor_target_v=request.peak_monitor_voltage if request.ramp_mode == 2 else None,
        monitor_ceiling_v=request.peak_monitor_voltage if request.ramp_mode == 3 else None,
        monitor_readback_v=getattr(result, "monitor_peak_v", None),
        monitor_peak_v=getattr(result, "monitor_peak_v", None) if monitor_captured else None,
        drive_actual_peak_v=getattr(result, "ramp_peak_v", None),
        io_rate_hz=request.io_rate_hz,
        mode=request.ramp_mode,
        hold_periods=round(request.hold_ms * frequency / 1000),
        down_periods=round(request.ramp_peak_voltage * frequency / request.slope_down),
    )


class MotorFeedObserver:
    """Attached to the parser/writer owner, including a routed motor client."""

    def __init__(self, feed, *, chain=False):
        self.feed = feed
        self.axes = {1: Axis.CHAIN if chain else Axis.X, 2: Axis.TURN, 3: Axis.LIFT, 4: Axis.Y}
        self.active = {}
        self.positions = {}

    def __call__(self, event, axis_config, *values):
        if not self.feed.available or any(
                bound_feed is not None and not self.feed.same_epoch_as(bound_feed)
                for _, bound_feed in _pinned.get()):
            return
        axis = self.axes[axis_config.motor_id]
        if event in ("request", "halt_requested", "stop_requested"):
            self._request(event, axis, values)
            return
        operation_id = self.active.get(axis)
        fields = {}
        if event == "telemetry":
            reading, = values
            position = reading.actual_position
            fields = dict(velocity_raw=reading.velocity_1, position_error_raw=reading.position_error,
                          torque_raw=reading.actual_torque)
        elif event == "proof":
            position, ok, detail = values
            fields = dict(phase=MotionPhase.STOPPED if ok else MotionPhase.FAULT, detail=detail)
        elif event == "limits":
            switches, detail = values
            position = self.positions.get(axis)
            fields = dict(limit_hit=0 in switches, detail=detail)
        else:
            position, = values
            if event in ("stopped", "homed"):
                fields = dict(phase=MotionPhase.STOPPED, homed=True if event == "homed" else None)
            elif event == "reference_reset":
                self.active.pop(axis, None)
        if position is None:
            position = self.positions.get(axis)
        if position is None:
            return
        self.positions[axis] = position
        if event in ("reference_reset", "homed", "limits"):
            operation_id = None
        self.feed.emit(event, lambda stamp: AxisSample(
            stamp, axis, position, operation_id=operation_id, **fields,
        ), kind=ValueKind.OBSERVED, operation_id=operation_id if event == "stopped" else None)
        if event == "stopped" or event == "proof" and fields["phase"] is MotionPhase.STOPPED:
            self.active.pop(axis, None)

    def _request(self, event, axis, values):
        channel = Channel[axis.name]
        with self.feed.operation_scope(channel, "motor", child=True) as operation_id:
            if operation_id is None:
                return
            self.active[axis] = operation_id
            if event == "request":
                target, relative, velocity, acceleration = values
                values = dict(
                    command_raw=target, move_mode=MoveMode.RELATIVE if relative else MoveMode.ABSOLUTE,
                    velocity_native=velocity, acceleration_native=acceleration,
                )
            else:
                values = dict(phase=MotionPhase.HALT_REQUESTED)
            self.feed.emit("request" if event == "request" else "halt_requested",
                           lambda stamp: MoveIntent(stamp, axis, operation_id, **values),
                           kind=ValueKind.REQUESTED, operation_id=operation_id)
