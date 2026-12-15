"""Shared desktop presenter for the passive RAPID instrument digital twin.

Owns the single visibility-driven refresh timer, epoch-scoped caching,
reduced-motion / layout preferences, exception containment, and shared
readout formatting for both the compact card and full twin dialog.
"""
from __future__ import annotations

import math
import time
from typing import Callable

from PySide6 import QtCore, QtWidgets

from rapidpy_common.twin.model import (
    Alarm,
    Axis,
    AxisView,
    Channel,
    FieldKind,
    FieldPhase,
    FieldView,
    GeometryIssue,
    Mode,
    Provenance,
    Station,
    StationKind,
    TwinGeometry,
    TwinSnapshot,
    TwinView,
    ValueKind,
)
from rapidpy_common.twin.physics import IRM_BADGE_S, render_state
from rapidpy_common.twin.store import TwinReader


_QSETTINGS_ORG = "RAPID"
_QSETTINGS_APP = "RapidPy-rapid_main"
_KEY_EXPANDED = "ui/instrument_twin/expanded"
_KEY_REDUCED_MOTION = "ui/instrument_twin/reduced_motion"

ANIMATING_INTERVAL_MS = 50   # 20 fps cap
IDLE_INTERVAL_MS = 500       # 2 Hz cap for ages & baseline status
OVERLAY_TRANSITION_S = 0.15  # 150 ms smoothstep overlay transition


def smoothstep(u: float) -> float:
    """Standard cubic smoothstep 3u^2 - 2u^3 clamped to [0, 1]."""
    clamped = max(0.0, min(1.0, float(u)))
    return clamped * clamped * (3.0 - 2.0 * clamped)


def irm_decay(u: float) -> float:
    """Quadratic fade (1 - u)^2 over [0, 1] for the 300 ms IRM fire badge."""
    clamped = max(0.0, min(1.0, float(u)))
    rem = 1.0 - clamped
    return rem * rem


def format_age(age_s: float | None) -> str:
    """Format an observation age in seconds without fabricating data."""
    if age_s is None or not math.isfinite(age_s):
        return "—"
    age = max(0.0, float(age_s))
    if age < 10.0:
        return f"{age:.1f} s"
    if age < 120.0:
        return f"{age:.0f} s"
    minutes = age / 60.0
    if minutes < 60.0:
        return f"{minutes:.1f} min"
    return f"{minutes / 60.0:.1f} h"


def format_provenance(
    provenance: Provenance,
    kind: ValueKind | None = None,
    *,
    stale: bool = False,
    age_s: float | None = None,
) -> str:
    """Format orthogonal provenance, value kind, staleness, and age."""
    if provenance is Provenance.NO_DATA:
        return "NO DATA"
    parts = [provenance.name]
    if kind is not None:
        parts.append(kind.name.title())
    if stale:
        parts.append(f"Stale · {format_age(age_s)}")
    elif age_s is not None and math.isfinite(age_s):
        parts.append(format_age(age_s))
    return " · ".join(parts)


def format_value(value: float | None, fmt: str = ".2f", unit: str = "") -> str:
    """Format a finite numeric value or return an em dash when absent."""
    if value is None or not math.isfinite(value):
        return "—"
    text = format(value, fmt)
    return f"{text} {unit}".strip() if unit else text


def axis_view(view: TwinView | None, axis: Axis) -> AxisView | None:
    if view is None:
        return None
    for item in view.axes:
        if item.axis is axis:
            return item
    return None


def field_view_for(view: TwinView | None, kind: FieldKind) -> FieldView | None:
    if view is None:
        return None
    for item in view.fields:
        if item.kind is kind:
            return item
    return None


def station_for(geometry: TwinGeometry | None, kind: StationKind) -> Station | None:
    if geometry is None:
        return None
    for item in geometry.stations:
        if item.kind is kind:
            return item
    return None


def channel_age(view: TwinView | None, channel: Channel) -> float | None:
    if view is None:
        return None
    for ch, age in view.ages_s:
        if ch is channel:
            return age
    return None


def highest_alarm(view: TwinView | None) -> Alarm | None:
    if view is None or not view.alarms:
        return None
    return view.alarms[0]


def calibration_caption(geometry: TwinGeometry | None) -> str:
    """Summarize geometry calibration status without fabricating dimensions."""
    if geometry is None:
        return "No geometry"
    issues = set(geometry.issues)
    if GeometryIssue.LIFT_SCALE_UNKNOWN in issues or GeometryIssue.TRAVEL_UNKNOWN in issues:
        return "Geometry uncalibrated"
    missing_widths = (
        GeometryIssue.STATION_DIMENSIONS_UNKNOWN in issues
        or geometry.mechanical.shield_radius_cm is None
        or geometry.mechanical.dewar_radius_cm is None
        or geometry.mechanical.tube_inner_radius_cm is None
    )
    label = geometry.mechanical.profile_id.strip() if geometry.mechanical.profile_id else ""
    if missing_widths:
        return f"{label} · Heights to scale · diameters illustrative" if label else "Heights to scale · diameters illustrative"
    return f"{label} · Calibrated" if label else "Calibrated geometry"


