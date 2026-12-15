"""Display kinematics and field/sensor models. No result here controls a device."""
from __future__ import annotations

from dataclasses import replace
from functools import lru_cache
from math import ceil, copysign, cos, floor, hypot, isfinite, pi, radians, sin, sqrt

from .geometry import to_axis_units
from .model import (
    AXIS_UNITS, Alarm, AlarmCode, Axis, AxisGeometry, AxisTrack, AxisView, CalibrationFlag, Channel, FieldKind,
    FieldPhase,
    FieldReading, FieldView, GeometryIssue, Mode, MotionPhase, PickupPoint, Provenance, Severity,
    SquidEventKind, StationKind, TwinGeometry, TwinSnapshot, TwinView, ValueKind, Vec3,
)
from .store import event_key


PLOT_POINTS = 160
IRM_BADGE_S = .3
ACTIVE_MOTION = frozenset((MotionPhase.REQUESTED, MotionPhase.MOVING))
ACTIVE_AF = frozenset((FieldPhase.UP, FieldPhase.HOLD, FieldPhase.DOWN))
ACTIVE_FIELD = ACTIVE_AF | {FieldPhase.CHARGE, FieldPhase.FIRE, FieldPhase.DISCHARGE, FieldPhase.RESET}


def _clamp(value, low, high):
    return min(high, max(low, value))


def _sign(value):
    return int(value > 0) - int(value < 0)


def age_of(stamp, now_s):
    return max(0., now_s - stamp.t_s) if stamp is not None else None


def kinematic_segment(distance: float, speed: float, accel: float, t_s: float) -> tuple[float, float]:
    """Return signed displacement and nonnegative speed for a rest-to-rest move."""
    if not all(isfinite(v) for v in (distance, speed, accel, t_s)) or speed <= 0 or accel <= 0:
        raise ValueError("A motion profile needs finite positive rates")
    if not distance or t_s <= 0:
        return 0., 0.
    length = abs(distance)
    peak = min(speed, sqrt(accel * length))
    t_acc = peak / accel
    cruise = max(0., (length - peak * t_acc) / peak)
    remaining = 2 * t_acc + cruise - t_s
    if remaining <= 0:
        return distance, 0.
    if t_s < t_acc:
        displacement, velocity = .5 * accel * t_s**2, accel * t_s
    elif remaining < t_acc:
        displacement, velocity = length - .5 * accel * remaining**2, accel * remaining
    else:
        displacement, velocity = peak * (t_s - t_acc / 2), peak
    return copysign(min(length, displacement), distance), velocity


def _coherent_samples(track):
    previous, last = track.previous, track.last
    if previous is None or last is None or previous.stamp.t_s >= last.stamp.t_s:
        return None
    # A new command or a verified stop changes the boundary conditions.
    if (previous.operation_id and last.operation_id and previous.operation_id != last.operation_id
            or (previous.phase in (MotionPhase.STOPPED, MotionPhase.HALT_REQUESTED, MotionPhase.FAULT)
                and (track.intent is None or track.intent.stamp.t_s > previous.stamp.t_s))):
        return None
    return previous


def _known_profile(intent, geometry):
    if (intent.velocity_native is None or intent.acceleration_native is None
            or geometry.native_velocity_to_unit_s is None or geometry.native_accel_to_unit_s2 is None):
        return None
    speed = abs(intent.velocity_native) * geometry.native_velocity_to_unit_s
    accel = abs(intent.acceleration_native) * geometry.native_accel_to_unit_s2
    return (speed, accel) if speed > 0 and accel > 0 else None


def _native_speed(sample, geometry):
    conversion = geometry.native_velocity_to_unit_s
    if sample.velocity_raw is None or conversion is None or geometry.unit_per_count is None:
        return None
    return sample.velocity_raw * conversion * _sign(geometry.unit_per_count)


