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
import sys
import threading
import time
import uuid

from .af_relay_settings import RELAY_WIRING_CHANGED, has_legacy_relay_profile
from .relay_wiring import load_relay_wiring, relay_wiring_path


#: XYZ Control only drives motors, so the USB-234 tester may switch the rod
#: vacuum and cooling air beside it. Every other app needs the instrument alone.
VALVE_SHARING_APP = "xyz_control"
_BUSY_LATCH = "Another process is updating the hardware safety latch."


class HardwareSafetyError(RuntimeError):
    pass


def _windows_creation_time(pid):
    """Return the exact creation FILETIME, or None for an exited process."""
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.GetProcessTimes.argtypes = (wintypes.HANDLE,) + (ctypes.POINTER(wintypes.FILETIME),) * 4
    kernel.GetProcessTimes.restype = wintypes.BOOL
    kernel.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
    kernel.WaitForSingleObject.restype = wintypes.DWORD
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    kernel.CloseHandle.restype = wintypes.BOOL
    handle = kernel.OpenProcess(0x1000 | 0x100000, False, pid)  # QUERY_LIMITED_INFORMATION | SYNCHRONIZE
    if not handle:
        error = ctypes.get_last_error()
        if error == 87:  # ERROR_INVALID_PARAMETER for a nonexistent PID
            return None
        raise ctypes.WinError(error)
    try:
        created, exited, system, user = (wintypes.FILETIME() for _ in range(4))
        if not kernel.GetProcessTimes(handle, created, exited, system, user):
            raise ctypes.WinError(ctypes.get_last_error())
        result = kernel.WaitForSingleObject(handle, 0)
        if result == 0:  # A process object can outlive the process itself.
            return None
        if result != 258:  # WAIT_TIMEOUT
            raise ctypes.WinError(ctypes.get_last_error())
        return str((created.dwHighDateTime << 32) | created.dwLowDateTime)
    finally:
        kernel.CloseHandle(handle)


def process_creation_time(pid):
    """Stable process birth identifier. An inaccessible process is not proof of exit."""
    if os.name == "nt":
        return _windows_creation_time(pid)
    if sys.platform.startswith("linux"):
        boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
        try:
            stat = Path(f"/proc/{pid}/stat").read_bytes()
        except FileNotFoundError:
            return None
        # The parenthesized command can itself contain spaces and parentheses.
        fields = stat.rsplit(b")", 1)[-1].split()
        if len(fields) < 20:
            raise OSError("Incomplete process status.")
        if fields[0] in (b"Z", b"X"):
            return None
        return f"{boot}:{int(fields[19])}"  # field 22, ticks since boot
    import subprocess
    status = subprocess.run(["ps", "-p", str(pid), "-o", "stat=", "-o", "lstart="],
                            capture_output=True, text=True, env=dict(os.environ, LC_ALL="C", TZ="UTC"))
    if status.returncode == 1 and not status.stdout.strip() and not status.stderr:
        return None
    parts = status.stdout.split(maxsplit=1)
    if status.returncode or len(parts) != 2:
        raise OSError("Cannot query process creation time.")
    return None if parts[0].startswith("Z") else parts[1].strip()


def operation_owner(family, plan, profile):
    from .startup_closeout import owner_of

    pid = os.getpid()
    try:
        created = process_creation_time(pid)
    except OSError as exc:
        raise HardwareSafetyError(f"Cannot identify the hardware owner: {exc}") from exc
    if not created:
        raise HardwareSafetyError("Cannot identify the hardware owner.")
    app = owner_of(dict(family=family, plan=plan, profile=profile)).app_id
    return dict(pid=pid, created=created, app_id=app or "unknown")


def owner_alive(state):
    """Legacy records have no process identity. Fail closed on access errors."""
    owner = state.get("owner") if state else None
    if not owner:
        return False
    try:
        return process_creation_time(owner["pid"]) == owner["created"]
    except OSError:
        return True


def live_owner_message(state, *, include_current=False):
    """Block other processes, even copies of the same app. Allow local cleanup."""
    owner = state.get("owner") if state else None
    if not owner or (not include_current and owner["pid"] == os.getpid()) or not owner_alive(state):
        return ""
    from .startup_closeout import APPS

    name = APPS.get(owner["app_id"], ("another RAPID app",))[0]
    outputs = "Hardware" if state["family"] in ("motion_diagnostic", "station_diagnostic") else "ADwin"
    return f"{outputs} outputs are held by {name} (PID {owner['pid']}). Close it there or use it there."


def sharing_motion(state):
    """True for the record of a live XYZ Control motor command."""
    return bool(state and state["family"] == "motion_diagnostic" and state.get("owner")
                and state["owner"]["app_id"] == VALVE_SHARING_APP and owner_alive(state))


