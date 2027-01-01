"""A queue owns its outputs across individually recoverable native stages.

This journal is independent of measurement destinations. Immutable, linked stage
events survive crashes; completing a treatment never clears the queue's latch.
"""
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import json
import os
import threading
import uuid

from .af_relay_settings import RELAY_WIRING_CHANGED, has_legacy_relay_profile
from .hardware_safety import HardwareSafetyError, HardwareSafetyStore, _canonical, operation_owner, require_recoverable
from .motor_diagnostic_safety import samples_show_stopped
from .vacuum_diagnostic_safety import vacuum_output_evidence

STAGE_FAMILIES = frozenset({'pulse', 'rrm', 'af', 'arm', 'motion', 'acquisition', 'vacuum', 'field_outputs'})
QUEUE_CHECKS = frozenset({'vacuum_off_verified', 'motors_stopped_verified', 'field_outputs_off_verified'})
COOLER_TRANSITIONS = {
    'idle': {'enable_pending'},
    'enable_pending': {'on', 'off_pending'},
    'on': {'off_pending'},
    'off_pending': {'off_pending', 'off'},
    'off': set(),
}


@dataclass(frozen=True)
class QueueSafeStateRecord:
    vacuum_off_verified: bool
    motors_stopped_verified: bool
    field_outputs_off_verified: bool
    cleanup_errors: tuple[str, ...] = ()
    simulated: bool = False
    record_id: str = field(default_factory=lambda: uuid.uuid4().hex)

    @property
    def safe_state_confirmed(self):
        return (self.vacuum_off_verified is True and self.motors_stopped_verified is True
                and self.field_outputs_off_verified is True and not self.cleanup_errors
                and self.simulated is False)

    def to_dict(self):
        return dict(schema='rapidpy.queue_safe_state.v1', record_id=self.record_id,
            safe_state_confirmed=self.safe_state_confirmed, simulated=self.simulated,
            checks={name: getattr(self, name) for name in sorted(QUEUE_CHECKS)},
            cleanup_errors=list(self.cleanup_errors))


@dataclass(frozen=True)
class _VerifiedEvent:
    """What later steps need from an event whose whole earlier history was checked."""
    sha256: str
    stage_count: int
    depth: int
    previous: dict | None
    family: str
    contexts: dict


@dataclass(frozen=True)
class QueueVacuumHoldRecord:
    hold_acknowledged: bool
    raw_acknowledgements: tuple[str, ...]
    simulated: bool = False
    record_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    safe_state_confirmed: bool = field(default=False, init=False)

    def to_dict(self):
        return dict(schema='rapidpy.queue_vacuum_hold.v1', record_id=self.record_id,
            hold_acknowledged=self.hold_acknowledged, raw_acknowledgements=list(self.raw_acknowledgements),
            safe_state_confirmed=False, simulated=self.simulated)


def _verified_hold(record):
    return (isinstance(record, dict) and record.get('schema') == 'rapidpy.queue_vacuum_hold.v1'
        and record.get('hold_acknowledged') is True and record.get('simulated') is False
        and record.get('safe_state_confirmed') is False
        and isinstance(record.get('raw_acknowledgements'), list)
        and bool(record['raw_acknowledgements'])
        and all(isinstance(reply, str) and reply.strip() for reply in record['raw_acknowledgements']))


def _verified_pump_ready(record, profile):
    if not isinstance(record, dict):
        return False
    return (record.get('schema') == 'rapidpy.queue_vacuum_phase.v1'
        and record.get('operation') == 'pump_ready'
        and record.get('station_binding') == profile
        and record.get('pump_enabled') is True and record.get('valve_connected') is False
        and record.get('output_state_acknowledged') is True
        and record.get('safe_state_confirmed') is False and record.get('simulated') is False
        and vacuum_output_evidence(profile, 'pump_ready', record.get('command_evidence'),
                                   positive_off=bool(profile.get('mcc_outputs'))))


