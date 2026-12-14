"""Ownership and crash recovery for standalone ADwin field diagnostics."""
from contextlib import contextmanager
import copy
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import uuid

from .hardware_safety import HardwareSafetyError, HardwareSafetyStore, default_safety_path, require_recoverable
from .adwin_af import AdwinBoardConfig, AdwinRelayInterlockError
from .relay_wiring import RelayWiring


def station_profile(controller):
    board = controller.board.profile()
    return {"adwin_board": board, "limits": asdict(controller.limits)}


@dataclass(frozen=True)
class AfDiagnosticRecord:
    treatment_id: str
    sample_id: str
    run_id: str
    operation: dict
    timestamp_iso: str
    error: str
    cleanup_error: str
    safe_state_confirmed: bool
    observations: tuple = ()
    simulated: bool = False
    schema: str = "rapidpy.af.diagnostic.v1"

    def to_dict(self):
        return asdict(self)


def _record(operation, error, cleanup_error, *, recovery=False, observations=()):
    return AfDiagnosticRecord("af-" + uuid.uuid4().hex, "diagnostic", "", operation,
                              datetime.now(timezone.utc).isoformat(), error, cleanup_error,
                              not cleanup_error, observations=tuple(observations),
                              schema="rapidpy.af.diagnostic_recovery.v1" if recovery else "rapidpy.af.diagnostic.v1")


def publish_diagnostic_record(store, record, *, family="af"):
    if family not in {"af", "motion", "station"} or not re.fullmatch(family + r"-[0-9a-f]{32}", record.treatment_id):
        raise HardwareSafetyError("Invalid AF diagnostic evidence identity.")
    folder = store.path.parent / "hardware_diagnostics" / record.treatment_id
    try:
        folder.mkdir(parents=True, exist_ok=False)
        path = folder / "record.json"
        payload = (json.dumps(record.to_dict(), indent=2, sort_keys=True, allow_nan=False) + "\n").encode("utf-8")
        held = family == 'station' and record.outputs_held and not record.error and not record.cleanup_error
        index = {"schema": f"rapidpy.{family}.diagnostic_artifact_index.v1",
                 "state": "held" if held else ("verified" if record.safe_state_confirmed else "unsafe"),
                 "artifacts": [{"relative_path": path.name, "sha256": hashlib.sha256(payload).hexdigest(), "required": True}]}
        for name, content in (("record.json", payload), ("artifact_index.json", (json.dumps(index, indent=2) + "\n").encode("utf-8"))):
            with (folder / name).open("xb") as handle:
                handle.write(content)
                handle.flush()
                os.fsync(handle.fileno())
    except (OSError, TypeError, ValueError) as exc:
        raise HardwareSafetyError(f"Cannot publish immutable AF diagnostic evidence: {exc}") from exc
    return folder


def _setup_options(operation):
    # The station profile stays pinned to the file on disk. The proposed
    # polarity is journaled before setup starts, including for retry after a crash.
    request = operation.get("initial_request", {})
    if (operation.get("action") == "manual_output" and request.get("action") == "wiring_setup_preflight"
            and request.get("amplifier_drive_off_attested") is True and "wiring" in request):
        return {"_setup_wiring": RelayWiring(**request["wiring"])}
    return {}


def _cutoff_evidence(controller):
    recovery = getattr(controller, "last_safe_field_recovery", None)
    if not isinstance(recovery, dict):
        return []
    return [item for item in recovery["observations"] if "physical_word" in item]


@contextmanager
def af_diagnostic_operation(controller, operation, *, store=None):
    """Journal before field I/O; always stop/zero/read back before release."""
    store = store if store is not None else HardwareSafetyStore(default_safety_path())
    with store.operation_lease():
        # A different app can publish wiring between worker preparation and
        # lease acquisition. Refuse before latching an obsolete profile.
        if isinstance(controller.board, AdwinBoardConfig) and controller.board.station_bound:
            controller.board.relay_wiring()
        with _leased_diagnostic(controller, operation, store) as observations:
            yield observations


@contextmanager
def _leased_diagnostic(controller, operation, store, *, setup=None):
    """Caller holds the operation lease through verification and publication."""
    profile = station_profile(controller)
    token = store.begin("af_diagnostic", operation, profile, sample_id="diagnostic")
    error = ""
    observations = []
    try:
        yield observations
    except BaseException as exc:
        error = f"{type(exc).__name__}: {exc}"
        raise
    finally:
        cleanup_error = ""
        try:
            options = _setup_options(operation)
            if setup is not None and not error and setup.confirmed is not None:
                options = {"_setup_wiring": setup.confirmed}
            controller.recover_safe_field(**options)
        except Exception as exc:
            cleanup_error = str(exc) or type(exc).__name__
        observations.extend(_cutoff_evidence(controller))
        record = _record(operation, error, cleanup_error, observations=observations)
        publish_diagnostic_record(store, record)
        store.finish(token, profile, record)
        if cleanup_error:
            raise HardwareSafetyError(f"AF diagnostic output recovery failed: {cleanup_error}")


def recover_af_diagnostic(controller, *, store=None):
    """Recover only this helper's original board; never boot/start a process."""
    store = store if store is not None else HardwareSafetyStore(default_safety_path())
    profile = station_profile(controller)
    with store.operation_lease():
        pending = store.pending()
        require_recoverable(pending)
        if pending is not None and pending["family"] != "af_diagnostic":
            raise HardwareSafetyError("Recover the unfinished main-app treatment from the main app.")
        if pending is not None:
            pending = store.pending(profile)
        error = ""
        try:
            controller.recover_safe_field(**_setup_options(pending["plan"] if pending else {}))
        except Exception as exc:
            error = str(exc) or type(exc).__name__
        record = _record(pending["plan"] if pending else {"action": "verify_outputs_off"}, "", error, recovery=True,
                         observations=_cutoff_evidence(controller))
        publish_diagnostic_record(store, record)
        if pending:
            store.finish(pending["token"], profile, record)
        if error:
            raise HardwareSafetyError(f"AF diagnostic recovery failed: {error}")
        return record


