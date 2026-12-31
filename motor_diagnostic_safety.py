"""Durable ownership and stop-in-place recovery for native motor diagnostics."""
from contextlib import contextmanager
import copy
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
import time
import uuid

from .hardware_safety import HardwareSafetyError, HardwareSafetyStore, default_safety_path
from .af_diagnostic_safety import publish_diagnostic_record


@dataclass(frozen=True)
class MotorDiagnosticRecord:
    treatment_id: str
    operation: dict
    timestamp_iso: str
    observations: tuple
    cleanup_observations: tuple
    error: str
    cleanup_error: str
    safe_state_confirmed: bool
    simulated: bool = False
    schema: str = "rapidpy.motion.diagnostic.v1"
    station_profile: dict = field(default_factory=dict)

    def to_dict(self):
        return asdict(self)


POSITION_JITTER = 5  # VB6 WaitForMotorStop: readings within 5 counts are stopped.
SETTLE_S = 2.0
# One encoder count of holding jitter leaves a brief velocity reading (14 on the station's
# lift, 31 Dec 2026). The lift's slowest configured move reads near 380 on the same scale.
HOLDING_VELOCITY = 100
HOLDING_READS = 10  # About 0.5 s of steady position; VB6 needs three readings.


def verify_stopped_in_place(motor, axis, *, sleep=time.sleep):
    """Stop without homing/zeroing; verify register 7 and stable register 1.

    A holding servo can read a count or two apart, and a motor that has just hit a
    switch needs a moment to stop. Read again for up to SETTLE_S until two readings
    in a row show zero velocity and agree within VB6's 5 counts, or until
    HOLDING_READS readings in a row look like a servo holding its place: all
    within 5 counts, with velocity never above HOLDING_VELOCITY and not constant.

    Quicksilver register 7 contains two signed velocity words, each filtered from
    the encoder. A steady nonzero velocity is motion even if the position looks
    still. Of a holding servo's readings, the last two that differ in velocity are kept.
    Preserve a failed acknowledgement even if a fallback halt appears to work.
    """
    observations, errors = [], []
    try:
        motor.stop(axis)
    except Exception as exc:
        errors.append(f"Stop acknowledgement: {exc}")
        try:
            motor.halt(axis)
        except Exception as fallback:
            errors.append(f"Fallback halt acknowledgement: {fallback}")
    try:
        readings = [_stop_sample(motor, axis)]
        for _ in range(round(SETTLE_S / .05)):
            sleep(.05)
            readings = [*readings, _stop_sample(motor, axis)][-HOLDING_READS:]
            first, second = readings[-2:]
            stopped = first[1] == second[1] == 0 and abs(first[0] - second[0]) < POSITION_JITTER
            if not stopped and (holding := _holding_pair(readings)):
                (first, second), stopped = holding, True
            if stopped:
                break
        observations.extend({"position_raw": position, "velocity_register": velocity}
                            for position, velocity in (first, second))
        if not stopped:
            positions = [position for position, _ in readings]
            speeds = [word for _, velocity in readings for word in _velocity_words(velocity)]
            raise HardwareSafetyError(
                "Lift stop readback still shows motion. "
                f"Last {len(readings)} readings: position {min(positions)} to {max(positions)}, "
                f"velocity {min(speeds)} to {max(speeds)}.")
    except Exception as exc:
        errors.append(f"Stopped readback: {exc}")
    return observations, "; ".join(errors)


def _velocity_words(register):
    """Register 7: velocity after the first filter (high word) and the second (low word)."""
    return tuple(word - 0x10000 if word & 0x8000 else word
                 for word in ((register >> 16) & 0xFFFF, register & 0xFFFF))


def _holding_pair(readings):
    """Return the last two readings that differ in velocity if a servo is holding its place."""
    positions = [position for position, _ in readings]
    if (len(readings) < HOLDING_READS or max(positions) - min(positions) >= POSITION_JITTER
            or any(abs(word) > HOLDING_VELOCITY for _, velocity in readings for word in _velocity_words(velocity))):
        return None
    changed = [reading for reading in readings if reading[1] != readings[-1][1]]
    return (changed[-1], readings[-1]) if changed else None