def _between(a, b, left_speed, right_speed, interval, fraction):
    slope = (b - a) / interval
    if left_speed is None or right_speed is None or not slope:
        return a + (b - a) * fraction, slope
    # Limit both endpoint slopes to a monotone Hermite segment.
    left, right = max(0., left_speed / slope), max(0., right_speed / slope)
    norm = hypot(left, right)
    if norm > 3:
        left, right = 3 * left / norm, 3 * right / norm
    u = fraction
    position = (a + (b - a) * u**2 * (3 - 2 * u)
                + interval * slope * (left * u * (1 - u)**2 - right * u**2 * (1 - u)))
    velocity = slope * (6 * u * (1 - u) + left * (1 - 4 * u + 3 * u**2) + right * (3 * u**2 - 2 * u))
    return _clamp(position, min(a, b), max(a, b)), velocity


def _project_samples(previous, last, geometry, now_s, target, intent):
    a = to_axis_units(previous.position_raw, geometry)
    b = to_axis_units(last.position_raw, geometry)
    interval = last.stamp.t_s - previous.stamp.t_s
    secant = (b - a) / interval
    cursor = now_s - _clamp(interval, .04, .25)
    elapsed = cursor - previous.stamp.t_s
    terminal_speed = _native_speed(last, geometry)
    if elapsed <= interval:
        projected, speed = _between(a, b, _native_speed(previous, geometry), terminal_speed, interval,
                                    _clamp(elapsed / interval, 0., 1.))
    else:
        speed = secant if terminal_speed is None else terminal_speed
        projected = b + speed * min(elapsed - interval, 1.5 * interval, .5)
    if target is not None:
        start = to_axis_units(intent.start_raw, geometry) if intent is not None else None
        direction = _sign(target - start) if start is not None else _sign(secant)
        if direction > 0:
            projected = b if b > target else min(projected, target)
        elif direction < 0:
            projected = b if b < target else max(projected, target)
    return projected, speed, interval


def _project_intent(track, geometry, position, target, now_s):
    intent, last = track.intent, track.last
    start = to_axis_units(intent.start_raw, geometry)
    if start is None or target is None or start == target:
        return position, None
    if last is not None and last.stamp.t_s >= intent.stamp.t_s:
        if last.operation_id != intent.operation_id:
            return position, None
        start = position
    if start is None or start == target:
        return position, None
    limits = geometry.limits_raw
    if limits is not None:
        travel = sorted(to_axis_units(raw, geometry) for raw in limits)
        if not all(travel[0] <= value <= travel[1] for value in (start, target)):
            return position, None
    simulated = intent.stamp.provenance is Provenance.SIMULATED
    profile = _known_profile(intent, geometry)
    origin = max(intent.stamp.t_s, last.stamp.t_s) if last is not None else intent.stamp.t_s
    elapsed = max(0., now_s - origin)
    if profile is not None and (simulated or (limits is not None and last is not None)):
        if not simulated:
            elapsed = min(max(0., elapsed - .04), .5)
        travelled, speed = kinematic_segment(target - start, *profile, elapsed)
        return start + travelled, copysign(speed, target - start)
    duration = intent.simulated_duration_s
    if simulated and duration is not None and duration > 0:
        # Reconcile from a simulator readback over the remaining scripted interval.
        duration -= origin - intent.stamp.t_s
        if duration <= 0:
            return position, None
        fraction = min(1., elapsed / duration)
        return start + (target - start) * fraction, (target - start) / duration if fraction < 1 else 0.
    return position, None