def _visual_signature(view: TwinView | None) -> tuple | None:
    """Return a hashable signature of everything that affects graphical painting."""
    if view is None:
        return None
    snap = view.snapshot
    axes_sig = tuple(
        (
            a.axis,
            None if a.position is None else round(a.position, 4),
            None if a.target is None else round(a.target, 4),
            None if a.speed is None else round(a.speed, 3),
            a.direction,
            a.phase,
            a.stale,
            a.provenance,
            a.kind,
        )
        for a in view.axes
    )
    fields_sig = tuple(
        (
            f.kind,
            f.phase,
            f.provenance,
            f.stale,
            None if f.requested_mT is None else round(f.requested_mT, 4),
            None if f.envelope_mT is None else round(f.envelope_mT, 4),
            None if f.specimen_envelope_mT is None else round(f.specimen_envelope_mT, 4),
            None if f.normalized_envelope is None else round(f.normalized_envelope, 4),
            f.model_basis,
            len(f.trace_mT),
            len(f.trace_normalized),
        )
        for f in view.fields
    )
    alarms_sig = tuple((a.severity, a.code, a.channel, a.message) for a in view.alarms)
    wf = snap.workflow
    wf_sig = None if wf is None else (wf.phase, wf.sample_id, wf.step_index, wf.step_count, wf.label, wf.cup, wf.confirmed)
    ch = snap.changer
    ch_sig = None if ch is None else (ch.requested_slot, ch.observed_slot, ch.original_slot, ch.specimen_held, ch.reference_verified, ch.transfer_phase)
    vac = snap.vacuum
    vac_sig = None if vac is None else (vac.connected, vac.pump_on, vac.valve_connected, vac.pressure_mtorr, vac.fault, vac.pressure_telemetry_available)
    sq = snap.squid
    sq_sig = None if sq is None else (sq.moment_emu, sq.range_label, sq.angle_deg, sq.latch_id)
    susc = snap.susceptibility
    susc_sig = None if susc is None else (susc.phase, susc.corrected_cgs, susc.reported_units, susc.ok)
    return (
        snap.epoch,
        snap.revision,
        snap.mode,
        snap.geometry.revision,
        snap.geometry.settings_sha256,
        snap.feed_errors,
        None if view.specimen_z_cm is None else round(view.specimen_z_cm, 4),
        view.pickup_normalized,
        len(view.pickup_modelled),
        len(snap.pickup_observed),
        view.stale_channels,
        axes_sig,
        fields_sig,
        alarms_sig,
        wf_sig,
        ch_sig,
        vac_sig,
        sq_sig,
        susc_sig,
    )


def _is_widget_truly_visible(widget: QtWidgets.QWidget) -> bool:
    if not widget.isVisible():
        return False
    window = widget.window()
    if window is not None and bool(window.windowState() & QtCore.Qt.WindowState.WindowMinimized):
        return False
    return True