def _verified_vacuum_stage(stage):
    action = stage['plan'].get('action')
    record, profile = stage['record'], stage['profile']
    return (stage['family'] == 'vacuum' and (
        (action == 'enable' and _verified_hold(record)
         and (not profile.get('mcc_outputs') or (record.get('station_binding') == profile
             and vacuum_output_evidence(profile, 'enable', record.get('command_evidence')))))
        or (action == 'pump_ready' and _verified_pump_ready(record, profile))))


def verified_mcc_vacuum_off(profile, record):
    return (isinstance(record, dict) and record.get('schema') == 'rapidpy.queue_vacuum_release.v1'
            and record.get('station_binding') == profile
            and record.get('operation') == 'release' and not record.get('error')
            and record.get('safe_state_confirmed') is True and record.get('simulated') is False
            and record.get('output_state_acknowledged') is True
            and record.get('pump_enabled') is False and record.get('valve_connected') is False
            and vacuum_output_evidence(profile, 'release', record.get('command_evidence'), positive_off=True))


def _validate_queue_record(record):
    if (not isinstance(record, dict) or record.get('schema') != 'rapidpy.queue_safe_state.v1'
            or not isinstance(record.get('checks'), dict) or set(record['checks']) != QUEUE_CHECKS
            or any(type(value) is not bool for value in record['checks'].values())
            or not isinstance(record.get('cleanup_errors'), list)
            or any(not isinstance(error, str) for error in record['cleanup_errors'])):
        raise ValueError('queue release lacks explicit independent output verification')
    _token(record['record_id'])
    expected_safe = all(record['checks'].values()) and not record['cleanup_errors'] and record.get('simulated') is False
    if record.get('safe_state_confirmed') is not expected_safe or type(record.get('simulated')) is not bool:
        raise ValueError('queue safe-state evidence is inconsistent')


def _snapshot(value):
    return json.loads(_canonical(value))


def _token(value):
    if not isinstance(value, str) or len(value) != 32:
        raise ValueError('invalid queue identity')
    int(value, 16)
    if value != value.lower() or any(c not in '0123456789abcdef' for c in value):
        raise ValueError('invalid queue identity')


def _head(value):
    if value is None:
        return
    _token(value['id'])
    digest = value['sha256']
    if not isinstance(digest, str) or len(digest) != 64 or any(c not in '0123456789abcdef' for c in digest):
        raise ValueError('invalid queue evidence digest')


def _record_snapshot(record):
    snapshot = _snapshot(record.to_dict())
    if (not isinstance(snapshot, dict)
            or type(snapshot.get('safe_state_confirmed')) is not bool
            or type(snapshot.get('simulated')) is not bool
            or snapshot['safe_state_confirmed'] is not record.safe_state_confirmed
            or snapshot['simulated'] is not record.simulated):
        raise HardwareSafetyError('Queue evidence flags must be consistent physical booleans.')
    return snapshot