def interpolate_axis(track: AxisTrack, geometry: AxisGeometry, *, now_s: float) -> AxisView:
    last, intent = track.last, track.intent
    position = to_axis_units(last.position_raw, geometry) if last is not None else None
    target = to_axis_units(intent.target_raw, geometry) if intent is not None else None
    phase = last.phase if last is not None else MotionPhase.UNKNOWN
    if intent is not None:
        if intent.phase is MotionPhase.HALT_REQUESTED:
            phase = intent.phase
        elif last is None or intent.stamp.t_s > last.stamp.t_s or phase is MotionPhase.UNKNOWN:
            phase = intent.phase
    stamp = last.stamp if last is not None else intent.stamp if intent is not None else None
    age = age_of(stamp, now_s)
    kind = stamp.kind if stamp is not None else None
    provenance = stamp.provenance if stamp is not None else Provenance.NO_DATA
    if position is None and target is not None:
        kind, provenance = ValueKind.REQUESTED, intent.stamp.provenance
        age = age_of(intent.stamp, now_s)

    speed = 0. if phase is MotionPhase.STOPPED else None
    previous = _coherent_samples(track)
    interval = last.stamp.t_s - previous.stamp.t_s if previous is not None else 0.
    awaiting_readback = phase in ACTIVE_MOTION or phase is MotionPhase.HALT_REQUESTED
    stale = age is not None and awaiting_readback and age >= max(2., 2 * interval)
    if phase in ACTIVE_MOTION and geometry.unit_per_count is not None:
        projected = position
        if previous is not None and last is not None and (intent is None or intent.stamp.t_s <= last.stamp.t_s):
            projected, speed, _ = _project_samples(previous, last, geometry, now_s, target, intent)
        elif intent is not None:
            projection_time = now_s
            if stale and intent.stamp.provenance is Provenance.SIMULATED:
                projection_time -= age - max(2., 2 * interval)
            projected, speed = _project_intent(track, geometry, position, target, projection_time)
        if projected is not None and geometry.limits_raw is not None and projected != position:
            limit_low, limit_high = sorted(to_axis_units(raw, geometry) for raw in geometry.limits_raw)
            projected = _clamp(projected, limit_low, limit_high)
        if projected is not None and projected != position:
            kind = ValueKind.MODELLED
            position = projected
    return AxisView(track.axis, position, target, abs(speed) if speed is not None else None,
                    _sign(speed) if speed is not None else 0, last.position_raw if last else None,
                    geometry.unit, age, stale, phase, provenance, kind)


def axis_animating(track: AxisTrack, geometry: AxisGeometry, now_s: float) -> bool:
    current = interpolate_axis(track, geometry, now_s=now_s)
    if current.stale or current.phase not in ACTIVE_MOTION:
        return False
    # Check both the next frame and the projection horizon (the cursor can lag).
    return any(interpolate_axis(track, geometry, now_s=now_s + dt).position != current.position
               for dt in (.01, .25, .75))


def _curve_value(knots, x, *, clamp_high=False):
    if x is None or len(knots) < 2 or x < knots[0][0]:
        return None
    for (a, y0), (b, y1) in zip(knots, knots[1:]):
        if a <= x <= b:
            return y0 + (x - a) / (b - a) * (y1 - y0)
    return knots[-1][1] if clamp_high else None


def _af_durations(ramp):
    if (ramp is None or ramp.frequency_hz <= 0 or ramp.up_v_s <= 0 or ramp.down_v_s <= 0
            or ramp.drive_peak_v <= 0 or ramp.hold_periods < 0 or ramp.down_periods < 0):
        return None
    return (ramp.drive_peak_v / ramp.up_v_s, ramp.hold_periods / ramp.frequency_hz,
            ramp.down_periods / ramp.frequency_hz)


def _envelope(t_s, up, hold, down):
    if t_s < 0:
        return 0.
    if t_s < up:
        return t_s / up
    if t_s < up + hold:
        return 1.
    return max(0., 1. - (t_s - up - hold) / down) if down else 0.


@lru_cache(maxsize=16)
def _af_trace(durations, frequency, peak, bias, knots=()):
    duration = sum(durations)
    vertices = [(0., bias)]

    def carrier(t):
        position = _envelope(t, *durations) * peak
        amplitude = _curve_value(knots, position, clamp_high=True) if knots else position
        return bias + amplitude * sin(2 * pi * frequency * t)

    # Include the first and last carrier extrema in each bucket, plus envelope
    # corners. Thus a high frequency cannot alias into a flat line.
    buckets = (PLOT_POINTS - 2) // 2
    for i in range(buckets):
        start, end = duration * i / buckets, duration * (i + 1) / buckets
        candidates = [start, end]
        candidates.extend(t for t in (durations[0], sum(durations[:2])) if start < t < end)
        for phase in (.25, .75):
            first = start * frequency - phase
            last = end * frequency - phase
            for cycle in (ceil(first), floor(last)):
                t = (cycle + phase) / frequency
                if start <= t <= end:
                    candidates.append(t)
        values = [(t, carrier(t)) for t in candidates]
        extrema = sorted({min(values, key=lambda point: point[1]), max(values, key=lambda point: point[1])})
        vertices.extend(extrema)
    vertices.append((duration, bias))
    return tuple(dict.fromkeys(vertices))