def samples_show_stopped(samples):
    """Recheck the two readings verify_stopped_in_place saved for a stopped axis."""
    return (len(samples) == 2
            and all(type(sample[key]) is int for sample in samples for key in ('position_raw', 'velocity_register'))
            and abs(samples[0]['position_raw'] - samples[1]['position_raw']) < POSITION_JITTER
            and (samples[0]['velocity_register'] == 0
                 or samples[0]['velocity_register'] != samples[1]['velocity_register'])
            and all(abs(word) <= HOLDING_VELOCITY for sample in samples
                    for word in _velocity_words(sample['velocity_register'])))


def _stop_sample(motor, axis):
    sample = motor.read_registers(axis, (1, 7))
    if len(sample) != 2 or any(isinstance(v, bool) or not isinstance(v, int) or not -(2**31) <= v < 2**31 for v in sample):
        raise HardwareSafetyError("Motor stop telemetry is incomplete or invalid.")
    return sample


def _finish(motor, axis, store, token, profile, operation, observations, error, *, recovery=False):
    cleanup, cleanup_error = verify_stopped_in_place(motor, axis)
    record = MotorDiagnosticRecord("motion-" + uuid.uuid4().hex, operation,
        datetime.now(timezone.utc).isoformat(), tuple(observations), tuple(cleanup),
        error, cleanup_error, not cleanup_error,
        schema="rapidpy.motion.diagnostic_recovery.v1" if recovery else "rapidpy.motion.diagnostic.v1", station_profile=profile)
    publish_diagnostic_record(store, record, family="motion")
    if token is not None:
        store.finish(token, profile, record)
    if cleanup_error:
        raise HardwareSafetyError(f"Motor diagnostic stop recovery remains unverified: {cleanup_error}")
    return record


@contextmanager
def motor_diagnostic_operation(motor, axis, operation, profile, *, store=None):
    store = store if store is not None else HardwareSafetyStore(default_safety_path())
    axis = copy.deepcopy(axis)
    with store.operation_lease():
        token = store.begin("motion_diagnostic", operation, profile)
        # Use the persisted strict JSON snapshots for immutable evidence.
        state = store.pending(profile)
        operation, profile = state["plan"], state["profile"]
        observations, error = [], ""
        try:
            yield observations
        except BaseException as exc:
            error = str(exc)
            raise
        finally:
            _finish(motor, axis, store, token, profile, operation, observations, error)


def recover_motor_diagnostic(motor, axis, profile, *, store=None):
    store = store if store is not None else HardwareSafetyStore(default_safety_path())
    with store.operation_lease():
        pending = store.pending()
        if pending is not None and pending['family'] != 'motion_diagnostic':
            raise HardwareSafetyError("Recover the unfinished operation in its original main app or diagnostic helper.")
        if pending is not None:
            pending = store.pending(profile)
        else:
            store.begin('motion_diagnostic', {'action': 'verify_stopped_in_place'}, profile)
            pending = store.pending(profile)
        return _finish(motor, copy.deepcopy(axis), store, pending['token'],
                       profile, pending['plan'],
                       [], '', recovery=True)


def finish_motor_axes(motor, axes, store, token, profile, operation, observations, error='', *, recovery=False):
    cleanup, errors = [], []
    for axis in axes:
        samples, failure = verify_stopped_in_place(motor, axis)
        cleanup.append({'axis': asdict(axis), 'readbacks': samples, 'error': failure})
        if failure:
            errors.append(f'{axis.name}: {failure}')
    cleanup_error = '; '.join(errors)
    record = MotorDiagnosticRecord('motion-' + uuid.uuid4().hex, operation,
        datetime.now(timezone.utc).isoformat(), tuple(observations), tuple(cleanup), error,
        cleanup_error, not cleanup_error, station_profile=profile,
        schema='rapidpy.motion.diagnostic_recovery.v1' if recovery else 'rapidpy.motion.diagnostic.v1')
    publish_diagnostic_record(store, record, family='motion')
    store.finish(token, profile, record)
    if cleanup_error:
        raise HardwareSafetyError(f'{error + "; " if error else ""}Motor diagnostic cleanup remains unverified: {cleanup_error}')
    return record


@contextmanager
def motor_axes_diagnostic_operation(motor, axes, operation, profile, *, store):
    axes = copy.deepcopy(axes)
    with store.operation_lease():
        token = store.begin('motion_diagnostic', operation, profile)
        pending = store.pending(profile)
        observations, error = [], ''
        try:
            yield observations
        except BaseException as exc:
            error = str(exc)
            raise
        finally:
            finish_motor_axes(motor, axes, store, token, pending['profile'], pending['plan'], observations, error)