def validate_queue_state(state):
    """Called by every reader, including helpers which cannot operate a queue."""
    _token(state['token'])
    bindings = state['profile']['stage_profiles']
    if (not isinstance(bindings, dict) or not bindings or set(bindings) - STAGE_FAMILIES
            or any(not isinstance(value, dict) for value in bindings.values())):
        raise ValueError('invalid queue stage bindings')
    manual = state.get('manual_vacuum_off')
    if manual is not None:
        vacuum = bindings.get('vacuum', {})
        if (not vacuum.get('mcc_outputs') or manual['status'] not in {'pending', 'verified'}
                or (manual['status'] == 'verified' and not verified_mcc_vacuum_off(vacuum, manual['record']))):
            raise ValueError('Invalid manual MCC vacuum OFF evidence.')
    count = state['stage_count']
    if isinstance(count, bool) or not isinstance(count, int) or count < 0:
        raise ValueError('invalid queue stage count')
    _head(state['history_head'])
    cooler = state.get('cooler')
    wiring = state['profile'].get('resources', {}).get('af_cooler')
    if wiring is not None or cooler is not None:
        if (not isinstance(wiring, list) or len(wiring) != 3
                or any(type(value) is not int or value < 0 for value in wiring)
                or not isinstance(cooler, dict) or cooler.get('phase') not in COOLER_TRANSITIONS):
            raise ValueError('Invalid original queue cooler binding or state.')
        phase = cooler['phase']
        on, off = cooler.get('on_readback'), cooler.get('off_readback')
        if (type(on) not in (int, type(None)) or type(off) not in (int, type(None))
                or on not in (None, 1) or off not in (None, 0)
                or (phase == 'on' and on != 1) or (phase in {'idle', 'enable_pending'} and on is not None)
                or (phase == 'off') != (off == 0)
                or (state['status'] == 'verified' and phase not in {'idle', 'off'})):
            raise ValueError('The original queue cooler OFF readback is required for safe settlement.')
    settlement = {}
    if state['status'] == 'verified':
        record = state['record']
        _validate_queue_record(record)
        if (not isinstance(record, dict) or record.get('safe_state_confirmed') is not True
                or record.get('simulated') is not False):
            raise ValueError('queue lacks verified physical evidence')
        settlement = record.get('settlement', {})
        if not isinstance(settlement, dict):
            raise ValueError('invalid queue settlement')
    stage = state['stage']
    if settlement.get('outcome') == 'aborted' and (stage is None or stage['status'] != 'aborted'):
        raise ValueError('A verified queue abort requires its original aborted stage.')
    if stage is None:
        if count != 0 or state['history_head'] is not None:
            raise ValueError('missing queue stage')
        return
    _token(stage['token'])
    if (stage['family'] not in bindings or stage['status'] not in {'pending', 'verified', 'held', 'aborted'}
            or _canonical(stage['profile']) != _canonical(bindings[stage['family']])
            or not isinstance(stage['plan'], dict) or not isinstance(stage['sample_id'], str)
            or not isinstance(stage['run_id'], str) or count == 0):
        raise ValueError('invalid queue stage')
    datetime.fromisoformat(stage['started_at'])
    if stage['status'] == 'verified':
        record = stage['record']
        if (not isinstance(record, dict) or record.get('safe_state_confirmed') is not True
                or record.get('simulated') is not False or state['history_head'] is None):
            raise ValueError('queue stage lacks verified physical evidence')
        if (stage['family'] == 'vacuum' and stage['profile'].get('mcc_outputs')
                and not verified_mcc_vacuum_off(stage['profile'], record)):
            raise ValueError('queue MCC vacuum release lacks verified original output evidence')
    if stage['status'] == 'held' and (not _verified_vacuum_stage(stage) or state['history_head'] is None):
        raise ValueError('queue vacuum hold lacks native acknowledgement evidence')
    if stage['status'] == 'aborted':
        _validate_restart_shutdown(stage, state['profile'])
        if state['history_head'] is None:
            raise ValueError('Aborted stage lacks linked shutdown evidence.')
        if state['status'] == 'verified':
            if (settlement.get('outcome') != 'aborted' or settlement.get('stage_token') != stage['token']
                    or settlement.get('record_id') != stage['record']['record_id']):
                raise ValueError('Queue abort does not match its original shutdown evidence.')
    if state['status'] == 'verified' and stage['status'] not in {'verified', 'aborted'}:
        raise ValueError('queue was cleared with an unfinished stage')


