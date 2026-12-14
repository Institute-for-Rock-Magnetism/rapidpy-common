"""Durable treatment latch; an interrupted operation must survive restart.

The file is independent of measurement/configuration destinations. A short
OS file lock serializes transactions across processes; hardware waits never
hold that lock. Only the operation token and matching station profile can
publish verified completion. Corrupt state is an error, never an empty latch.
"""
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import threading
import uuid

from .af_relay_settings import RELAY_WIRING_CHANGED, has_legacy_relay_profile
from .relay_wiring import load_relay_wiring, relay_wiring_path


class HardwareSafetyError(RuntimeError):
    pass


def _canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")


def default_safety_path():
    # Explicit override is for isolated test/deployment environments, not an
    # operator setting. Changing RAPID_CONFIG or data_dir cannot reset a latch.
    override = os.environ.get("RAPID_SAFETY_STATE")
    return Path(override) if override else Path.home() / ".rapid" / "hardware_safety.json"


_snapshot_locks = {}
_snapshot_locks_guard = threading.Lock()


def _same_station_profile(state, profile):
    saved = state["profile"]
    if _canonical(saved) == _canonical(profile):
        return True
    if state["family"] == "af_diagnostic" and isinstance(saved.get("adwin_board"), dict):
        old_board = saved["adwin_board"]
        new_board = profile.get("adwin_board")
        if isinstance(new_board, dict) and "wiring" not in old_board:
            # Older diagnostic journals have the same board, process and
            # masks but no station wiring metadata. Recovery only clears outputs.
            legacy_board = {key: value for key, value in new_board.items()
                            if key not in {"wiring", "station_bound", "wiring_error"}}
            return _canonical(saved) == _canonical(dict(profile, adwin_board=legacy_board))
    return False


def _relay_wiring_recovery_error(family, saved, profile, *, check_file=False):
    if family == "queue":
        saved = saved.get("stage_profiles", {}).get("af", saved)
        profile = profile.get("stage_profiles", {}).get("af", profile)
    old_board = saved.get("adwin_board") or {}
    current_board = profile.get("adwin_board") or {}
    if "relay_wiring" not in saved and "wiring" not in old_board:
        return None
    old = saved.get("relay_wiring", old_board.get("wiring"))
    current = profile.get("relay_wiring", current_board.get("wiring"))
    invalid = current_board.get("wiring_error", "")
    if check_file and (old_board.get("station_bound") or isinstance(saved.get("relay_wiring"), dict)):
        try:
            current = load_relay_wiring(old_board).to_dict()
            invalid = ""
        except ValueError as exc:
            current, invalid = None, str(exc)
    if _canonical(old) == _canonical(current) and invalid == old_board.get("wiring_error", ""):
        return None
    if old is None and current is None and not invalid:
        return None

    def roles(wiring):
        assigned = wiring.get("roles") if isinstance(wiring, dict) else None
        if not assigned:
            return "unavailable"
        return ", ".join(f"bit {bit}={role}" for bit, role in enumerate(assigned)) + (
            f" (active-low bits {wiring.get('active_low', [])})")

    current_roles = f"unavailable (invalid file: {invalid})" if invalid else roles(current)
    if family == "af_diagnostic":
        recovery = "Restore the original file, or use Recover with reboot in the ADwin tester to verify outputs off."
    else:
        recovery = "Restore the original wiring file and recover from RAPID main."
    return HardwareSafetyError(
        f"Relay wiring file {relay_wiring_path()} changed. Saved roles: {roles(old)}. "
        f"Current roles: {current_roles}. {recovery}"
    )


def _snapshot_lock(path):
    """Serialize only local snapshot handles/replacement, across store instances."""
    key = os.path.normcase(str(Path(path).resolve()))
    with _snapshot_locks_guard:
        return _snapshot_locks.setdefault(key, threading.RLock())