def require_recoverable(state):
    message = live_owner_message(state)
    if message:
        raise HardwareSafetyError(message)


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

    def __init__(self, path, *, shares_valves=False):
        self.path = Path(path)
        self._shares_valves = shares_valves

    @property
    def valves(self):
        """The separate journal and lease for the rod vacuum and cooling air test."""
        return ValveSafetyStore(self)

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
                raise HardwareSafetyError(_BUSY_LATCH) from exc
            try:
                yield
            finally:
                handle.seek(0)
                if os.name == "nt":
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)

    def file_lease(self):
        """Lock only, for non-hardware files that reuse the OS lock primitive."""
        return self._locked(".operation.lock")

    def lease_held(self):
        """Report whether any process holds the operation lease.

        On Windows this only reads the locked byte, so it cannot make the
        owner's own lease attempt fail.
        """
        try:
            with self.path.with_suffix(self.path.suffix + ".operation.lock").open("rb") as handle:
                if os.name == "nt":
                    handle.read(1)
                else:
                    import fcntl
                    fcntl.flock(handle.fileno(), fcntl.LOCK_SH | fcntl.LOCK_NB)
        except FileNotFoundError:
            return False
        except (PermissionError, BlockingIOError):
            return True
        except OSError as exc:
            raise HardwareSafetyError(f"Cannot access hardware safety transaction lock: {exc}") from exc
        return False

    def valve_pending(self):
        """The unfinished valve test that blocks this app, or None."""
        return None if self._shares_valves else self.valves.pending()

    def _require_valves_free(self):
        # A valve test takes its own lease before it checks this one, and this
        # runs after taking this one. Two simultaneous starts cannot both pass.
        if self._shares_valves:
            return
        state = self.valve_pending()
        if state is not None:
            raise HardwareSafetyError(live_owner_message(state, include_current=True) or (
                "USB-234 Output Test has an unfinished operation. Open USB-234 Output Test and use Recover now."))
        if self.valves.lease_held():
            raise HardwareSafetyError(_BUSY_LATCH)

    @contextmanager
    def operation_lease(self):
        """OS-owned lifetime lease, automatically released after a crash.

        A second process may inspect the durable latch, but cannot recover
        while its owner is still treating/recovering the instrument. This is
        separate from the short transaction lock used by begin/finish.
        """
        with self.file_lease():
            # Re-read after admission. A startup snapshot can be stale, and a
            # live process can still own an unfinished record between leases.
            require_recoverable(self.pending())
            self._require_valves_free()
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
            if "owner" in state:
                owner = state["owner"]
                if (not isinstance(owner, dict) or type(owner["pid"]) is not int
                        or not 0 < owner["pid"] <= 0xffffffff
                        or not isinstance(owner["created"], str) or not owner["created"]
                        or not isinstance(owner["app_id"], str) or not owner["app_id"]):
                    raise ValueError("invalid hardware owner identity")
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
                             owner=operation_owner(family, plan, profile),
                             plan=plan, profile=profile, sample_id=sample_id, run_id=run_id,
                             started_at=datetime.now(timezone.utc).isoformat(), record=None))
            return token

    def finish(self, token, profile, record, *, reboot_recovery=False):
        snapshot = record.to_dict()
        with self._locked():
            state = self.read()
            if not state or state["status"] != "pending" or state["token"] != token:
                raise HardwareSafetyError("Stale hardware safety operation token.")
            require_recoverable(state)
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
            require_recoverable(state)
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


class ValveSafetyStore(HardwareSafetyStore):
    """Journal for the USB-234 rod vacuum and cooling air lines.

    Its lease can run beside XYZ Control. It is refused while any other app uses
    the instrument, and it blocks every other app's operation lease.
    """

    def __init__(self, station):
        super().__init__(station.path.with_name(f"{station.path.stem}.valves{station.path.suffix}"))
        self.station = station

    def valve_pending(self):
        return None

    @contextmanager
    def operation_lease(self):
        with self.file_lease():
            require_recoverable(self.pending())
            self._require_station_free()
            yield

    def _require_station_free(self):
        # XYZ takes its lease just before it writes its record. Allow for that gap.
        deadline = time.monotonic() + 1
        while True:
            state = self.station.pending()
            if sharing_motion(state):
                return
            if state is not None:
                from .startup_closeout import describe_pending

                raise HardwareSafetyError(live_owner_message(state, include_current=True)
                                          or describe_pending("", self.station).message)
            if not self.station.lease_held():
                return
            if time.monotonic() >= deadline:
                raise HardwareSafetyError(_BUSY_LATCH)
            time.sleep(.02)