def _validate_restart_shutdown(stage, profile):
    """A stopped axis alone cannot establish a completed interrupted-queue abort."""
    record = stage['record']
    bindings = profile['stage_profiles']
    attestation = record['shutdown_attestation']
    vacuum = record['vacuum_release']
    fields = record['field_record']
    samples = record['motor_observations']
    scope = record.get('scope', 'restart')
    closures = record.get('instrument_closures')
    if (scope not in {'live', 'restart'} or (scope == 'live'
            and (not isinstance(closures, dict) or closures['profile'] != profile['resources']['instruments']
                 or set(closures['closed']) != {'squid', 'susceptibility'}
                 or any(closures['closed'][name] is not True for name in closures['closed'])))):
        raise ValueError('Live abort requires closure of both original scientific instruments.')
    if (record['schema'] != 'rapidpy.queue_restart_containment.v1' or record['status'] != 'aborted'
            or record['stage_token'] != stage['token'] or record['stage_family'] != stage['family']
            or record['safe_state_confirmed'] is not False or record['simulated'] is not False or record['errors']
            or any(record[key] is not True for key in ('fields_off_verified', 'motors_stopped_verified',
                'motor_handles_closed', 'clearance_verified', 'vacuum_handle_closed'))
            or any(attestation[key] is not True for key in ('specimen_secured', 'empty_rod', 'work_area_clear'))
            or not isinstance(record['operator'], str) or not record['operator'].strip()
            or attestation['operator'] != record['operator']
            or fields['schema'] != 'rapidpy.queue_field_outputs.v1'
            or fields['safe_state_confirmed'] is not True or fields['simulated'] is not False
            or fields['station_profile'] != bindings['field_outputs']
            or set(samples) != set(bindings['motion']['axes'])
            or not all(samples_show_stopped(axis) for axis in samples.values())
            or vacuum['schema'] != 'rapidpy.queue_vacuum_release.v1' or vacuum['operation'] != 'release'
            or vacuum['safe_state_confirmed'] is not True or vacuum['simulated'] is not False
            or vacuum['station_binding'] != bindings['vacuum']
            or vacuum['valve_connected'] is not False or vacuum['pump_enabled'] is not False
            or vacuum['output_state_acknowledged'] is not True
            or vacuum['error'] or not vacuum_output_evidence(
                bindings['vacuum'], 'release', vacuum['command_evidence'], positive_off=True)):
        raise ValueError('Restart abort requires confirmed support, clearance, cutoff, OFF and transport closure.')
    _token(record['record_id'])


def restart_vacuum_off_acknowledged(commands):
    """Require known positive confirmations or explicit OFF state replies."""
    return vacuum_output_evidence({'port': True}, 'release', commands, positive_off=True)