def pending_af_diagnostic(store=None):
    """The unfinished standalone ADwin diagnostic, or None (main-app treatments excluded)."""
    store = store if store is not None else HardwareSafetyStore(default_safety_path())
    pending = store.pending()
    return pending if pending is not None and pending["family"] == "af_diagnostic" else None


def recover_af_diagnostic_by_boot(controller, *, store=None):
    """Boot the original board, then verify its outputs are off.

    A boot interrupted by a USB drop or power loss leaves the operation pending,
    and a power-cycled board cannot answer until it is booted again, so
    ``recover_af_diagnostic`` (which never boots) cannot verify it. Booting the
    ADwin resets its DAC and digital outputs; the pending operation is closed
    only after ``recover_safe_field`` reads the outputs back as off. The latched
    hardware binding must match, even if the relay map changed.
    """
    store = store if store is not None else HardwareSafetyStore(default_safety_path())
    profile = station_profile(controller)
    with store.operation_lease():
        pending = store.pending()
        require_recoverable(pending)
        if pending is not None and pending["family"] != "af_diagnostic":
            raise HardwareSafetyError("Recover the unfinished main-app treatment from the main app.")
        if pending is None:
            raise HardwareSafetyError("No unfinished ADwin diagnostic to recover by reboot.")
        saved_profile = pending["profile"]
        saved_board = saved_profile.get("adwin_board", {})
        if saved_board.get("station_bound") and profile["adwin_board"].get("station_bound"):
            # Reboot recovery uses the board's current wiring for off. Retain
            # the original binding and both physical and logical observations.
            wiring_fields = {"wiring", "wiring_error", "axial_relay_mask", "trans_relay_mask"}
            def binding(snapshot):
                return dict(snapshot, adwin_board={key: value for key, value in snapshot["adwin_board"].items()
                                                  if key not in wiring_fields})
            if binding(saved_profile) != binding(profile):
                store.pending(profile)
        else:
            store.pending(profile)
        error, observations = "", []
        try:
            options = _setup_options(pending["plan"]) if saved_profile == profile else {}
            controller.boot_board(**options)
            wiring = options.get("_setup_wiring") or controller.board.output_wiring
            observations.append({"recovery_boot": controller.board.boot_file, "version": controller.test_version(),
                                 **wiring.evidence(wiring.safe_off_word)})
        except Exception as exc:
            error = f"boot: {exc}"
        if not error:
            try:
                controller.recover_safe_field(**options)
            except Exception as exc:
                error = str(exc) or type(exc).__name__
            observations.extend(_cutoff_evidence(controller))
        operation = dict(pending["plan"], recovered_by="explicit_board_boot")
        record = _record(operation, "", error, recovery=True, observations=observations)
        publish_diagnostic_record(store, record)
        store.finish(pending["token"], saved_profile, record, reboot_recovery=True)
        if error:
            raise HardwareSafetyError(f"ADwin reboot recovery failed: {error}")
        return record


class ManualAdwinDiagnostic:
    """Keep manual output functionality under one durable ownership lifetime."""
    def __init__(self, controller, *, store=None):
        self.controller = controller
        self.store = store if store is not None else HardwareSafetyStore(default_safety_path())
        self._profile = station_profile(controller)
        self._board, self._limits = copy.deepcopy(controller.board), copy.deepcopy(controller.limits)
        self._manager = None
        self._observations = None

    @property
    def active(self):
        return self._manager is not None

    def _operation(self, operation):
        return af_diagnostic_operation(self.controller, operation, store=self.store)

    def _initialize(self, operation):
        self.controller.recover_safe_field(**_setup_options(operation))

    def write(self, request, action):
        # Strict JSON validation precedes lease acquisition and physical I/O.
        snapshot = json.loads(json.dumps(request, allow_nan=False))
        if station_profile(self.controller) != self._profile:
            raise HardwareSafetyError("Manual diagnostic board settings changed; recover the original board before further output.")
        starting = self._manager is None
        if starting:
            operation = {"action": "manual_output", "initial_request": snapshot}
            manager = self._operation(operation)
            observations = manager.__enter__()
            self._manager, self._observations = manager, observations
        try:
            if starting:
                self._initialize(operation)
            result = action()
            self._observations.append({"request": snapshot, "result": result})
            return result
        except AdwinRelayInterlockError as exc:
            self._observations.append({"request": snapshot, "refused": str(exc)})
            if starting:
                self.close(type(exc), exc, exc.__traceback__)
            raise
        except BaseException as exc:
            self.close(type(exc), exc, exc.__traceback__)
            raise

    def observe(self, observation):
        if self._observations is not None:
            snapshot = json.loads(json.dumps(observation, allow_nan=False))
            self._observations.append(snapshot)

    def close(self, exc_type=None, exc=None, traceback=None):
        manager = self._manager
        if manager is None:
            return
        # Cleanup always addresses the original station even if an embedding
        # client has incorrectly mutated its controller in the meantime.
        self.controller.board, self.controller.limits = copy.deepcopy(self._board), copy.deepcopy(self._limits)
        try:
            manager.__exit__(exc_type, exc, traceback)
        finally:
            self._manager, self._observations = None, None
