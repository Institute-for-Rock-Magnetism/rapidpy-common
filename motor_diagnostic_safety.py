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


def verify_stopped_in_place(motor, axis, *, sleep=time.sleep):
    """Stop without homing/zeroing; verify register 7 and stable register 1.

    A holding servo can read a count or two apart, and a motor that has just hit a
    switch needs a moment to stop. Read again for up to SETTLE_S until two readings
    in a row show zero velocity and agree within VB6's 5 counts.

    Quicksilver register 7 contains two signed velocity words. A complete zero
    register proves both words zero; stationary position alone is insufficient.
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
        second = _stop_sample(motor, axis)
        for _ in range(round(SETTLE_S / .05)):
            first = second
            sleep(.05)
            second = _stop_sample(motor, axis)
            if first[1] == second[1] == 0 and abs(first[0] - second[0]) < POSITION_JITTER:
                break
        observations.extend({"position_raw": position, "velocity_register": velocity}
                            for position, velocity in (first, second))
        if first[1] != 0 or second[1] != 0 or abs(first[0] - second[0]) >= POSITION_JITTER:
            raise HardwareSafetyError("Lift stop readback still shows motion.")
    except Exception as exc:
        errors.append(f"Stopped readback: {exc}")
    return observations, "; ".join(errors)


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