class QueueSafetyStore(HardwareSafetyStore):
    def begin_queue(self, plan, profile, *, run_id=''):
        plan, profile = _snapshot(plan), _snapshot(profile)
        state = dict(schema=self.schema, status='pending', family='queue', token=uuid.uuid4().hex,
            owner=operation_owner('queue', plan, profile),
            plan=plan, profile=profile, sample_id='', run_id=run_id,
            started_at=datetime.now(timezone.utc).isoformat(), record=None,
            stage=None, stage_count=0, history_head=None)
        if 'af_cooler' in profile.get('resources', {}):
            state['cooler'] = dict(phase='idle')
        validate_queue_state(state)
        with self._locked():
            if self.pending():
                raise HardwareSafetyError('An unfinished hardware operation requires original-station recovery.')
            self._write(state)
        return state['token']

    def _queue(self, token, profile=None):
        state = self.pending(profile)
        if not state or state['family'] != 'queue' or state['token'] != token:
            raise HardwareSafetyError('Stale queue ownership token.')
        require_recoverable(state)
        return state

    def _record_cooler(self, token, wiring, phase, *, readback=None):
        with self._locked():
            state = self._queue(token)
            cooler = state.get('cooler')
            if (cooler is None or state['profile']['resources']['af_cooler'] != wiring
                    or phase not in COOLER_TRANSITIONS[cooler['phase']]):
                raise HardwareSafetyError('The original queue cooler state or MCC binding has changed.')
            if phase in {'on', 'off'}:
                cooler[phase + '_readback'] = readback
            elif readback is not None:
                raise HardwareSafetyError('Only a completed cooler command may record readback.')
            cooler.update(phase=phase, timestamp_iso=datetime.now(timezone.utc).isoformat())
            validate_queue_state(state)
            self._write(state)

    def begin_stage(self, token, family, plan, profile, *, sample_id='', run_id=''):
        plan, profile = _snapshot(plan), _snapshot(profile)
        with self._locked():
            state = self._queue(token)
            if state['stage'] and state['stage']['status'] in {'pending', 'aborted'}:
                raise HardwareSafetyError('The unfinished queue stage requires recovery before another stage can begin.')
            self.verify_history(state, latest_only=True)
            binding = state['profile']['stage_profiles'].get(family)
            if binding is None or _canonical(binding) != _canonical(profile):
                raise HardwareSafetyError('Queue stage does not match its original wiring/calibration binding.')
            stage_token = uuid.uuid4().hex
            state['stage'] = dict(token=stage_token, family=family, status='pending',
                plan=plan, profile=profile, sample_id=sample_id, run_id=run_id,
                started_at=datetime.now(timezone.utc).isoformat(), record=None)
            state['stage_count'] += 1
            validate_queue_state(state)
            self._write(state)
            return stage_token

    def _event_path(self, queue_token, event_id):
        _token(queue_token)
        _token(event_id)
        return self.path.parent / (self.path.name + '.queue-events') / queue_token / (event_id + '.json')

    def stage_event(self, queue_token, head):
        """Read a specific immutable event from a verified history link."""
        try:
            _head(head)
            payload = self._event_path(queue_token, head['id']).read_bytes()
            if hashlib.sha256(payload).hexdigest() != head['sha256']:
                raise ValueError('queue evidence checksum mismatch')
            event = json.loads(payload)
            if (event['schema'] != 'rapidpy.queue_stage.v1' or event['id'] != head['id']
                    or event['queue_token'] != queue_token):
                raise ValueError('queue evidence identity mismatch')
            return event
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise HardwareSafetyError('Queue evidence cannot be verified: ' + str(exc)) from exc

    def _publish_event(self, state, stage):
        event_id = uuid.uuid4().hex
        event = dict(schema='rapidpy.queue_stage.v1', id=event_id, queue_token=state['token'],
            stage_count=state['stage_count'], stage=stage, previous=state['history_head'])
        payload = _canonical(event)
        path = self._event_path(state['token'], event_id)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open('xb') as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            if os.name != 'nt':
                descriptor = os.open(path.parent, os.O_RDONLY)
                try:
                    os.fsync(descriptor)
                finally:
                    os.close(descriptor)
        except OSError as exc:
            raise HardwareSafetyError('Queue stage evidence could not be persisted: ' + str(exc)) from exc
        return dict(id=event_id, sha256=hashlib.sha256(payload).hexdigest())

    def verify_history(self, state, *, latest_only=False, full=False):
        """Validate every linked event before declaring the entire queue safe.

        Events are immutable and linked by checksum, so one that this store has
        checked back to the first is not read again while the queue runs. The
        newest event is always read. ``full`` reads them all, as finishing and
        recovering a queue do. Without this, every step of a long queue reread
        the whole history, and a 99-sample tray lost about 40 s per sample.
        """
        known = self._verified_events(state)
        if full:
            known.clear()
        head, seen, fresh = state['history_head'], set(), []
        expected_count = state['stage_count']
        if state['stage'] is not None and state['stage']['record'] is None:
            expected_count -= 1
        depth = 0
        while head is not None:
            try:
                _head(head)
                if head['id'] in seen:
                    raise ValueError('queue evidence cycle')
                seen.add(head['id'])
                checked = known.get(head['id']) if fresh else None
                if checked and checked.sha256 == head['sha256'] and checked.stage_count == expected_count:
                    depth, expected_count = checked.depth, 0
                    break
                event = self.stage_event(state['token'], head)
                count = event['stage_count']
                if type(count) is not int or count < 1 or count != expected_count:
                    raise ValueError('queue evidence stage count mismatch')
                event_state = dict(state, status='pending', stage=event['stage'], stage_count=count,
                    history_head=head)
                validate_queue_state(event_state)
                if not fresh and state['stage']['record'] is not None and _canonical(event['stage']) != _canonical(state['stage']):
                    raise ValueError('latest queue evidence does not match the latched stage')
                if latest_only:
                    return 1
                fresh.append((head, event))
                head = event['previous']
                if head is not None:
                    _head(head)
                    prior = known.get(head['id'])
                    if prior and prior.sha256 == head['sha256']:
                        prior_count = prior.stage_count
                    else:
                        prior_payload = self._event_path(state['token'], head['id']).read_bytes()
                        prior_count = json.loads(prior_payload)['stage_count']
                    if prior_count not in {count, count - 1}:
                        raise ValueError('queue evidence stages are missing or reordered')
                    if prior_count == count - 1:
                        expected_count -= 1
            except (OSError, ValueError, KeyError, TypeError) as exc:
                raise HardwareSafetyError('Queue evidence cannot be verified: ' + str(exc)) from exc
        if expected_count not in {0, 1}:
            raise HardwareSafetyError('Queue evidence history is incomplete.')
        for head, event in reversed(fresh):  # Only after the whole chain passed.
            depth += 1
            stage = event['stage']
            known[head['id']] = _VerifiedEvent(head['sha256'], event['stage_count'], depth, event['previous'],
                stage['family'], {key: value for key, value in (stage['record'] or {}).items() if key.endswith('_context')})
        return depth

    def _verified_events(self, state):
        """Events of this queue that this store has already checked back to the first."""
        token, profile = state['token'], state['profile']
        cached = getattr(self, '_verified_history', None)
        if cached is None or cached[0] != token or cached[1] != profile:
            cached = self._verified_history = (token, profile, {})
        return cached[2]

    def latest_transfer_context(self, token):
        """Read transfer identity from the original pending plan or linked evidence.

        This never treats a pending motion intent as a completed physical phase.
        Consumers must validate the typed context and obtain fresh support checks.
        """
        return self._latest_context(token, 'transfer_context')

    def latest_holder_context(self, token):
        """Read the distinct blank-holder pose without replacing specimen identity."""
        return self._latest_context(token, 'holder_context')

    def latest_reference_context(self, token):
        """Read the original live station reference from verified linked evidence."""
        return self._latest_context(token, 'reference_context')

    def latest_field_context(self, token):
        """A later field treatment consumes an earlier off-state proof."""
        return self._latest_context(token, 'field_context', invalidating_families={'af', 'arm', 'pulse', 'rrm'})

    def latest_operator_context(self, token):
        """Read acknowledged tray orientation from the full verified queue history."""
        return self._latest_context(token, 'operator_context')

    def _latest_context(self, token, key, *, invalidating_families=()):
        state = self._queue(token)
        self.verify_history(state)
        stage = state['stage']
        if stage and stage['status'] == 'pending' and key in stage['plan']:
            context = _snapshot(stage['plan'][key])
            if not isinstance(context, dict):
                raise HardwareSafetyError('Queue transfer context is malformed.')
            context['phase'] = 'unverified'
            return context
        head = state['history_head']
        events = self._verified_events(state)
        while head:
            event = events[head['id']]
            if event.family in invalidating_families:
                raise HardwareSafetyError('Verify participating field outputs off again after the latest treatment.')
            context = event.contexts.get(key)
            if context is not None:
                context = _snapshot(context)
                if not isinstance(context, dict):
                    raise HardwareSafetyError('Queue transfer context is malformed.')
                if stage and stage['status'] == 'pending':
                    context['phase'] = 'unverified'
                return context
            head = event.previous
        return None

    def finish_stage(self, token, stage_token, profile, record):
        snapshot = _record_snapshot(record)
        with self._locked():
            state = self._queue(token)
            stage = state['stage']
            if not stage or stage['status'] != 'pending' or stage['token'] != stage_token:
                raise HardwareSafetyError('Stale queue stage token.')
            if _canonical(stage['profile']) != _canonical(profile):
                raise HardwareSafetyError('Queue stage wiring/calibration changed; original-station recovery is required.')
            stage['record'] = snapshot
            if record.safe_state_confirmed is True and record.simulated is False:
                stage['status'] = 'verified'
            elif _verified_vacuum_stage(stage):
                stage['status'] = 'held'
            state['history_head'] = self._publish_event(state, stage)
            validate_queue_state(state)
            self._write(state)

    def record_manual_vacuum_off(self, token, binding, record=None):
        """Journal a panel OFF under the exclusive station lease."""
        with self._locked():
            state = self._queue(token)
            profile = state['profile']
            vacuum = profile['stage_profiles'].get('vacuum', {})
            if (profile.get('helper') != 'rapid_main_queue' or not binding.get('mcc_outputs')
                    or profile.get('resources', {}).get('vacuum') != binding
                    or any(vacuum.get(key) != value for key, value in binding.items())):
                raise HardwareSafetyError('Restore the original queue vacuum wiring before switching outputs OFF.')
            if record is None:
                self.verify_history(state, latest_only=True)
                state['manual_vacuum_off'] = dict(status='pending', record=None)
            else:
                if state.get('manual_vacuum_off', {}).get('status') != 'pending':
                    raise HardwareSafetyError('Journal the manual vacuum OFF before recording evidence.')
                snapshot = _record_snapshot(record)
                verified = verified_mcc_vacuum_off(vacuum, snapshot)
                state['manual_vacuum_off'] = dict(status='verified' if verified else 'pending', record=snapshot)
                stage = state['stage']
                if verified and stage and stage['family'] == 'vacuum' and stage['status'] in {'pending', 'held'}:
                    stage.update(status='verified', record=snapshot)
                    state['history_head'] = self._publish_event(state, stage)
            validate_queue_state(state)
            self._write(state)

    def finish_queue(self, token, profile, record):
        snapshot = _record_snapshot(record)
        try:
            _validate_queue_record(snapshot)
        except (ValueError, KeyError, TypeError) as exc:
            raise HardwareSafetyError(str(exc)) from exc
        with self._locked():
            state = self._queue(token, profile)
            if state['stage'] and state['stage']['status'] != 'verified':
                raise HardwareSafetyError('Queue cannot finish before its active stage is verified.')
            self.verify_history(state, full=True)
            state['record'] = snapshot
            if record.safe_state_confirmed is True and record.simulated is False:
                state['status'] = 'verified'
            validate_queue_state(state)
            self._write(state)

    def finish_interrupted_queue(self, token, stage_token, profile, record):
        """Publish the aborted stage and safe root in the same atomic snapshot."""
        snapshot = _record_snapshot(record)
        with self._locked():
            state = self._queue(token, profile)
            stage = state['stage']
            if (not stage or stage['status'] != 'pending' or stage['token'] != stage_token
                    or not stage['record'] or stage['record'].get('status') != 'release_ready'
                    or stage['record'].get('record_id') != snapshot.get('record_id')
                    or stage['record'].get('shutdown_attestation') != snapshot.get('shutdown_attestation')):
                raise HardwareSafetyError('Original restart shutdown release intent is required.')
            ready = stage['record']
            if any(ready.get(key) != snapshot.get(key) for key in ('field_record', 'fields_off_verified',
                    'motor_observations', 'motors_stopped_verified', 'clearance_verified', 'stage_token', 'scope')):
                raise HardwareSafetyError('Restart shutdown evidence changed after authorizing OFF.')
            self.verify_history(state, full=True)
            stage.update(status='aborted', record=snapshot)
            try:
                _validate_restart_shutdown(stage, profile)
            except (ValueError, KeyError, TypeError) as exc:
                raise HardwareSafetyError(str(exc)) from exc
            root = QueueSafeStateRecord(True, True, True).to_dict()
            root['settlement'] = dict(outcome='aborted', stage_token=stage_token, record_id=snapshot['record_id'])
            state.update(status='verified', record=root, history_head=self._publish_event(state, stage))
            validate_queue_state(state)
            self._write(state)