def current_field_events(events):
    if not events:
        return ()
    operation_id = max(events, key=event_key).operation_id
    return tuple(sorted((event for event in events if event.operation_id == operation_id), key=event_key))


def _field_proof(events):
    return max((event for event in events if event.ok is not None or event.phase is FieldPhase.FAULT),
               key=event_key, default=None)


def _last_value(events, key):
    return next((value for event in reversed(events) if (value := getattr(event, key)) is not None), None)


def _station_gain(geometry, kind, z):
    station_kind = StationKind.ARM if kind is FieldKind.ARM_BIAS else StationKind[kind.name]
    station = next((st for st in geometry.stations if st.kind is station_kind and st.enabled), None)
    if z is None or station is None or station.center_z_cm is None or not station.radius_cm:
        return None
    return hypot(1., (z - station.center_z_cm) / station.radius_cm)**-3


def _irm_shape(event, events, geometry, requested):
    fire = next((e for e in reversed(events) if e.phase is FieldPhase.FIRE
                 and e.ok is not False and e.stamp.kind is ValueKind.OBSERVED), None)
    if fire is None or fire.at_load or event.at_load:
        return None
    coil_name = _last_value(events, "coil")
    # Backfield shares the axial capacitor calibration and reverses its sign.
    name = coil_name.upper() if coil_name else ""
    selected = dict(geometry.irm_coils)
    coil = selected.get("AXIAL" if name == "BACKFIELD" else name)
    if coil is None and not name:
        coil = next((c for c in geometry.coils if c.kind is FieldKind.IRM), None)
    voltage = _last_value(tuple(e for e in events if event_key(e) <= event_key(fire)), "capacitor_v")
    peak = _curve_value(coil.knots, voltage, clamp_high=True) if coil else None
    basis = "Capacitor-voltage envelope" if peak is not None else "Requested-peak envelope"
    if peak is None:
        peak = requested
    if peak is not None and (name == "BACKFIELD" or (requested is not None and requested < 0)):
        peak = -abs(peak)
    width = geometry.mechanical.irm_pulse_width_s
    if width is None:
        basis += " · Pulse width unmeasured"
    return fire, peak, width, basis