class TwinPresenter(QtCore.QObject):
    """Single shared presenter and visibility-driven clock for desktop twin views."""

    view_changed = QtCore.Signal(object)
    tick_updated = QtCore.Signal(object)
    unavailable_changed = QtCore.Signal(bool, str)
    reduced_motion_changed = QtCore.Signal(bool)
    expanded_changed = QtCore.Signal(bool)
    baseline_refresh_requested = QtCore.Signal()

    def __init__(
        self,
        reader: TwinReader | None,
        *,
        now: Callable[[], float] = time.monotonic,
        parent: QtCore.QObject | None = None,
        settings: QtCore.QSettings | None = None,
    ) -> None:
        super().__init__(parent)
        self._reader = reader
        self._now = now
        self._settings = settings if settings is not None else QtCore.QSettings(_QSETTINGS_ORG, _QSETTINGS_APP)
        self._reduced_motion = self._read_bool(_KEY_REDUCED_MOTION, False)
        self._expanded = self._read_bool(_KEY_EXPANDED, False)

        self._surfaces: list[QtWidgets.QWidget] = []
        self._view: TwinView | None = None
        self._last_visual_sig: tuple | None = None
        self._last_epoch: int | None = None
        self._unavailable_epoch: int | None = None
        self._unavailable_reason: str = ""
        self._fixture_mode: bool = False

        self._render_count: int = 0
        self._tick_count: int = 0
        self._irm_flash_origins: dict[tuple[int, str, float], float] = {}
        self._overlay_states: dict[str, tuple[bool, float]] = {}
        self._active_now_s: float = float(self._now())

        self._timer = QtCore.QTimer(self)
        self._timer.setInterval(IDLE_INTERVAL_MS)
        self._timer.timeout.connect(self._on_timer_tick)

    def _read_bool(self, key: str, default: bool) -> bool:
        value = self._settings.value(key, default)
        if isinstance(value, bool):
            return value
        if isinstance(value, str):
            return value.strip().lower() in ("1", "true", "yes", "on")
        return bool(value)

    @property
    def reader(self) -> TwinReader | None:
        return self._reader

    @property
    def now(self) -> Callable[[], float]:
        return self._now

    @property
    def current_time_s(self) -> float:
        return self._active_now_s

    @property
    def view(self) -> TwinView | None:
        return self._view

    @property
    def unavailable(self) -> bool:
        return self._unavailable_epoch is not None

    @property
    def unavailable_reason(self) -> str:
        return self._unavailable_reason

    @property
    def render_count(self) -> int:
        return self._render_count

    @property
    def tick_count(self) -> int:
        return self._tick_count

    @property
    def timer_active(self) -> bool:
        return self._timer.isActive()

    @property
    def timer_interval_ms(self) -> int:
        return self._timer.interval()

    @property
    def reduced_motion(self) -> bool:
        return self._reduced_motion

    def set_reduced_motion(self, enabled: bool) -> None:
        flag = bool(enabled)
        if flag == self._reduced_motion:
            return
        self._reduced_motion = flag
        self._settings.setValue(_KEY_REDUCED_MOTION, flag)
        self.reduced_motion_changed.emit(flag)
        self._update_timer_state()
        if self._view is not None:
            self.view_changed.emit(self._view)

    @property
    def expanded(self) -> bool:
        return self._expanded

    def set_expanded(self, expanded: bool) -> None:
        flag = bool(expanded)
        if flag == self._expanded:
            return
        self._expanded = flag
        self._settings.setValue(_KEY_EXPANDED, flag)
        self.expanded_changed.emit(flag)

    def register_surface(self, widget: QtWidgets.QWidget) -> None:
        """Attach a desktop view surface to the shared visibility-driven timer."""
        if widget in self._surfaces:
            return
        self._surfaces.append(widget)
        widget.installEventFilter(self)
        widget.destroyed.connect(lambda _obj=None, w=widget: self._on_surface_destroyed(w))
        if _is_widget_truly_visible(widget):
            self.refresh(force=True)
        else:
            self._update_timer_state()

    def unregister_surface(self, widget: QtWidgets.QWidget) -> None:
        if widget in self._surfaces:
            self._surfaces.remove(widget)
            try:
                widget.removeEventFilter(self)
            except RuntimeError:
                pass
        self._update_timer_state()

    def _on_surface_destroyed(self, widget: QtWidgets.QWidget) -> None:
        if widget in self._surfaces:
            self._surfaces.remove(widget)
        self._update_timer_state()

    def has_visible_surface(self, *, excluding: QtCore.QObject | None = None) -> bool:
        live: list[QtWidgets.QWidget] = []
        any_visible = False
        for surface in self._surfaces:
            try:
                vis = False if surface is excluding else _is_widget_truly_visible(surface)
                live.append(surface)
                any_visible = any_visible or vis
            except RuntimeError:
                continue
        if len(live) != len(self._surfaces):
            self._surfaces = live
        return any_visible

    def eventFilter(self, watched: QtCore.QObject, event: QtCore.QEvent) -> bool:  # type: ignore[override]
        etype = event.type()
        if etype is QtCore.QEvent.Type.Show:
            # Refresh before the first paint on show.
            self.refresh(force=True)
        elif etype in (QtCore.QEvent.Type.Hide, QtCore.QEvent.Type.Close):
            self._update_timer_state(excluding=watched)
        elif etype is QtCore.QEvent.Type.WindowStateChange:
            self._update_timer_state()
        return super().eventFilter(watched, event)

    def set_fixture_view(self, view: TwinView | None, *, now_s: float | None = None) -> None:
        """Feed an immutable TwinView directly for deterministic previews or GUI tests."""
        self._fixture_mode = view is not None
        self._active_now_s = float(self._now() if now_s is None else now_s)
        if view is not None:
            self._check_epoch(view.snapshot.epoch)
        self._apply_view(view, force=True)

    def _check_epoch(self, epoch: int) -> bool:
        if self._last_epoch is not None and epoch == self._last_epoch:
            return False
        was_unavailable = self._unavailable_epoch is not None
        self._last_epoch = epoch
        self._unavailable_epoch = None
        self._unavailable_reason = ""
        self._view = None
        self._last_visual_sig = None
        self._irm_flash_origins.clear()
        self._overlay_states.clear()
        if was_unavailable:
            self.unavailable_changed.emit(False, "")
        return True

    def irm_flash_alpha(self, view: TwinView | None = None) -> float:
        """Return 0..1 intensity for an active specimen IRM fire flash/badge."""
        target = self._view if view is None else view
        if target is None:
            return 0.0
        irm = field_view_for(target, FieldKind.IRM)
        if irm is None or irm.stale or irm.phase in (FieldPhase.OFF, FieldPhase.FAULT):
            return 0.0
        fire = next(
            (
                ev
                for ev in reversed(target.snapshot.fields)
                if ev.kind is FieldKind.IRM
                and ev.phase is FieldPhase.FIRE
                and not ev.at_load
                and ev.ok is not False
                and ev.stamp.kind is ValueKind.OBSERVED
            ),
            None,
        )
        if fire is None:
            return 0.0
        elapsed = self._active_now_s - fire.stamp.t_s
        if elapsed < 0.0 or elapsed >= IRM_BADGE_S:
            return 0.0
        if self._reduced_motion:
            return 1.0
        return irm_decay(elapsed / IRM_BADGE_S)

    def report_render_error(self, exc: Exception) -> None:
        """Contain a render/paint error for the current epoch and expose fallback UI."""
        epoch = self._last_epoch if self._last_epoch is not None else -1
        if self._unavailable_epoch == epoch:
            return
        self._unavailable_epoch = epoch
        self._unavailable_reason = str(exc) or type(exc).__name__
        self._timer.stop()
        self.unavailable_changed.emit(True, self._unavailable_reason)
        self.baseline_refresh_requested.emit()

    def _on_timer_tick(self) -> None:
        if not self.has_visible_surface():
            self._timer.stop()
            return
        self._tick_count += 1
        self.refresh(force=False)

    def refresh(self, *, force: bool = False) -> TwinView | None:
        """Read one snapshot, evaluate render_state once, and fan out to surfaces."""
        self._active_now_s = float(self._now())
        if self._reader is None:
            self.baseline_refresh_requested.emit()
            self.tick_updated.emit(self._view)
            self._update_timer_state()
            return self._view

        self._fixture_mode = False
        try:
            snapshot = self._reader.snapshot()
        except Exception as exc:
            self.report_render_error(exc)
            return None

        epoch_changed = self._check_epoch(snapshot.epoch)
        if self._unavailable_epoch == snapshot.epoch:
            self._timer.stop()
            self.baseline_refresh_requested.emit()
            return None

        try:
            new_view = render_state(snapshot, now_s=self._active_now_s)
            self._render_count += 1
        except Exception as exc:
            self.report_render_error(exc)
            return None

        self._apply_view(new_view, force=force or epoch_changed)
        return self._view

    def _apply_view(self, new_view: TwinView | None, *, force: bool) -> None:
        sig = _visual_signature(new_view)
        visual_changed = force or sig != self._last_visual_sig
        self._view = new_view
        self._last_visual_sig = sig
        self.baseline_refresh_requested.emit()
        if visual_changed:
            self.view_changed.emit(new_view)
        self.tick_updated.emit(new_view)
        self._update_timer_state()

    def _should_animate(self) -> bool:
        if self._reduced_motion or self._view is None or self.unavailable:
            return False
        if self._view.animating:
            return True
        return self.irm_flash_alpha(self._view) > 0.0

    def overlay_alpha(self, key: str, active: bool) -> float:
        """Smoothstep 150 ms transition for noncritical overlays; instant under reduced motion."""
        flag = bool(active)
        if self._reduced_motion:
            self._overlay_states[key] = (flag, self._active_now_s - OVERLAY_TRANSITION_S)
            return 1.0 if flag else 0.0
        prev = self._overlay_states.get(key)
        if prev is None:
            self._overlay_states[key] = (flag, self._active_now_s - OVERLAY_TRANSITION_S)
            return 1.0 if flag else 0.0
        prev_flag, changed_at = prev
        if prev_flag != flag:
            self._overlay_states[key] = (flag, self._active_now_s)
            changed_at = self._active_now_s
        u = (self._active_now_s - changed_at) / OVERLAY_TRANSITION_S
        s = smoothstep(u)
        return s if flag else 1.0 - s

    def _update_timer_state(self, *, excluding: QtCore.QObject | None = None) -> None:
        try:
            if self.unavailable or not self.has_visible_surface(excluding=excluding):
                if self._timer.isActive():
                    self._timer.stop()
                return
            interval = ANIMATING_INTERVAL_MS if self._should_animate() else IDLE_INTERVAL_MS
            if self._timer.interval() != interval:
                self._timer.setInterval(interval)
            if not self._timer.isActive():
                self._timer.start()
        except RuntimeError:
            return