class QueueWorkflowSession:
    """An OS lease plus an exclusive worker capability for borrowed treatments."""
    def __init__(self, store, token, lease, *, recovering=False):
        self.store, self.token, self._lease = store, token, lease
        self.is_recovery = recovering
        self._lock = threading.RLock()
        self._owner = None
        self._depth = 0
        self.child_store = QueueStageStore(self)

    @classmethod
    def start(cls, store, plan, profile, *, run_id=''):
        lease = store.operation_lease()
        lease.__enter__()
        try:
            token = store.begin_queue(plan, profile, run_id=run_id)
            return cls(store, token, lease)
        except BaseException:
            lease.__exit__(None, None, None)
            raise

    @classmethod
    def recover(cls, store, profile):
        lease = store.operation_lease()
        lease.__enter__()
        try:
            state = store.pending(profile)
            if not state or state['family'] != 'queue':
                raise HardwareSafetyError('No matching unfinished queue exists.')
            store.verify_history(state, full=True)
            return cls(store, state['token'], lease, recovering=True)
        except BaseException:
            lease.__exit__(None, None, None)
            raise

    @contextmanager
    def claim(self):
        if not self._lock.acquire(blocking=False):
            raise HardwareSafetyError('Another queue worker still owns native I/O.')
        try:
            if self._lease is None:
                raise HardwareSafetyError('Queue ownership has already been released.')
            self.store._queue(self.token)
            self._owner = threading.get_ident()
            self._depth += 1
            try:
                yield self.child_store
            finally:
                self._depth -= 1
                if not self._depth:
                    self._owner = None
        finally:
            self._lock.release()

    def release(self):
        """Release only after the driver has stopped; the journal stays latched."""
        if not self._lock.acquire(blocking=False):
            raise HardwareSafetyError('Cannot release ownership while a queue worker is live.')
        try:
            if self._depth:
                raise HardwareSafetyError('Cannot release ownership inside a native queue claim.')
            if self._lease is not None:
                self._lease.__exit__(None, None, None)
                self._lease = None
        finally:
            self._lock.release()

    @contextmanager
    def claim_verified_finish(self, record):
        """Settle an acknowledged finish only; child I/O remains unavailable."""
        if not self._lock.acquire(blocking=False):
            raise HardwareSafetyError('Another queue worker still owns terminal settlement.')
        try:
            if self._lease is None:
                raise HardwareSafetyError('Queue ownership has already been released.')
            state = self.store.read()
            if (not state or state['family'] != 'queue' or state['token'] != self.token
                    or state['status'] != 'verified' or state['record'] != _record_snapshot(record)):
                raise HardwareSafetyError('The exact original verified queue finish is required for settlement.')
            self.store.verify_history(state, full=True)
            self._owner = threading.get_ident()
            self._depth += 1
            try:
                yield self.child_store
            finally:
                self._depth -= 1
                if not self._depth:
                    self._owner = None
        finally:
            self._lock.release()