def field_view(events: tuple[FieldReading, ...], geometry: TwinGeometry, *,
               lift_z_cm: float | None, now_s: float) -> FieldView:
    if not events:
        raise ValueError("A field view needs a field kind")
    all_events = events
    events = current_field_events(events)
    event = events[-1]
    kind = event.kind
    age = age_of(event.stamp, now_s)
    requested = _last_value(events, "target_mT")
    off = _last_value(events, "output_off_verified")
    bias = _last_value(events, "bias_mT")
    view = FieldView(kind, event.phase, event.stamp.provenance, age, requested, None, None,
                     (), PLOT_POINTS, False, "", bias_mT=bias)
    proof = _field_proof(all_events)
    if proof is not None and (proof.ok is False or proof.phase is FieldPhase.FAULT):
        return replace(view, phase=FieldPhase.FAULT,
                       model_basis="Off verified" if off is True else "Output state unknown")
    if off is True:
        return replace(view, phase=FieldPhase.OFF, model_basis="Off verified")

    gain = _station_gain(geometry, kind, lift_z_cm)
    if kind is FieldKind.IRM:
        pulse = _irm_shape(event, events, geometry, requested)
        timeout = _last_value(events, "timeout_s")
        if pulse is None:
            started = _last_value(events, "t_started_s")
            origin = event.stamp.t_s if started is None else started
            stale = timeout is not None and now_s - origin >= timeout and event.phase in ACTIVE_FIELD
            return replace(view, stale=stale, model_basis="Output state unknown" if stale else "")
        fire, peak, width, basis = pulse
        elapsed = now_s - fire.stamp.t_s
        trace_width = width or 1.
        trace = tuple((trace_width * i / 80, 0. if i in (0, 80) else (peak if peak is not None else 1.)
                       * sin(pi * i / 80)) for i in range(81))
        envelope = None
        if width is not None and peak is not None and 0 <= elapsed <= width and event.phase is FieldPhase.FIRE:
            envelope = peak * sin(pi * elapsed / width) if elapsed < width else 0.
        stale = elapsed >= min((width or 0.) + 2., timeout if timeout is not None else float("inf"))
        return replace(view, envelope_mT=envelope, stale=stale,
                       specimen_envelope_mT=envelope * gain if gain is not None and envelope is not None else None,
                       trace_mT=trace if peak is not None else (), trace_normalized=trace if peak is None else (),
                       trace_time_normalized=width is None, model_basis="Output state unknown" if stale else basis,
                       specimen_trace_mT=tuple((t, value * gain) for t, value in trace)
                       if gain is not None and peak is not None else ())

    start = next((e for e in events if e.ramp is not None and e.t_started_s is not None
                  and e.stamp.kind is not ValueKind.REQUESTED), None)
    if start is None:
        if (kind is FieldKind.ARM_BIAS and bias is not None and event.phase is FieldPhase.HOLD
                and event.stamp.kind is not ValueKind.REQUESTED):
            return replace(view, envelope_mT=bias, specimen_envelope_mT=bias * gain if gain is not None else None,
                           model_basis="Commanded bias")
        return view
    ramp = _last_value(events, "ramp")
    durations = _af_durations(start.ramp)
    if durations is None:
        return replace(view, model_basis="Output state unknown")
    elapsed = now_s - start.t_started_s
    deadline = sum(durations) + 2.
    timeout = _last_value(events, "timeout_s")
    if timeout is not None:
        deadline = min(deadline, timeout)
    if elapsed >= deadline:
        return replace(view, stale=True, model_basis="Output state unknown")
    if event.phase not in ACTIVE_AF:
        return replace(view, model_basis="Output state unknown" if event.phase is FieldPhase.OFF else "")
    coil = next((c for c in geometry.coils if c.kind is kind), None)
    monitor = ramp.monitor_peak_v
    if monitor is None and start.ramp.mode == 2:
        monitor = start.ramp.monitor_target_v
    peak = _curve_value(coil.knots, monitor) if coil else None
    knots = coil.knots if peak is not None else ()
    basis = "Monitor-peak envelope" if ramp.monitor_peak_v is not None else "Monitor-target envelope"
    if peak is None and start.ramp.mode == 2 and requested is not None:
        peak, basis = requested, "Requested-peak envelope"
    trace_bias = (bias or 0.) if _last_value(events, "bias_axis") in ("X", "Y", "Z") else 0.
    known = peak is not None
    trace_peak = monitor if knots else peak if known else 1.
    trace = _af_trace(durations, start.ramp.frequency_hz, trace_peak, trace_bias if known else 0., knots)
    position = _envelope(elapsed, *durations) * trace_peak
    magnitude = _curve_value(knots, position) if knots else position
    envelope = abs(magnitude) + abs(trace_bias) if known else None
    up, hold, down = durations
    phase = FieldPhase.UP if elapsed < up else FieldPhase.HOLD if elapsed < up + hold else FieldPhase.DOWN
    return replace(view, phase=phase, envelope_mT=envelope,
                   specimen_envelope_mT=envelope * gain if gain is not None and envelope is not None else None,
                   trace_mT=trace if known else (), trace_normalized=trace if not known else (),
                   model_basis=basis if known else "Normalized envelope",
                   normalized_envelope=None if known else magnitude,
                   specimen_trace_mT=tuple((t, value * gain) for t, value in trace)
                   if known and gain is not None else ())


def field_animating(events, view, now_s):
    if not events or view.stale or view.phase in (FieldPhase.OFF, FieldPhase.FAULT):
        return False
    events = current_field_events(events)
    if view.kind is FieldKind.IRM:
        return any(e.phase is FieldPhase.FIRE and not e.at_load and e.ok is not False
                   and e.stamp.kind is ValueKind.OBSERVED and 0 <= now_s - e.stamp.t_s < IRM_BADGE_S for e in events)
    for event in events:
        durations = _af_durations(event.ramp)
        if durations is not None and event.t_started_s is not None and event.stamp.kind is not ValueKind.REQUESTED:
            elapsed = now_s - event.t_started_s
            up, hold, down = durations
            return view.phase in ACTIVE_AF and (0 <= elapsed < up or up + hold <= elapsed < up + hold + down)
    return False