def _replace_snapshot(source, destination):
    """Retry the same durable bytes briefly for Windows reader/sharing contention."""
    waits = (.01, .02, .04, .08, .16)
    for attempt in range(len(waits) + 1):
        try:
            os.replace(source, destination)
            return
        except OSError as exc:
            if (os.name != 'nt' or getattr(exc, 'winerror', None) not in {5, 32, 33}
                    or attempt == len(waits)):
                raise
            # Bounded file publication only; never repeat a hardware operation.
            threading.Event().wait(waits[attempt])


class HardwareSafetyStore:
    schema = "rapidpy.hardware_safety.v1"

    def __init__(self, path):
        self.path = Path(path)

    @contextmanager
    def _locked(self, suffix=".lock"):
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            handle = self.path.with_suffix(self.path.suffix + suffix).open("a+b")
        except OSError as exc:
            raise HardwareSafetyError(f"Cannot access hardware safety transaction lock: {exc}") from exc
        with handle:
            handle.seek(0, os.SEEK_END)
            if handle.tell() == 0:
                handle.write(b"\0")
                handle.flush()
            handle.seek(0)
            try:
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                raise HardwareSafetyError("Another process is updating the hardware safety latch.") from exc
            try:
                yield
            finally:
                handle.seek(0)
                if os.name == "nt":
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)

    @contextmanager
    def operation_lease(self):
        """OS-owned lifetime lease, automatically released after a crash.

        A second process may inspect the durable latch, but cannot recover
        while its owner is still treating/recovering the instrument. This is
        separate from the short transaction lock used by begin/finish.
        """
        with self._locked(".operation.lock"):
            yield

    def read(self):
        try:
            with _snapshot_lock(self.path):
                with self.path.open('rb') as handle:
                    payload = handle.read()
            # Parse after closing the snapshot; all schema/hash/history checks remain.
            envelope = json.loads(payload.decode('utf-8'), parse_constant=lambda value: (_ for _ in ()).throw(ValueError(value)))
            state = envelope["state"]
            if envelope["sha256"] != hashlib.sha256(_canonical(state)).hexdigest():
                raise ValueError("checksum mismatch")
            if (state["schema"] != self.schema or state["status"] not in {"pending", "verified"}
                    or state["family"] not in {"pulse", "rrm", "af", "arm", "af_diagnostic", "motion_diagnostic", "station_diagnostic", "queue"}
                    or not isinstance(state["token"], str) or len(state["token"]) != 32
                    or not isinstance(state["profile"], dict) or not isinstance(state["plan"], dict)):
                raise ValueError("unsupported or incomplete state")
            int(state["token"], 16)
            if not isinstance(state["sample_id"], str) or not isinstance(state["run_id"], str):
                raise ValueError("invalid specimen/run identity")
            datetime.fromisoformat(state["started_at"])
            if state['family'] == 'queue':
                from .queue_safety import validate_queue_state
                validate_queue_state(state)
            if state["status"] == "verified" and (not isinstance(state["record"], dict)
                    or state["record"].get("safe_state_confirmed") is not True
                    or state["record"].get("simulated") is not False):
                raise ValueError("verified state lacks physical safe-state evidence")
            return state
        except FileNotFoundError:
            return None
        except (OSError, ValueError, TypeError, KeyError) as exc:
            raise HardwareSafetyError(f"Hardware safety state cannot be verified ({self.path}): {exc}") from exc

    def _write(self, state):
        temporary = self.path.with_name(self.path.name + ".tmp-" + uuid.uuid4().hex)
        payload = {"state": state, "sha256": hashlib.sha256(_canonical(state)).hexdigest()}
        try:
            with temporary.open("x", encoding="utf-8") as handle:
                json.dump(payload, handle, sort_keys=True, indent=2, allow_nan=False)
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            with _snapshot_lock(self.path):
                _replace_snapshot(temporary, self.path)
            if os.name != "nt":
                descriptor = os.open(self.path.parent, os.O_RDONLY)
                try:
                    os.fsync(descriptor)
                finally:
                    os.close(descriptor)
        except (OSError, ValueError, TypeError) as exc:
            raise HardwareSafetyError(f"Cannot persist hardware safety state: {exc}") from exc
        finally:
            if temporary.exists():
                temporary.unlink()

    def begin(self, family, plan, profile, *, sample_id="", run_id=""):
        if family not in {"pulse", "rrm", "af", "arm", "af_diagnostic", "motion_diagnostic", "station_diagnostic"}:
            raise HardwareSafetyError("Unsupported treatment safety family.")
        # Round-trip makes a detached, strict JSON snapshot before file I/O.
        plan, profile = json.loads(_canonical(plan)), json.loads(_canonical(profile))
        with self._locked():
            prior = self.read()
            if prior and prior["status"] == "pending":
                if has_legacy_relay_profile(prior["profile"]):
                    raise HardwareSafetyError(RELAY_WIRING_CHANGED)
                raise HardwareSafetyError("An unfinished hardware treatment requires verified recovery.")
            token = uuid.uuid4().hex
            self._write(dict(schema=self.schema, status="pending", family=family, token=token,
                             plan=plan, profile=profile, sample_id=sample_id, run_id=run_id,
                             started_at=datetime.now(timezone.utc).isoformat(), record=None))
            return token

    def finish(self, token, profile, record, *, reboot_recovery=False):
        snapshot = record.to_dict()
        with self._locked():
            state = self.read()
            if not state or state["status"] != "pending" or state["token"] != token:
                raise HardwareSafetyError("Stale hardware safety operation token.")
            if state['family'] == 'queue':
                raise HardwareSafetyError('Queue ownership must be completed through its coordinator after all participating outputs are verified.')
            if not reboot_recovery:
                wiring_error = _relay_wiring_recovery_error(state["family"], state["profile"], profile, check_file=True)
                if wiring_error:
                    raise wiring_error
            if not _same_station_profile(state, profile):
                if has_legacy_relay_profile(state["profile"]):
                    raise HardwareSafetyError(RELAY_WIRING_CHANGED)
                raise HardwareSafetyError("Station wiring/calibration changed; the original station must be recovered.")
            state["record"] = snapshot
            # Strict booleans prevent truthy strings/mocks from clearing it.
            if record.safe_state_confirmed is True and record.simulated is False:
                state["status"] = "verified"
            state["updated_at"] = datetime.now(timezone.utc).isoformat()
            self._write(state)

    def join_diagnostic_resource(self, token, name, binding):
        """Persist a newly participating station resource before its first I/O.

        Existing bindings can never be replaced, including after a crash. This
        is limited to the held-vacuum/lift station lifecycle, not treatments.
        """
        if name not in {'lift', 'vacuum'}:
            raise HardwareSafetyError('Unsupported station diagnostic resource.')
        binding = json.loads(_canonical(binding))
        with self._locked():
            state = self.read()
            if not state or state['status'] != 'pending' or state['token'] != token or state['family'] != 'station_diagnostic':
                raise HardwareSafetyError('Stale station diagnostic resource token.')
            resources = state['profile'].get('resources')
            if not isinstance(resources, dict):
                raise HardwareSafetyError('Station diagnostic resource profile is invalid.')
            if name in resources and _canonical(resources[name]) != _canonical(binding):
                raise HardwareSafetyError('The original station resource binding cannot be changed while outputs are held.')
            resources[name] = binding
            self._write(state)
            return json.loads(_canonical(state['profile']))

    def pending(self, profile=None):
        state = self.read()
        if not state or state["status"] == "verified":
            return None
        if profile is not None:
            wiring_error = _relay_wiring_recovery_error(state["family"], state["profile"], profile, check_file=True)
            if wiring_error:
                raise wiring_error
            if not _same_station_profile(state, profile):
                if has_legacy_relay_profile(state["profile"]):
                    raise HardwareSafetyError(RELAY_WIRING_CHANGED)
                raise HardwareSafetyError("Station wiring/calibration changed; restore the latched station profile before recovery.")
        return state
