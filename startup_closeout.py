"""Route pending operations and coordinate app-supplied safe-state checks."""

from dataclasses import dataclass
from threading import Lock

from .hardware_safety import HardwareSafetyError, HardwareSafetyStore, default_safety_path, live_owner_message


APPS = {
    "adwin_comms": ("ADwin Communication Tester", "Recover Outputs Off"),
    "af_tuner": ("AF Tuner", "Recover Outputs Off"),
    "af_clip_test": ("AF Clip Test", "Recover Outputs Off"),
    "updown_control": ("Up/Down Control", "Recover: Verify Stopped In Place"),
    "changer_xy_control": ("Changer XY Control", "Recover now"),
    "xyz_control": ("XYZ Control", "Recover now"),
    "dc_motor_control": ("DC Motor Control", "Recover now"),
    "usb234_output_test": ("USB-234 Output Test", "Reset All"),
    "rapid_main": ("RAPID", "Treatment Recovery"),
}

_RAPID_PANELS = {
    "rapid_main_dc_motors": "DC Motors",
    "rapid_main_vacuum": "Vacuum",
    "rapid_main_mcc_vacuum_off": "Vacuum",
    "rapid_main_transverse_probe": "Transverse Probe Scan",
    "rapid_main_clean_coils": "Clean Coils",
}
_QUEUE_PANEL = "Recover Interrupted Queue"
_VACUUM_HOLD_CONTROL = "Recover Held Vacuum / Lift Outputs"
_AF_ACTION_OWNERS = {
    "manual_output": "adwin_comms",
    "explicit_board_boot": "adwin_comms",
    "sine_loopback": "adwin_comms",
    "io_self_test": "adwin_comms",
    "verify_outputs_off": "adwin_comms",
    "auto_tune_sweep": "af_tuner",
    "dense_capture": "af_tuner",
    "clipping_scan": "af_clip_test",
}
_NO_PENDING = "No unfinished operation. Outputs are not held by this app."
_BUSY = "Another process is using the instrument or updating its safety file. Wait and try again."


@dataclass(frozen=True)
class Owner:
    app_id: str | None
    candidates: tuple[str, ...] = ()
    panel: str = ""


def _legacy_owner(family, action, helper):
    if family in ("queue", "motion", "acquisition", "vacuum", "field_outputs"):
        # Queue child stages (motion/acquisition/vacuum/field_outputs) belong to RAPID's queue.
        return Owner("rapid_main", panel=_QUEUE_PANEL)
    if family in ("pulse", "rrm", "af", "arm"):
        return Owner("rapid_main", panel=APPS["rapid_main"][1])
    if family in ("af_diagnostic", "motion_diagnostic", "station_diagnostic"):
        if helper.startswith("rapid_main_"):
            panel = _RAPID_PANELS.get(helper, APPS["rapid_main"][1])
            if (family == "station_diagnostic" and helper == "rapid_main_transverse_probe"
                    and action in ("autocal_af_curve", "autocal_af_verify")):
                panel = "Automated Calibration"
            return Owner("rapid_main", panel=panel)
        if family == "motion_diagnostic" and helper == "updown_control":
            return Owner(helper, panel=APPS[helper][1])
        if family == "station_diagnostic" and helper == "updown_control":
            return Owner(helper, panel=_VACUUM_HOLD_CONTROL)
        if family == "af_diagnostic":
            if action == "relay_test":
                return Owner(None, ("af_tuner", "af_clip_test"))
            app_id = _AF_ACTION_OWNERS.get(action)
            if app_id is not None:
                return Owner(app_id, panel=APPS[app_id][1])
    return Owner(None)


def owner_of(state: dict) -> Owner:
    """Resolve a saved operation using its explicit owner or legacy markers."""
    plan = state.get("plan") or {}
    profile = state.get("profile") or {}
    explicit = plan.get("owner_app")
    has_explicit_owner = isinstance(explicit, str) and explicit in APPS
    panel = plan.get("recovery_panel")
    if has_explicit_owner and isinstance(panel, str) and panel.strip():
        return Owner(explicit, panel=panel.strip())

    plan_helper, profile_helper = plan.get("helper"), profile.get("helper")
    if plan_helper and profile_helper and plan_helper != profile_helper:
        return Owner(explicit, panel=APPS[explicit][1]) if has_explicit_owner else Owner(None)

    helper = plan_helper or profile_helper
    action = plan.get("action")
    legacy = _legacy_owner(
        state.get("family"),
        action if isinstance(action, str) else "",
        helper if isinstance(helper, str) else "",
    )
    if has_explicit_owner and legacy.app_id != explicit:
        return Owner(explicit, panel=APPS[explicit][1])
    return legacy


@dataclass(frozen=True)
class PendingStatus:
    kind: str
    message: str
    owner: Owner
    state: dict | None


@dataclass(frozen=True)
class SafeStateResult:
    ok: bool
    kind: str
    message: str
    can_recover: bool = False
    candidates: tuple[str, ...] = ()


@dataclass(frozen=True)
class CloseoutResult:
    can_close: bool
    waiting: bool
    message: str
    can_recover: bool = False


def _warning(reason):
    return f"Outputs NOT verified off. {reason}"


def _is_busy(exc):
    return isinstance(exc, HardwareSafetyError) and str(exc).startswith("Another process is updating")


def _store_or_default(store):
    return store if store is not None else HardwareSafetyStore(default_safety_path())