def pickup_curve(z_cm: tuple[float, ...], *, center_cm: float, radius_cm: float,
                 moment_emu: Vec3, turn_deg: float) -> tuple[tuple[float, Vec3], ...]:
    if (radius_cm <= 0 or not all(isfinite(v) for v in (center_cm, radius_cm, turn_deg, *moment_emu))
            or not all(isfinite(z) for z in z_cm)):
        return ()
    angle = radians(turn_deg % 360.)
    x, y, axial = moment_emu
    x, y = x * cos(angle) - y * sin(angle), x * sin(angle) + y * cos(angle)
    peak = .5 * 1.25**-2.5
    points = []
    for z in z_cm:
        q = (z - center_cm) / radius_cm
        norm = hypot(1., q)
        transverse = (q / norm) * norm**-4 / peak if isfinite(q) else 0.
        points.append((z, (x * transverse, y * transverse, axial * norm**-3)))
    return tuple(points)


def emu_to_ampere_m2(moment_emu: Vec3) -> Vec3:
    return tuple(value * .001 for value in moment_emu)


def _field_views(snapshot, lift_z, now_s):
    groups = tuple(tuple(row for row in snapshot.fields if row.kind is kind) for kind in FieldKind)
    views = tuple(
        field_view(events, snapshot.geometry, lift_z_cm=lift_z, now_s=now_s) if events else
        FieldView(kind, FieldPhase.UNKNOWN, Provenance.NO_DATA, None, None, None, None, (), PLOT_POINTS, False, "")
        for kind, events in zip(FieldKind, groups)
    )
    return groups, views


def _vacuum_stale(snapshot, now_s):
    poll = snapshot.geometry.vacuum_poll_s
    return (snapshot.vacuum is not None and snapshot.vacuum.pressure_telemetry_available is not False
            and poll is not None
            and age_of(snapshot.vacuum.stamp, now_s) >= max(3., 2 * poll))