class QueueStageStore:
    """Treatment store adapter; only the current claimed worker may borrow it."""
    def __init__(self, session):
        self.session = session

    @property
    def path(self):
        """Original journal location for evidence publishers; never a new latch."""
        return self.session.store.path

    def _owned(self):
        if self.session._lease is None or self.session._owner != threading.get_ident():
            raise HardwareSafetyError('A native queue worker claim is required before stage I/O.')

    @contextmanager
    def operation_lease(self):
        self._owned()
        with self.session.claim():
            yield

    def begin(self, family, plan, profile, *, sample_id='', run_id=''):
        self._owned()
        return self.session.store.begin_stage(self.session.token, family, plan, profile,
            sample_id=sample_id, run_id=run_id)

    def finish(self, token, profile, record):
        self._owned()
        self.session.store.finish_stage(self.session.token, token, profile, record)

    def record_cooler(self, wiring, phase, *, readback=None):
        self._owned()
        if self.session.is_recovery and phase in {'enable_pending', 'on'}:
            raise HardwareSafetyError('Queue recovery may only turn the original cooler off.')
        self.session.store._record_cooler(self.session.token, wiring, phase, readback=readback)

    def pending(self, profile=None):
        state = self.session.store._queue(self.session.token)
        if self.session._owner != threading.get_ident():
            return state
        stage = state['stage']
        if not stage or stage['status'] in {'verified', 'held'}:
            return None
        if profile is not None and _canonical(profile) != _canonical(stage['profile']):
            if has_legacy_relay_profile(stage['profile']):
                raise HardwareSafetyError(RELAY_WIRING_CHANGED)
            raise HardwareSafetyError('Restore the original queue stage wiring/calibration before recovery.')
        return _snapshot(stage)