def describe_pending(app_id: str, store=None) -> PendingStatus:
    """Read the saved record without taking a write lock or probing hardware."""
    store = _store_or_default(store)
    try:
        state = store.pending()
        if state is None and isinstance(store, HardwareSafetyStore):
            state = store.valve_pending()
    except HardwareSafetyError as exc:
        if _is_busy(exc):
            return PendingStatus("busy", _warning(_BUSY), Owner(None), None)
        return PendingStatus(
            "unreadable",
            _warning(f"Could not read or verify the safety file at {store.path}. "
                     "Have the station operator check the file before continuing."),
            Owner(None),
            None,
        )
    if state is None:
        return PendingStatus("none", _NO_PENDING, Owner(None), None)

    owner = owner_of(state)
    message = live_owner_message(state)
    if message:
        return PendingStatus("live", message, owner, state)
    if owner.app_id is not None and owner.app_id == app_id:
        kind = "own"
        reason = "This app has an unfinished operation. Use Recover now."
    elif owner.app_id is not None:
        kind = "foreign"
        name = APPS[owner.app_id][0]
        reason = f"{name} has an unfinished operation. Open {name} and use {owner.panel}."
    else:
        kind = "ambiguous"
        reason = "The original app for the unfinished operation could not be identified."
        if owner.candidates:
            names = " or ".join(APPS[candidate][0] for candidate in owner.candidates)
            reason += f" It could be {names}."
        reason += " Check which app started the operation before trying recovery."
    return PendingStatus(kind, _warning(reason), owner, state)


class SafetyLifecycle:
    """Coordinate callbacks for one app.

    Recovery must use the original hardware and validate the supplied record's
    token, owner and profile under the family operation lease before I/O.
    The app's callbacks own that lease and publish verification. Output
    operations must still go through their normal journaled admission.
    Callbacks must be safe to run off the GUI thread. Worker shutdown must
    tolerate repeated requests while the workers are settling.
    """

    def __init__(self, app_id, *, store=None, recover_own, release_held=None,
                 is_holding=None, stop_workers=None):
        self._app_id = app_id
        self._store = _store_or_default(store)
        self._recover_own = recover_own
        self._release_held = release_held
        self._is_holding = is_holding if is_holding is not None else lambda: False
        self._stop_workers = stop_workers if stop_workers is not None else lambda: True
        self._automatic_attempted = False
        self._running = Lock()

    def startup(self) -> SafeStateResult:
        return self._run(automatic=True)

    def recover_now(self) -> SafeStateResult:
        return self._run()

    def prepare_output(self) -> SafeStateResult:
        return self._run()

    def stop_workers(self) -> CloseoutResult | None:
        """Ask workers to stop; call on the GUI thread. None means all settled."""
        try:
            if self._stop_workers() is not True:
                return CloseoutResult(False, True, "Waiting for this app's work to stop.")
        except Exception as exc:
            return CloseoutResult(False, False, self._failed(exc, "error").message)
        return None

    def closeout(self, *, workers_stopped=False) -> CloseoutResult:
        """Stop workers (unless already done on the GUI thread), then make outputs safe."""
        if not workers_stopped:
            waiting = self.stop_workers()
            if waiting is not None:
                return waiting
        if not self._running.acquire(blocking=False):
            return CloseoutResult(False, True, "Waiting for this app's safety check to finish.")
        try:
            result = self._make_safe()
            # Another app's unfinished operation never keeps this window open.
            unrelated = (result.kind in {"foreign", "live"}
                         or (result.kind == "ambiguous" and self._app_id not in result.candidates))
            return CloseoutResult(result.ok or unrelated, False, result.message, result.can_recover)
        finally:
            self._running.release()

    def _run(self, *, automatic=False):
        if not self._running.acquire(blocking=False):
            return SafeStateResult(False, "busy", _warning("This app is already checking its outputs. Wait and try again."))
        try:
            return self._make_safe(automatic=automatic)
        finally:
            self._running.release()

    @staticmethod
    def _failed(exc, kind, *, can_recover=False):
        if _is_busy(exc):
            return SafeStateResult(False, "busy", _warning(_BUSY), can_recover)
        reason = str(exc).strip() or f"The check failed ({type(exc).__name__})."
        return SafeStateResult(False, kind, _warning(reason), can_recover)

    def _make_safe(self, *, automatic=False):
        released = False
        if not automatic:
            holding = False
            try:
                holding = self._is_holding()
                if holding:
                    self._release_outputs()
                    released = True
            except Exception as exc:
                can_release = holding and self._release_held is not None
                return self._failed(exc, "held" if can_release else "error", can_recover=can_release)

        status = describe_pending(self._app_id, self._store)
        if status.kind == "own":
            if automatic and self._automatic_attempted:
                return SafeStateResult(False, status.kind, status.message, can_recover=True)
            if automatic:
                self._automatic_attempted = True
            try:
                self._recover_own(status.state)
                if self._is_holding():
                    raise HardwareSafetyError("This app still holds outputs. Use Recover now to release them.")
            except Exception as exc:
                current = describe_pending(self._app_id, self._store)
                if current.kind == "live":
                    return SafeStateResult(False, current.kind, current.message)
                return self._failed(exc, "own", can_recover=True)
            released = True
            status = describe_pending(self._app_id, self._store)
            if status.kind == "own":
                return SafeStateResult(False, "own", _warning("Recovery left an unfinished operation. Use Recover now."),
                                       can_recover=True)

        if status.kind == "none" and released:
            return SafeStateResult(True, "none", "Outputs verified off.")
        return SafeStateResult(status.kind == "none", status.kind, status.message,
                               candidates=status.owner.candidates)

    def _release_outputs(self):
        if self._release_held is None:
            raise HardwareSafetyError("This app holds outputs and has no release control.")
        self._release_held()
        if self._is_holding():
            raise HardwareSafetyError("This app still holds outputs after trying to release them.")