def _alarms(snapshot, axes, fields, now_s):
    alarms = []

    def add(code, channel, message, stamp=None):
        faults = {
            AlarmCode.MOTION_LIMIT, AlarmCode.MOTION_FAULT, AlarmCode.VACUUM_FAULT,
            AlarmCode.FIELD_FAULT, AlarmCode.SQUID_DISCONTINUITY, AlarmCode.RUN_FAILED,
        }
        alarms.append(Alarm(Severity.FAULT if code in faults else Severity.WARNING,
                            code, channel, message, stamp.t_s if stamp else now_s))

    moving = False
    for track, view in zip(snapshot.axes, axes):
        channel = Channel[track.axis.name]
        last = track.last
        if last is not None:
            if last.limit_hit is True:
                add(AlarmCode.MOTION_LIMIT, channel, "Motion limit reached", last.stamp)
            if view.phase is MotionPhase.FAULT:
                add(AlarmCode.MOTION_FAULT, channel, last.detail or "Motion fault", last.stamp)
            if last.homed is False and view.phase in ACTIVE_MOTION:
                if track.axis is not Axis.CHAIN:
                    add(AlarmCode.REFERENCE_UNKNOWN, channel, "Axis reference unverified", last.stamp)
        if view.stale:
            stamp = last.stamp if last else track.intent.stamp if track.intent else None
            add(AlarmCode.MOTION_STALE, channel, "Motion readback is stale", stamp)
        moving |= track.axis is Axis.CHAIN and view.phase in ACTIVE_MOTION
    if moving and snapshot.changer is not None and snapshot.changer.reference_verified is False:
        add(AlarmCode.REFERENCE_UNKNOWN, Channel.CHANGER, "Chain reference unverified", snapshot.changer.stamp)
    dimensions_or_scale = set(GeometryIssue) - {GeometryIssue.NATIVE_RATES_UNKNOWN, GeometryIssue.PROFILE_INVALID}
    if (snapshot.geometry.calibration is CalibrationFlag.UNCALIBRATED
            or dimensions_or_scale.intersection(snapshot.geometry.issues)):
        add(AlarmCode.GEOMETRY_UNCALIBRATED, Channel.GEOMETRY, "Geometry calibration is incomplete")
    vacuum = snapshot.vacuum
    if vacuum is not None:
        if vacuum.fault:
            add(AlarmCode.VACUUM_FAULT, Channel.VACUUM, vacuum.detail or "Vacuum fault", vacuum.stamp)
        limit = snapshot.geometry.vacuum_warn_mtorr
        if vacuum.pressure_mtorr is not None and limit is not None and vacuum.pressure_mtorr > limit:
            add(AlarmCode.PRESSURE_HIGH, Channel.VACUUM, "Vacuum pressure above warning threshold", vacuum.stamp)
    for events, view in fields:
        if not events:
            continue
        recent = current_field_events(events)
        last = recent[-1]
        channel = Channel[view.kind.name]
        if view.phase is FieldPhase.FAULT:
            proof = _field_proof(events) or last
            add(AlarmCode.FIELD_FAULT, channel, proof.detail or "Field operation failed", proof.stamp)
        if view.stale or any(event.output_off_verified is False for event in recent) and (
                _last_value(recent, "output_off_verified") is not True
                and last.phase in (FieldPhase.OFF, FieldPhase.FAULT, FieldPhase.RESET)):
            add(AlarmCode.FIELD_OFF_UNVERIFIED, channel, "Field output off is unverified", last.stamp)
    proof = next((event for event in reversed(snapshot.squid_events) if event.kind in (
        SquidEventKind.RECOVERY_FAILED, SquidEventKind.RECOVERY_PASSED, SquidEventKind.DISCONTINUITY,
    )), None)
    if proof is not None and proof.kind is not SquidEventKind.RECOVERY_PASSED:
        add(AlarmCode.SQUID_DISCONTINUITY, Channel.SQUID, proof.detail or "SQUID discontinuity", proof.stamp)
    recovery = next((event for event in reversed(snapshot.squid_events)
                     if event.kind is SquidEventKind.RECOVERY_STARTED), None)
    if recovery is not None and (proof is None or event_key(recovery) > event_key(proof)):
        add(AlarmCode.SQUID_RECOVERY, Channel.SQUID, "SQUID recovery in progress", recovery.stamp)
    workflow = snapshot.workflow
    if workflow is not None and workflow.confirmed and workflow.phase.lower() == "error":
        add(AlarmCode.RUN_FAILED, Channel.WORKFLOW, workflow.detail or "Run failed", workflow.stamp)
    if snapshot.feed_errors:
        add(AlarmCode.FEED_ERROR, Channel.FEED, f"Twin dropped {snapshot.feed_errors} events")
    rank = {Severity.FAULT: 0, Severity.WARNING: 1, Severity.INFO: 2}
    return tuple(sorted(alarms, key=lambda item: (rank[item.severity], item.code.name, item.channel.name)))


def _axis_views(snapshot, now_s):
    by_axis = {item.axis: item for item in snapshot.geometry.axes}
    tracks = {item.axis: item for item in snapshot.axes}
    result = []
    for axis, unit in zip(Axis, AXIS_UNITS):
        track = tracks.get(axis, AxisTrack(axis))
        geometry = by_axis.get(axis, AxisGeometry(axis, unit))
        if axis is Axis.CHAIN and (snapshot.changer is None or snapshot.changer.reference_verified is not True):
            geometry = replace(geometry, unit_per_count=None)
        view = interpolate_axis(track, geometry, now_s=now_s)
        if axis is Axis.CHAIN and snapshot.geometry.changer.slot_bounds is not None and geometry.unit_per_count:
            low, high = snapshot.geometry.changer.slot_bounds
            count = high - low + 1
            # Use the change owner's verified slot as the index reference. Unwrap
            # during interpolation, then wrap only the displayed position.
            offset = snapshot.geometry.changer.chain_alignment_offset

            def wrap(value, slot):
                if value is None:
                    return None
                from rapidpy_common.hardware import convert_position_to_hole
                aligned = round(value - offset)
                if slot is not None and aligned % count == slot % count and abs(value - offset - aligned) <= .02:
                    value = float(aligned)
                return convert_position_to_hole(value, low, high, 1)

            view = replace(view, position=wrap(view.position, snapshot.changer.observed_slot),
                           target=wrap(view.target, snapshot.changer.requested_slot))
        result.append((track, geometry, view))
    return tuple(result)


def _specimen_height(snapshot, lift):
    height = snapshot.geometry.lift_sample_height_cm
    workflow = snapshot.workflow
    if workflow is not None and workflow.confirmed and workflow.sample_height_counts is not None:
        lift_axis = next((axis for axis in snapshot.geometry.axes if axis.axis is Axis.LIFT), None)
        if lift_axis is not None and lift_axis.unit_per_count is not None and workflow.sample_height_counts > 0:
            height = workflow.sample_height_counts * lift_axis.unit_per_count
    return lift - height / 2 if lift is not None and height is not None else None


def _pickup_model(snapshot, turn):
    squid = snapshot.squid
    if squid is None or squid.moment_emu is None:
        return (), False
    station = next((item for item in snapshot.geometry.stations if item.kind is StationKind.SQUID), None)
    normalized = station is None or station.radius_cm is None or station.center_z_cm is None
    if normalized and snapshot.mode is Mode.LIVE:
        return (), False
    if normalized:
        center, radius, half_width = 0., 1., 3.
    else:
        center, radius = station.center_z_cm, station.radius_cm
        half_width = station.half_width_cm or 3 * radius
    angle = squid.angle_deg if squid.angle_deg is not None else turn
    if angle is None:
        # Rotation is immaterial for an axial-only moment.
        if squid.moment_emu[:2] != (0., 0.):
            return (), False
        angle = 0.
    positions = tuple(center + half_width * (2 * i / (PLOT_POINTS - 2) - 1) for i in range(PLOT_POINTS - 1))
    points = pickup_curve(positions, center_cm=center, radius_cm=radius, moment_emu=squid.moment_emu, turn_deg=angle)
    return (tuple(PickupPoint(z, squid.stamp.t_s, moment, ValueKind.MODELLED, squid.stamp.provenance)
                  for z, moment in points), normalized)


def derive_alarms(snapshot: TwinSnapshot, *, now_s: float) -> tuple[Alarm, ...]:
    axes = tuple(row[2] for row in _axis_views(snapshot, now_s))
    groups, fields = _field_views(snapshot, _specimen_height(snapshot, axes[0].position), now_s)
    return _alarms(snapshot, axes, zip(groups, fields), now_s)


def render_state(snapshot: TwinSnapshot, *, now_s: float) -> TwinView:
    axis_rows = _axis_views(snapshot, now_s)
    axes = tuple(row[2] for row in axis_rows)
    specimen_z = _specimen_height(snapshot, axes[0].position)
    groups, fields = _field_views(snapshot, specimen_z, now_s)
    pickup, normalized = _pickup_model(snapshot, axes[1].position)
    ages = {Channel[view.axis.name]: view.age_s for view in axes}
    ages.update({Channel[view.kind.name]: view.age_s for view in fields})
    for channel, reading in (
        (Channel.CHANGER, snapshot.changer), (Channel.VACUUM, snapshot.vacuum),
        (Channel.SQUID, snapshot.squid or snapshot.squid_raw or
         (snapshot.squid_events[-1] if snapshot.squid_events else None)),
        (Channel.SUSCEPTIBILITY, snapshot.susceptibility), (Channel.WORKFLOW, snapshot.workflow),
    ):
        ages[channel] = age_of(reading.stamp, now_s) if reading is not None else None
    stale = {Channel[view.axis.name] for view in axes if view.stale}
    stale.update(Channel[view.kind.name] for view in fields if view.stale)
    if _vacuum_stale(snapshot, now_s):
        stale.add(Channel.VACUUM)
    if ages[Channel.SQUID] is not None and ages[Channel.SQUID] >= 3.:
        stale.add(Channel.SQUID)
    animating = (any(axis_animating(track, geometry, now_s) for track, geometry, _ in axis_rows)
                 or any(field_animating(events, view, now_s) for events, view in zip(groups, fields)))
    return TwinView(
        snapshot, axes, fields, pickup, _alarms(snapshot, axes, zip(groups, fields), now_s),
        tuple((channel, ages.get(channel)) for channel in Channel),
        tuple(channel for channel in Channel if channel in stale), animating, specimen_z, normalized,
    )
