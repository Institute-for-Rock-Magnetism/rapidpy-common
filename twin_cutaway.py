"""QPainter cutaway, changer plan-view inset, and traces for the RAPID digital twin.

Drawing module: imports Qt, UMN glass theme tokens, and immutable twin read models only.
"""
from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
import math
import re
from typing import Sequence

from PySide6 import QtCore, QtGui, QtWidgets

from rapidpy_common.glass_theme import TOKENS
from rapidpy_common.twin_presenter import (
    TwinPresenter,
    axis_view,
    calibration_caption,
    field_view_for,
    format_age,
)
from rapidpy_common.twin.geometry import to_axis_units
from rapidpy_common.twin.model import (
    Axis,
    ChangerKind,
    FieldKind,
    FieldPhase,
    FieldView,
    GeometryIssue,
    Mode,
    MotionPhase,
    PickupPoint,
    Provenance,
    Station,
    StationKind,
    TwinGeometry,
    TwinView,
    ValueKind,
)
from rapidpy_common.sample_tray import (
    TRAY_CENTER_DROP_HOLE,
    TRAY_GRID_COLS,
    TRAY_GRID_ROWS,
    tray_logical_position,
)


MAX_TRACE_VERTICES = 160
STATIC_CACHE_MAX_ENTRIES = 2
STATIC_CACHE_MAX_BYTES = 32 * 1024 * 1024  # 32 MiB

_RGBA_RE = re.compile(r"rgba\(\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)\s*\)")

_STATION_LABELS: dict[StationKind, str] = {
    StationKind.LOAD: "LOAD",
    StationKind.ZERO: "ZERO",
    StationKind.SQUID: "SQUID",
    StationKind.AF_AXIAL: "AF Axial",
    StationKind.AF_TRANSVERSE: "AF Transv.",
    StationKind.IRM: "IRM Pulse",
    StationKind.ARM: "ARM Bias",
    StationKind.SUSCEPTIBILITY: "Suscept.",
}


def parse_color(spec: str) -> QtGui.QColor:
    """Parse hex or Qt-style rgba(r, g, b, a_0_255) color tokens."""
    match = _RGBA_RE.fullmatch(spec.strip())
    if match:
        r, g, b, a = (int(v) for v in match.groups())
        return QtGui.QColor(r, g, b, a)
    return QtGui.QColor(spec)


def composite_over(fg: QtGui.QColor, bg: QtGui.QColor) -> QtGui.QColor:
    """Alpha-composite foreground over an opaque background for contrast math."""
    a = fg.alphaF()
    r = round(fg.red() * a + bg.red() * (1.0 - a))
    g = round(fg.green() * a + bg.green() * (1.0 - a))
    b = round(fg.blue() * a + bg.blue() * (1.0 - a))
    return QtGui.QColor(r, g, b, 255)


def relative_luminance(color: QtGui.QColor) -> float:
    """WCAG 2.1 relative luminance for sRGB color."""
    def _lin(channel: float) -> float:
        return channel / 12.92 if channel <= 0.03928 else ((channel + 0.055) / 1.055) ** 2.4

    return 0.2126 * _lin(color.redF()) + 0.7152 * _lin(color.greenF()) + 0.0722 * _lin(color.blueF())


def contrast_ratio(fg: QtGui.QColor, bg: QtGui.QColor) -> float:
    """WCAG 2.1 contrast ratio between foreground and background."""
    bg_opaque = QtGui.QColor(bg.red(), bg.green(), bg.blue(), 255)
    fg_comp = composite_over(fg, bg_opaque)
    l1 = relative_luminance(fg_comp)
    l2 = relative_luminance(bg_opaque)
    hi, lo = max(l1, l2), min(l1, l2)
    return (hi + 0.05) / (lo + 0.05)


@dataclass(frozen=True, slots=True)
class TwinPalette:
    """Resolved UMN glass theme palette for light or dark desktop mode."""

    dark: bool
    maroon: QtGui.QColor
    maroon_dark: QtGui.QColor
    gold: QtGui.QColor
    ink: QtGui.QColor
    muted: QtGui.QColor
    canvas_top: QtGui.QColor
    canvas_bottom: QtGui.QColor
    surface: QtGui.QColor
    surface_strong: QtGui.QColor
    border: QtGui.QColor
    outline: QtGui.QColor
    teal: QtGui.QColor
    metal_stops: tuple[QtGui.QColor, ...]
    copper_stops: tuple[QtGui.QColor, ...]
    quartz_tint: QtGui.QColor
    quartz_glint_alpha: float
    shadow_alphas: tuple[float, float, float]
    dewar_cavity: QtGui.QColor
    dewar_shadow: QtGui.QColor
    pickup_cavity: QtGui.QColor
    warning_bg: QtGui.QColor
    warning_text: QtGui.QColor
    warning_border: QtGui.QColor
    fault_bg: QtGui.QColor
    fault_text: QtGui.QColor
    fault_border: QtGui.QColor
    sim_badge_bg: QtGui.QColor
    sim_badge_text: QtGui.QColor

    @property
    def key(self) -> tuple:
        return (
            self.dark,
            self.canvas_top.rgba(),
            self.ink.rgba(),
            self.maroon.rgba(),
        )


def resolve_twin_palette(qpalette: QtGui.QPalette | None = None) -> TwinPalette:
    """Resolve UMN light/dark tokens from QPalette window lightness (<0.45 is dark)."""
    dark = False
    if qpalette is not None:
        win = qpalette.color(QtGui.QPalette.ColorRole.Window)
        if win.alpha() == 0:
            app = QtWidgets.QApplication.instance()
            if app is not None:
                win = app.palette().color(QtGui.QPalette.ColorRole.Window)
            if win.alpha() == 0:
                win = qpalette.color(QtGui.QPalette.ColorRole.Base)
        dark = win.alpha() > 0 and win.lightnessF() < 0.45
    if dark:
        return TwinPalette(
            dark=True,
            maroon=QtGui.QColor("#ED879B"),
            maroon_dark=parse_color(TOKENS.maroon_dark),
            gold=parse_color(TOKENS.gold),
            ink=QtGui.QColor("#F4EEF0"),
            muted=QtGui.QColor("#BDC4CF"),
            canvas_top=QtGui.QColor("#1B1E26"),
            canvas_bottom=QtGui.QColor("#161920"),
            surface=QtGui.QColor(32, 36, 45, 230),
            surface_strong=QtGui.QColor(42, 48, 58, 248),
            border=QtGui.QColor("#586170"),
            outline=QtGui.QColor("#9C6270"),
            teal=QtGui.QColor("#67D6C4"),
            metal_stops=(
                QtGui.QColor("#465260"),
                QtGui.QColor("#9AABBB"),
                QtGui.QColor("#66778A"),
                QtGui.QColor("#8493A4"),
                QtGui.QColor("#384455"),
            ),
            copper_stops=(
                QtGui.QColor("#653426"),
                QtGui.QColor("#DC9564"),
                QtGui.QColor("#9D512F"),
            ),
            quartz_tint=QtGui.QColor("#AEDEF1"),
            quartz_glint_alpha=0.62,
            shadow_alphas=(0.17, 0.09, 0.05),
            dewar_cavity=QtGui.QColor("#121720"),
            dewar_shadow=QtGui.QColor(5, 8, 14, 155),
            pickup_cavity=QtGui.QColor("#0D151B"),
            warning_bg=QtGui.QColor(92, 62, 10, 210),
            warning_text=QtGui.QColor("#FFE6A6"),
            warning_border=QtGui.QColor("#FDB515"),
            fault_bg=QtGui.QColor(96, 16, 34, 225),
            fault_text=QtGui.QColor("#FFD6DF"),
            fault_border=QtGui.QColor("#ED879B"),
            sim_badge_bg=QtGui.QColor("#4C0010"),
            sim_badge_text=QtGui.QColor("#FDE6A8"),
        )
    return TwinPalette(
        dark=False,
        maroon=parse_color(TOKENS.maroon),
        maroon_dark=parse_color(TOKENS.maroon_dark),
        gold=parse_color(TOKENS.gold),
        ink=parse_color(TOKENS.ink),
        muted=parse_color(TOKENS.muted),
        canvas_top=QtGui.QColor("#F7ECEA"),
        canvas_bottom=QtGui.QColor("#F4EADB"),
        surface=parse_color(TOKENS.surface),
        surface_strong=parse_color(TOKENS.surface_strong),
        border=parse_color(TOKENS.border),
        outline=parse_color(TOKENS.outline),
        teal=QtGui.QColor("#2A887E"),
        metal_stops=(
            QtGui.QColor("#82909C"),
            QtGui.QColor("#E5E9ED"),
            QtGui.QColor("#A8B5C2"),
            QtGui.QColor("#CDD5DD"),
            QtGui.QColor("#778694"),
        ),
        copper_stops=(
            QtGui.QColor("#653426"),
            QtGui.QColor("#DC9564"),
            QtGui.QColor("#9D512F"),
        ),
        quartz_tint=QtGui.QColor("#AEDEF1"),
        quartz_glint_alpha=0.46,
        shadow_alphas=(0.11, 0.07, 0.04),
        dewar_cavity=QtGui.QColor("#232B34"),
        dewar_shadow=QtGui.QColor(15, 20, 26, 115),
        pickup_cavity=QtGui.QColor("#162129"),
        warning_bg=QtGui.QColor(255, 243, 205, 235),
        warning_text=QtGui.QColor("#5C3700"),
        warning_border=QtGui.QColor("#C68300"),
        fault_bg=QtGui.QColor(254, 230, 233, 240),
        fault_text=QtGui.QColor("#6E0216"),
        fault_border=QtGui.QColor("#7A0219"),
        sim_badge_bg=QtGui.QColor("#4C0010"),
        sim_badge_text=QtGui.QColor("#FFF6E0"),
    )


def _tabular_font(base: QtGui.QFont, pixel_size: int, *, bold: bool = False) -> QtGui.QFont:
    font = QtGui.QFont(base)
    font.setPixelSize(pixel_size)
    font.setBold(bold)
    font.setStyleHint(QtGui.QFont.StyleHint.SansSerif)
    return font


def nice_step(span: float, max_ticks: int = 5) -> float:
    """Choose a 1-2-5 step size producing at most max_ticks intervals across span."""
    if not math.isfinite(span) or span <= 0.0:
        return 1.0
    raw = span / max(1, max_ticks - 1)
    exponent = math.floor(math.log10(raw))
    scale = 10.0 ** exponent
    fraction = raw / scale
    if fraction <= 1.0:
        return 1.0 * scale
    if fraction <= 2.0:
        return 2.0 * scale
    if fraction <= 5.0:
        return 5.0 * scale
    return 10.0 * scale


def nice_ticks_symmetric(max_abs: float, max_ticks: int = 5) -> tuple[float, tuple[float, ...]]:
    """Return symmetric limit (10% headroom) and <=5 major 1-2-5 ticks inside [-limit, +limit]."""
    if not math.isfinite(max_abs) or max_abs <= 0.0:
        return 1.0, (-1.0, 0.0, 1.0)
    limit = max_abs * 1.1
    # Pick the finest 1-2-5 step whose symmetric ticks fit within max_ticks.
    max_half = max(1, (max_ticks - 1) // 2)
    raw = limit / max_half
    exponent = math.floor(math.log10(max(raw, 1e-30)))
    scale = 10.0 ** exponent
    step = scale
    for mult in (1.0, 2.0, 5.0, 10.0):
        cand = mult * scale
        if math.floor((limit + 1e-12) / cand) <= max_half:
            step = cand
            break
    count = max(1, min(max_half, int(math.floor((limit + 1e-12) / step))))
    ticks = tuple(round(i * step, 12) for i in range(-count, count + 1))
    return limit, ticks


def decimate_curve(points: Sequence[tuple[float, float]], limit: int = MAX_TRACE_VERTICES) -> tuple[tuple[float, float], ...]:
    """Ensure a polyline never exceeds the trace vertex budget (160 vertices)."""
    n = len(points)
    if n <= limit:
        return tuple(points)
    if limit <= 2:
        return (points[0], points[-1])
    out = [points[0]]
    stride = (n - 1) / (limit - 1)
    for idx in range(1, limit - 1):
        out.append(points[int(round(idx * stride))])
    out.append(points[-1])
    return tuple(out)


@dataclass(frozen=True, slots=True)
class CutawayTransform:
    """Shared vertical/radial transform for both full cutaway and 92x76 compact thumbnail."""

    rect: QtCore.QRectF
    compact: bool
    calibrated: bool
    diameters_calibrated: bool
    ruler_rect: QtCore.QRectF
    instrument_rect: QtCore.QRectF
    callout_rect: QtCore.QRectF
    center_x: float
    z_top_cm: float
    z_bottom_cm: float
    px_per_cm: float
    top_y: float
    bottom_y: float
    shield_r: float
    dewar_r: float
    cavity_r: float
    quartz_r: float
    rod_r: float
    coil_r: float
    stack_y: tuple[tuple[StationKind, float], ...]

    def z_to_y(self, z_cm: float) -> float:
        """Map positive-up z_cm into logical widget y (lower z draws lower)."""
        if not self.calibrated or self.px_per_cm <= 0.0:
            return self.instrument_rect.center().y()
        return self.top_y + (self.z_top_cm - z_cm) * self.px_per_cm

    def cm_to_px(self, cm: float) -> float:
        return cm * self.px_per_cm if self.calibrated else 0.0

    def station_y(self, station: Station) -> float | None:
        if not station.enabled:
            return None
        if self.calibrated and station.center_z_cm is not None:
            return self.z_to_y(station.center_z_cm)
        for kind, y in self.stack_y:
            if kind is station.kind:
                return y
        return None

    def station_radius_px(self, station: Station) -> float:
        if self.diameters_calibrated and station.radius_cm is not None:
            return max(self.quartz_r + 3.0, min(self.dewar_r - 2.0, station.radius_cm * self.px_per_cm))
        return self.coil_r

    def station_half_height_px(self, station: Station) -> float:
        if self.calibrated and station.half_width_cm is not None:
            return max(4.0 if self.compact else 6.0, station.half_width_cm * self.px_per_cm)
        return 4.0 if self.compact else 9.0

    def ruler_ticks(self) -> tuple[tuple[float, float], ...]:
        """Return (z_cm, y_px) pairs with 1-2-5 cm step keeping labels >= 24 px apart."""
        if not self.calibrated or self.compact or self.px_per_cm <= 0.0:
            return ()
        min_cm_step = 24.0 / self.px_per_cm
        exponent = math.floor(math.log10(max(min_cm_step, 1e-6)))
        scale = 10.0 ** exponent
        step = scale
        for mult in (1.0, 2.0, 5.0, 10.0):
            candidate = mult * scale
            if candidate * self.px_per_cm >= 24.0 - 1e-6:
                step = candidate
                break
        start = math.ceil(self.z_bottom_cm / step) * step
        end = math.floor(self.z_top_cm / step) * step
        ticks: list[tuple[float, float]] = []
        val = start
        guard = 0
        while val <= end + 1e-9 and guard < 200:
            y = self.z_to_y(val)
            if self.instrument_rect.top() - 1.0 <= y <= self.instrument_rect.bottom() + 1.0:
                z_clean = 0.0 if abs(val) < 1e-9 else round(val, 6)
                ticks.append((z_clean, y))
            val += step
            guard += 1
        return tuple(ticks)


def build_cutaway_transform(
    geometry: TwinGeometry | None,
    rect: QtCore.QRectF,
    *,
    compact: bool = False,
) -> CutawayTransform:
    """Compute one coherent geometric transform for either full cutaway or thumbnail."""
    w = max(16.0, rect.width())
    h = max(16.0, rect.height())
    issues = set(geometry.issues) if geometry is not None else {GeometryIssue.LIFT_SCALE_UNKNOWN}
    lift_axis = (
        next((a for a in geometry.axes if a.axis is Axis.LIFT), None)
        if geometry is not None
        else None
    )
    calibrated = (
        geometry is not None
        and lift_axis is not None
        and lift_axis.unit_per_count is not None
        and lift_axis.limits_raw is not None
        and GeometryIssue.LIFT_SCALE_UNKNOWN not in issues
        and GeometryIssue.TRAVEL_UNKNOWN not in issues
    )
    mech = geometry.mechanical if geometry is not None else None
    diameters_calibrated = (
        calibrated
        and mech is not None
        and mech.shield_radius_cm is not None
        and mech.dewar_radius_cm is not None
        and mech.tube_inner_radius_cm is not None
        and GeometryIssue.STATION_DIMENSIONS_UNKNOWN not in issues
    )

    if compact:
        pad_x, pad_y = 4.0, 4.0
        ruler_rect = QtCore.QRectF(rect.left(), rect.top(), 0.0, 0.0)
        callout_rect = QtCore.QRectF(rect.right(), rect.top(), 0.0, 0.0)
        inst_rect = QtCore.QRectF(rect.left() + pad_x, rect.top() + pad_y, w - 2.0 * pad_x, h - 2.0 * pad_y)
    else:
        pad = 10.0
        top_pad = 34.0  # room for drive head + 14 px end-view turn dial
        bot_pad = 22.0  # room for calibration caption
        ruler_w = 44.0 if calibrated else 10.0
        callout_w = max(92.0, min(142.0, w * 0.30))
        ruler_rect = QtCore.QRectF(rect.left() + pad, rect.top() + top_pad, ruler_w, max(20.0, h - top_pad - bot_pad))
        callout_rect = QtCore.QRectF(
            rect.right() - pad - callout_w,
            rect.top() + top_pad,
            callout_w,
            max(20.0, h - top_pad - bot_pad),
        )
        inst_left = ruler_rect.right() + (8.0 if calibrated else 4.0)
        inst_right = callout_rect.left() - 6.0
        if inst_right - inst_left < 64.0:
            inst_left = rect.left() + 36.0
            inst_right = rect.right() - 80.0
        inst_rect = QtCore.QRectF(
            inst_left,
            rect.top() + top_pad,
            max(48.0, inst_right - inst_left),
            max(40.0, h - top_pad - bot_pad),
        )

    center_x = inst_rect.center().x()

    if calibrated and geometry is not None and lift_axis is not None and lift_axis.limits_raw is not None:
        limit_cm = [to_axis_units(raw, lift_axis) for raw in lift_axis.limits_raw]
        valid_limits = [v for v in limit_cm if v is not None]
        z_hi = max(valid_limits) if valid_limits else 0.0
        z_lo = min(valid_limits) if valid_limits else -35.0
        if mech is not None and mech.fixture_length_cm is not None:
            z_lo = min(z_lo, -mech.fixture_length_cm)
        for st in geometry.stations:
            if st.enabled and st.center_z_cm is not None:
                hw = st.half_width_cm or 1.0
                z_hi = max(z_hi, st.center_z_cm + hw)
                z_lo = min(z_lo, st.center_z_cm - hw)
        # Small top/bottom physical margin so caps do not touch clip boundary.
        margin_cm = max(1.0, (z_hi - z_lo) * 0.04)
        z_top_cm = z_hi + margin_cm
        z_bottom_cm = z_lo - margin_cm
        z_span = max(1.0, z_top_cm - z_bottom_cm)
        v_scale = inst_rect.height() / z_span

        if diameters_calibrated and mech is not None and mech.shield_radius_cm is not None:
            # Uniform cm scale in both X and Z when mechanical diameters are calibrated.
            max_r_cm = max(mech.shield_radius_cm, mech.dewar_radius_cm or 0.0, 1.0)
            h_scale = (inst_rect.width() * 0.86) / (2.0 * max_r_cm)
            px_per_cm = min(v_scale, h_scale)
            used_h = z_span * px_per_cm
            top_y = inst_rect.top() + (inst_rect.height() - used_h) * 0.5
            bottom_y = top_y + used_h

            shield_r = mech.shield_radius_cm * px_per_cm
            dewar_r = (mech.dewar_radius_cm or mech.shield_radius_cm * 0.72) * px_per_cm
            cavity_r = min(dewar_r * 0.72, max((mech.pickup_radius_cm or 1.0) * px_per_cm * 1.9, dewar_r * 0.55))
            quartz_r = max(2.2 if compact else 4.0, (mech.tube_inner_radius_cm or 0.6) * px_per_cm)
            rod_r = max(1.2 if compact else 1.5, (mech.rod_radius_cm or 0.3) * px_per_cm)
            coil_r = max(quartz_r + 3.0, min(dewar_r - 2.0, 2.0 * px_per_cm))
        else:
            px_per_cm = v_scale
            top_y = inst_rect.top()
            bottom_y = inst_rect.bottom()
            if compact:
                shield_r = min(inst_rect.width() * 0.38, 30.0)
                dewar_r = shield_r * 0.76
                cavity_r = shield_r * 0.54
                quartz_r = max(2.5, shield_r * 0.16)
                rod_r = 1.2
                coil_r = min(dewar_r - 2.0, max(quartz_r + 3.0, shield_r * 0.42))
            else:
                # Spec: illustrative shield/dewar/pickup cavity/quartz widths are
                # 76/60/42/12% of padded instrument width, constrained to fallback radii.
                iw = inst_rect.width()
                shield_r = max(42.0, min(70.0, (iw * 0.76) * 0.5))
                shield_r = min(shield_r, iw * 0.46)
                dewar_r = max(30.0, min(52.0, (iw * 0.60) * 0.5))
                dewar_r = min(dewar_r, shield_r - 6.0)
                cavity_r = min(dewar_r - 5.0, (iw * 0.42) * 0.5)
                quartz_r = max(5.0, min(9.0, (iw * 0.12) * 0.5))
                rod_r = 1.5
                coil_r = max(14.0, min(24.0, dewar_r * 0.62))
        stack_y: tuple[tuple[StationKind, float], ...] = ()
    else:
        z_top_cm = 0.0
        z_bottom_cm = -1.0
        px_per_cm = 0.0
        top_y = inst_rect.top()
        bottom_y = inst_rect.bottom()
        if compact:
            shield_r = min(inst_rect.width() * 0.38, 28.0)
            dewar_r = shield_r * 0.76
            cavity_r = shield_r * 0.54
            quartz_r = max(2.5, shield_r * 0.16)
            rod_r = 1.2
            coil_r = shield_r * 0.44
        else:
            iw = inst_rect.width()
            shield_r = min(iw * 0.44, max(42.0, min(70.0, iw * 0.38)))
            dewar_r = min(shield_r - 6.0, max(30.0, min(52.0, iw * 0.30)))
            cavity_r = min(dewar_r - 5.0, iw * 0.21)
            quartz_r = max(5.0, min(9.0, iw * 0.06))
            rod_r = 1.5
            coil_r = max(14.0, min(24.0, dewar_r * 0.60))
        enabled_kinds = (
            tuple(st.kind for st in geometry.stations if st.enabled)
            if geometry is not None
            else (StationKind.LOAD, StationKind.ZERO, StationKind.SQUID)
        )
        count = max(1, len(enabled_kinds))
        usable_top = inst_rect.top() + (8.0 if compact else 18.0)
        usable_bot = inst_rect.bottom() - (8.0 if compact else 18.0)
        span_y = max(10.0, usable_bot - usable_top)
        stack_y = tuple(
            (kind, usable_top + span_y * (i + 0.5) / count)
            for i, kind in enumerate(enabled_kinds)
        )

    return CutawayTransform(
        rect=rect,
        compact=compact,
        calibrated=calibrated,
        diameters_calibrated=diameters_calibrated,
        ruler_rect=ruler_rect,
        instrument_rect=inst_rect,
        callout_rect=callout_rect,
        center_x=center_x,
        z_top_cm=z_top_cm,
        z_bottom_cm=z_bottom_cm,
        px_per_cm=px_per_cm,
        top_y=top_y,
        bottom_y=bottom_y,
        shield_r=shield_r,
        dewar_r=dewar_r,
        cavity_r=cavity_r,
        quartz_r=quartz_r,
        rod_r=rod_r,
        coil_r=coil_r,
        stack_y=stack_y,
    )


def stagger_callouts(
    items: Sequence[tuple[float, str, StationKind]],
    *,
    min_gap: float = 16.0,
    y_min: float = 0.0,
    y_max: float = 1000.0,
) -> list[tuple[float, float, str, StationKind]]:
    """Resolve vertical label collisions by >= min_gap px while keeping anchors exact."""
    if not items:
        return []
    ordered = sorted(items, key=lambda item: item[0])
    ys = [max(y_min, min(y_max, item[0])) for item in ordered]
    for i in range(1, len(ys)):
        if ys[i] < ys[i - 1] + min_gap:
            ys[i] = ys[i - 1] + min_gap
    if ys[-1] > y_max:
        ys[-1] = y_max
        for i in range(len(ys) - 2, -1, -1):
            if ys[i] > ys[i + 1] - min_gap:
                ys[i] = ys[i + 1] - min_gap
    if ys[0] < y_min:
        shift = y_min - ys[0]
        ys = [min(y_max, y + shift) for y in ys]
    return [(anchor, label_y, text, kind) for (anchor, text, kind), label_y in zip(ordered, ys)]


class StaticLayerCache:
    """Bounded per-surface static raster cache (<=2 images, <=32 MiB, evict-before-insert)."""

    def __init__(
        self,
        *,
        max_entries: int = STATIC_CACHE_MAX_ENTRIES,
        max_bytes: int = STATIC_CACHE_MAX_BYTES,
    ) -> None:
        self._max_entries = max(1, max_entries)
        self._max_bytes = max(1024, max_bytes)
        self._entries: OrderedDict[tuple, tuple[QtGui.QImage, int]] = OrderedDict()
        self._total_bytes = 0
        self.rasterization_count = 0

    @property
    def entry_count(self) -> int:
        return len(self._entries)

    @property
    def total_bytes(self) -> int:
        return self._total_bytes

    def clear(self) -> None:
        self._entries.clear()
        self._total_bytes = 0

    def get_or_render(
        self,
        key: tuple,
        size: QtCore.QSize,
        dpr: float,
        render_fn,
    ) -> QtGui.QPixmap:
        hit = self._entries.get(key)
        if hit is not None:
            self._entries.move_to_end(key)
            return hit[0]

        phys_w = max(1, int(round(size.width() * dpr)))
        phys_h = max(1, int(round(size.height() * dpr)))
        needed = phys_w * phys_h * 4
        # Evict oldest entries BEFORE allocating/inserting the new entry.
        while self._entries and (
            len(self._entries) >= self._max_entries or self._total_bytes + needed > self._max_bytes
        ):
            _, (_, evicted_bytes) = self._entries.popitem(last=False)
            self._total_bytes -= evicted_bytes

        pixmap = QtGui.QPixmap(phys_w, phys_h)
        pixmap.setDevicePixelRatio(dpr)
        pixmap.fill(QtCore.Qt.GlobalColor.transparent)

        painter = QtGui.QPainter(pixmap)
        try:
            painter.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing, True)
            painter.setRenderHint(QtGui.QPainter.RenderHint.TextAntialiasing, True)
            render_fn(painter)
        finally:
            painter.end()

        self.rasterization_count += 1
        nbytes = phys_w * phys_h * 4
        if nbytes <= self._max_bytes:
            self._entries[key] = (pixmap, nbytes)
            self._total_bytes += nbytes
        return pixmap


def _build_metal_brush(x0: float, x1: float, pal: TwinPalette) -> QtGui.QLinearGradient:
    grad = QtGui.QLinearGradient(x0, 0.0, x1, 0.0)
    stops = (0.0, 0.16, 0.42, 0.70, 1.0)
    for pos, col in zip(stops, pal.metal_stops):
        grad.setColorAt(pos, col)
    return grad


def _build_copper_brush(x0: float, x1: float, pal: TwinPalette) -> QtGui.QLinearGradient:
    grad = QtGui.QLinearGradient(x0, 0.0, x1, 0.0)
    for pos, col in zip((0.0, 0.45, 1.0), pal.copper_stops):
        grad.setColorAt(pos, col)
    return grad


def _seeded_grain_delta(row: int) -> float:
    """Deterministic pseudo-random grain offset in [-0.06, +0.06] for brushed metal."""
    n = (row * 1103515245 + 12345) & 0x7FFFFFFF
    return ((n % 1001) / 500.0 - 1.0) * 0.06


def _paint_brushed_grain(painter: QtGui.QPainter, clip_path: QtGui.QPainterPath, rect: QtCore.QRectF) -> None:
    """1 px horizontal grain at 2 px spacing with seeded +-6% alpha clipped to shield."""
    painter.save()
    painter.setClipPath(clip_path)
    y = int(math.floor(rect.top()))
    y_end = int(math.ceil(rect.bottom()))
    x0 = rect.left()
    x1 = rect.right()
    for row in range(y, y_end, 2):
        delta = _seeded_grain_delta(row)
        if abs(delta) < 0.005:
            continue
        col = QtGui.QColor(255, 255, 255) if delta > 0 else QtGui.QColor(0, 0, 0)
        col.setAlphaF(min(0.08, abs(delta)))
        painter.setPen(QtGui.QPen(col, 1.0))
        painter.drawLine(QtCore.QPointF(x0, float(row) + 0.5), QtCore.QPointF(x1, float(row) + 0.5))
    painter.restore()


def _paint_copper_bobbin(
    painter: QtGui.QPainter,
    rect: QtCore.QRectF,
    pal: TwinPalette,
    *,
    vertical_hatches: bool = False,
    tint: QtGui.QColor | None = None,
) -> None:
    """Paint copper winding block with exact gradient stops and 4 px winding hatches."""
    if rect.width() < 2.0 or rect.height() < 2.0:
        return
    path = QtGui.QPainterPath()
    radius = min(3.0, rect.width() * 0.35, rect.height() * 0.35)
    path.addRoundedRect(rect, radius, radius)

    grad = _build_copper_brush(rect.left(), rect.right(), pal)
    painter.save()
    painter.setPen(QtCore.Qt.PenStyle.NoPen)
    painter.setBrush(grad)
    painter.drawPath(path)

    if tint is not None:
        painter.setBrush(tint)
        painter.drawPath(path)

    # 1 px winding hatches at 4 px pitch, clipped inside bobbin.
    painter.setClipPath(path)
    dark_line = QtGui.QColor("#3E1E14")
    dark_line.setAlpha(120)
    light_line = QtGui.QColor("#F7C89E")
    light_line.setAlpha(95)
    if vertical_hatches:
        x = rect.left() + 2.0
        while x < rect.right():
            painter.setPen(QtGui.QPen(dark_line, 1.0))
            painter.drawLine(QtCore.QPointF(x, rect.top()), QtCore.QPointF(x, rect.bottom()))
            painter.setPen(QtGui.QPen(light_line, 0.8))
            painter.drawLine(QtCore.QPointF(x + 1.0, rect.top()), QtCore.QPointF(x + 1.0, rect.bottom()))
            x += 4.0
    else:
        y = rect.top() + 2.0
        while y < rect.bottom():
            painter.setPen(QtGui.QPen(dark_line, 1.0))
            painter.drawLine(QtCore.QPointF(rect.left(), y), QtCore.QPointF(rect.right(), y))
            painter.setPen(QtGui.QPen(light_line, 0.8))
            painter.drawLine(QtCore.QPointF(rect.left(), y + 1.0), QtCore.QPointF(rect.right(), y + 1.0))
            y += 4.0
    painter.restore()

    # Crisp metallic edge & flange highlights.
    edge = QtGui.QColor("#4A241A" if not pal.dark else "#C58966")
    edge.setAlpha(190)
    painter.setPen(QtGui.QPen(edge, 1.0))
    painter.setBrush(QtCore.Qt.BrushStyle.NoBrush)
    painter.drawPath(path)


def _paint_simulated_hatching(
    painter: QtGui.QPainter,
    rect: QtCore.QRectF,
    pal: TwinPalette,
) -> None:
    """45-degree 1 px hatching at 6 px spacing with 18% muted overlay (never over text)."""
    painter.save()
    clip = QtGui.QPainterPath()
    clip.addRoundedRect(rect, 8.0, 8.0)
    painter.setClipPath(clip)
    tint = QtGui.QColor(pal.muted)
    tint.setAlphaF(0.06)
    painter.fillRect(rect, tint)

    hatch_col = QtGui.QColor(pal.muted)
    hatch_col.setAlphaF(0.18)
    painter.setPen(QtGui.QPen(hatch_col, 1.0))
    span = rect.width() + rect.height()
    offset = -rect.height()
    while offset < span:
        p1 = QtCore.QPointF(rect.left() + offset, rect.top())
        p2 = QtCore.QPointF(rect.left() + offset + rect.height(), rect.bottom())
        painter.drawLine(p1, p2)
        offset += 6.0
    painter.restore()


class TwinCutawayWidget(QtWidgets.QWidget):
    """To-scale, texturally rich QPainter cutaway (full or 92x76 compact thumbnail)."""

    font_scale = 1.0  # Hosts with room (XYZ Control) enlarge every cutaway label.

    def _scaled_font(self, pixel_size: int, *, bold: bool = False) -> QtGui.QFont:
        return _tabular_font(self.font(), max(1, round(pixel_size * self.font_scale)), bold=bold)

    def __init__(
        self,
        presenter: TwinPresenter,
        *,
        compact: bool = False,
        show_vacuum: bool = True,
        parent: QtWidgets.QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._presenter = presenter
        self._compact = compact
        self._show_vacuum = show_vacuum
        self._cache = StaticLayerCache()
        self._last_transform: CutawayTransform | None = None
        self._last_transform_key: tuple | None = None
        self._last_a11y_semantic: tuple | None = None
        self._paint_count = 0
        self._injected_paint_error: Exception | None = None

        if compact:
            self.setFixedSize(92, 76)
            self.setAccessibleName("Compact instrument cutaway thumbnail")
        else:
            self.setMinimumSize(260, 280)
            self.setSizePolicy(
                QtWidgets.QSizePolicy.Policy.Expanding,
                QtWidgets.QSizePolicy.Policy.Expanding,
            )
            self.setAccessibleName("Cutaway showing specimen position and instrument stations")
        self.setAttribute(QtCore.Qt.WidgetAttribute.WA_OpaquePaintEvent, True)

        self._presenter.view_changed.connect(self._on_view_changed)
        self._presenter.unavailable_changed.connect(self._on_unavailable_changed)
        self._presenter.reduced_motion_changed.connect(self._on_reduced_motion_changed)

    @property
    def compact(self) -> bool:
        return self._compact

    @property
    def static_cache(self) -> StaticLayerCache:
        return self._cache

    @property
    def last_transform(self) -> CutawayTransform | None:
        return self._last_transform

    @property
    def paint_count(self) -> int:
        return self._paint_count

    def _on_view_changed(self, _view: TwinView | None) -> None:
        self._update_accessible_description()
        if self.isVisible():
            self.update()

    def _on_unavailable_changed(self, _unavailable: bool, _reason: str) -> None:
        if self.isVisible():
            self.update()

    def _on_reduced_motion_changed(self, _enabled: bool) -> None:
        if self.isVisible():
            self.update()

    def _update_accessible_description(self) -> None:
        view = self._presenter.view
        if self._presenter.unavailable:
            key = ("unavailable",)
            if key != self._last_a11y_semantic:
                self._last_a11y_semantic = key
                self.setAccessibleDescription("Twin unavailable.")
            return
        if view is None:
            key = ("no_data",)
            if key != self._last_a11y_semantic:
                self._last_a11y_semantic = key
                self.setAccessibleDescription("No twin data available.")
            return
        wf = view.snapshot.workflow
        key = (
            view.snapshot.mode,
            wf.phase if wf else "",
            view.alarms[0].code if view.alarms else None,
        )
        if key == self._last_a11y_semantic:
            return
        self._last_a11y_semantic = key
        mode = "Simulated" if view.snapshot.mode is Mode.SIMULATED else "Live"
        phase = wf.phase if wf and wf.phase else "idle"
        self.setAccessibleDescription(f"{mode} cutaway, phase {phase}.")

    def paintEvent(self, event: QtGui.QPaintEvent) -> None:  # type: ignore[override]
        del event
        self._paint_count += 1
        painter = QtGui.QPainter(self)
        try:
            painter.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing, True)
            painter.setRenderHint(QtGui.QPainter.RenderHint.TextAntialiasing, True)
            if self._injected_paint_error is not None:
                raise self._injected_paint_error
            pal = resolve_twin_palette(self.palette())
            rect = QtCore.QRectF(self.rect())
            if self._presenter.unavailable:
                self._paint_unavailable(painter, rect, pal)
                return

            view = self._presenter.view
            geometry = view.snapshot.geometry if view is not None else None
            geom_key = (geometry.revision, geometry.settings_sha256) if geometry is not None else (-1, "")
            tr_key = (geom_key, self.width(), self.height(), self._compact)
            if tr_key == self._last_transform_key and self._last_transform is not None:
                transform = self._last_transform
            else:
                transform = build_cutaway_transform(geometry, rect, compact=self._compact)
                self._last_transform = transform
                self._last_transform_key = tr_key

            dpr = max(1.0, float(self.devicePixelRatioF()))
            cache_key = (
                geom_key,
                self.width(),
                self.height(),
                round(dpr, 3),
                pal.key,
                self._compact,
            )
            static_pix = self._cache.get_or_render(
                cache_key,
                self.size(),
                dpr,
                lambda p: self._paint_static_layer(p, rect, geometry, transform, pal),
            )
            painter.setCompositionMode(QtGui.QPainter.CompositionMode.CompositionMode_Source)
            painter.drawPixmap(0, 0, static_pix)
            painter.setCompositionMode(QtGui.QPainter.CompositionMode.CompositionMode_SourceOver)
            if view is not None:
                self._paint_dynamic_layer(painter, rect, view, transform, pal)
        except Exception as exc:
            self._presenter.report_render_error(exc)
            pal = resolve_twin_palette(self.palette())
            self._paint_unavailable(painter, QtCore.QRectF(self.rect()), pal)
        finally:
            painter.end()

    def _paint_unavailable(
        self,
        painter: QtGui.QPainter,
        rect: QtCore.QRectF,
        pal: TwinPalette,
    ) -> None:
        inner = rect.adjusted(1.0, 1.0, -1.0, -1.0)
        painter.setPen(QtGui.QPen(pal.fault_border, 1.2))
        painter.setBrush(pal.surface)
        painter.drawRoundedRect(inner, 8.0, 8.0)
        painter.setPen(pal.fault_text)
        painter.setFont(self._scaled_font(10 if self._compact else 13, bold=True))
        painter.drawText(
            inner.adjusted(6.0, 6.0, -6.0, -6.0),
            QtCore.Qt.AlignmentFlag.AlignCenter | QtCore.Qt.TextFlag.TextWordWrap,
            "Twin\nunavailable" if self._compact else "Twin unavailable",
        )

    def _paint_static_layer(
        self,
        painter: QtGui.QPainter,
        rect: QtCore.QRectF,
        geometry: TwinGeometry | None,
        tr: CutawayTransform,
        pal: TwinPalette,
    ) -> None:
        # 1. Fill opaque card surround (matches enclosing glass card) then warm UMN glass backdrop.
        painter.fillRect(rect, composite_over(pal.surface, pal.canvas_top))
        inner = rect.adjusted(0.5, 0.5, -0.5, -0.5)
        bg_grad = QtGui.QLinearGradient(inner.topLeft(), inner.bottomRight())
        bg_grad.setColorAt(0.0, pal.canvas_top)
        bg_grad.setColorAt(1.0, pal.canvas_bottom)
        radius = 8.0 if self._compact else 12.0
        painter.setPen(QtGui.QPen(pal.outline, 1.0))
        painter.setBrush(bg_grad)
        painter.drawRoundedRect(inner, radius, radius)

        if self._compact:
            self._paint_static_compact(painter, geometry, tr, pal)
            return

        # 2. Full cutaway: outer vacuum line (static tubing + pump/valve housing).
        if self._show_vacuum:
            self._paint_vacuum_assembly_static(painter, tr, pal)

        # 3. Outer mu-metal / cryostat shield cutaway with 3-pass soft shadow + brushed metal + grain.
        inst = tr.instrument_rect
        cx = tr.center_x
        shield_top = tr.top_y + 2.0
        shield_bot = tr.bottom_y - 2.0
        shield_rect = QtCore.QRectF(cx - tr.shield_r, shield_top, tr.shield_r * 2.0, max(24.0, shield_bot - shield_top))

        # 3-pass soft shadow (offsets 2/4/6 px, alpha 11/7/4% light, 17/9/5% dark).
        shield_path = QtGui.QPainterPath()
        shield_path.addRoundedRect(shield_rect, 10.0, 10.0)
        for offset, alpha in zip((6.0, 4.0, 2.0), reversed(pal.shadow_alphas)):
            painter.save()
            painter.translate(offset * 0.7, offset)
            sh_col = QtGui.QColor(0, 0, 0)
            sh_col.setAlphaF(alpha)
            painter.setPen(QtCore.Qt.PenStyle.NoPen)
            painter.setBrush(sh_col)
            painter.drawPath(shield_path)
            painter.restore()

        if tr.calibrated:
            # Solid brushed metal outer shell with top flange collar.
            metal_grad = _build_metal_brush(shield_rect.left(), shield_rect.right(), pal)
            painter.setPen(QtCore.Qt.PenStyle.NoPen)
            painter.setBrush(metal_grad)
            painter.drawPath(shield_path)
            _paint_brushed_grain(painter, shield_path, shield_rect)

            # Top machined collar flange with precision fastener pins.
            flange_rect = QtCore.QRectF(
                shield_rect.left() - 6.0,
                shield_rect.top() - 4.0,
                shield_rect.width() + 12.0,
                9.0,
            )
            flange_path = QtGui.QPainterPath()
            flange_path.addRoundedRect(flange_rect, 3.0, 3.0)
            painter.setBrush(_build_metal_brush(flange_rect.left(), flange_rect.right(), pal))
            painter.setPen(QtGui.QPen(pal.metal_stops[-1], 1.0))
            painter.drawPath(flange_path)
            # Subtle flange specular highlight + corner bolts.
            hi_flange = QtGui.QColor(255, 255, 255, 95 if not pal.dark else 60)
            painter.setPen(QtGui.QPen(hi_flange, 1.0))
            painter.drawLine(
                QtCore.QPointF(flange_rect.left() + 3.0, flange_rect.top() + 1.5),
                QtCore.QPointF(flange_rect.right() - 3.0, flange_rect.top() + 1.5),
            )
            bolt_col = pal.metal_stops[-1]
            painter.setPen(QtCore.Qt.PenStyle.NoPen)
            painter.setBrush(bolt_col)
            for bx in (flange_rect.left() + 5.0, flange_rect.right() - 5.0):
                painter.drawEllipse(QtCore.QPointF(bx, flange_rect.center().y()), 1.5, 1.5)

            # Bottom cryogenic end-cap seam ring.
            seam_y = shield_rect.bottom() - 8.0
            painter.setPen(QtGui.QPen(pal.metal_stops[-1], 0.9))
            painter.drawLine(QtCore.QPointF(shield_rect.left() + 1.5, seam_y), QtCore.QPointF(shield_rect.right() - 1.5, seam_y))

            # 1 px crisp outer contour.
            painter.setPen(QtGui.QPen(pal.metal_stops[-1], 1.0))
            painter.setBrush(QtCore.Qt.BrushStyle.NoBrush)
            painter.drawPath(shield_path)

            # Double-wall vacuum jacket divider between outer shield and inner dewar.
            jacket_r = (tr.shield_r + tr.dewar_r) * 0.5
            if tr.shield_r - tr.dewar_r >= 7.0:
                jacket_col = QtGui.QColor(pal.metal_stops[-1])
                jacket_col.setAlphaF(0.45)
                painter.setPen(QtGui.QPen(jacket_col, 0.8))
                painter.drawRoundedRect(
                    QtCore.QRectF(cx - jacket_r, shield_rect.top() + 6.0, jacket_r * 2.0, max(16.0, shield_rect.height() - 13.0)),
                    8.0,
                    8.0,
                )

            # 4. Nested dewar chamber + dark inner shadow strip + cutaway wall bevel.
            dewar_rect = QtCore.QRectF(
                cx - tr.dewar_r,
                shield_rect.top() + 8.0,
                tr.dewar_r * 2.0,
                max(16.0, shield_rect.height() - 16.0),
            )
            dewar_path = QtGui.QPainterPath()
            dewar_path.addRoundedRect(dewar_rect, 7.0, 7.0)
            dewar_grad = QtGui.QLinearGradient(dewar_rect.left(), 0.0, dewar_rect.right(), 0.0)
            dewar_grad.setColorAt(0.0, pal.dewar_cavity.darker(125))
            dewar_grad.setColorAt(0.28, pal.dewar_cavity.lighter(118))
            dewar_grad.setColorAt(0.55, pal.dewar_cavity.lighter(128))
            dewar_grad.setColorAt(1.0, pal.dewar_cavity.darker(135))
            painter.setPen(QtGui.QPen(pal.metal_stops[1], 1.0))
            painter.setBrush(dewar_grad)
            painter.drawPath(dewar_path)

            # Dark dewar shadow strip on left interior wall for cylindrical depth.
            painter.save()
            painter.setClipPath(dewar_path)
            strip_w = max(5.0, tr.dewar_r * 0.24)
            strip_grad = QtGui.QLinearGradient(dewar_rect.left(), 0.0, dewar_rect.left() + strip_w, 0.0)
            strip_grad.setColorAt(0.0, pal.dewar_shadow)
            strip_end = QtGui.QColor(pal.dewar_shadow)
            strip_end.setAlpha(0)
            strip_grad.setColorAt(1.0, strip_end)
            painter.fillRect(
                QtCore.QRectF(dewar_rect.left(), dewar_rect.top(), strip_w, dewar_rect.height()),
                strip_grad,
            )
            # Subtle inner highlight on right cavity wall.
            hi_col = QtGui.QColor(255, 255, 255, 22 if not pal.dark else 18)
            painter.fillRect(
                QtCore.QRectF(dewar_rect.right() - 2.5, dewar_rect.top(), 2.0, dewar_rect.height()),
                hi_col,
            )
            painter.restore()
        else:
            # Uncalibrated: outlined fixed-order stack without numeric distances.
            painter.setPen(QtGui.QPen(pal.muted, 1.2, QtCore.Qt.PenStyle.DashLine))
            fill = QtGui.QColor(pal.surface)
            fill.setAlphaF(0.65)
            painter.setBrush(fill)
            painter.drawPath(shield_path)

        # 5. Pickup cavity + coils + sense band at exact station coordinates.
        stations = geometry.stations if geometry is not None else ()
        self._paint_stations_static(painter, stations, tr, pal)

        # 6. Translucent quartz tube down center axis with specular glint & offset glass edges.
        tube_top = max(rect.top() + 24.0, shield_rect.top() - 10.0)
        tube_bot = shield_rect.bottom() - 8.0
        tube_rect = QtCore.QRectF(cx - tr.quartz_r, tube_top, tr.quartz_r * 2.0, max(16.0, tube_bot - tube_top))
        self._paint_quartz_tube(painter, tube_rect, pal)

        # 7. Calibrated left cm ruler (44 px).
        if tr.calibrated:
            self._paint_cm_ruler(painter, tr, pal)

        # 8. Station leaders & collision-staggered labels on right.
        self._paint_station_callouts(painter, stations, tr, pal)

        # 9. Bottom calibration caption if illustrative diameters or uncalibrated.
        caption = calibration_caption(geometry)
        if not tr.calibrated or not tr.diameters_calibrated:
            cap_rect = QtCore.QRectF(rect.left() + 10.0, rect.bottom() - 19.0, rect.width() - 20.0, 15.0)
            painter.setFont(self._scaled_font(10, bold=not tr.calibrated))
            painter.setPen(pal.warning_text if not tr.calibrated else pal.muted)
            painter.drawText(cap_rect, QtCore.Qt.AlignmentFlag.AlignCenter, caption)

    def _paint_static_compact(
        self,
        painter: QtGui.QPainter,
        geometry: TwinGeometry | None,
        tr: CutawayTransform,
        pal: TwinPalette,
    ) -> None:
        """92x76 compact thumbnail: shield outline, quartz axis, station marks only."""
        cx = tr.center_x
        shield_rect = QtCore.QRectF(
            cx - tr.shield_r,
            tr.top_y + 1.0,
            tr.shield_r * 2.0,
            max(12.0, tr.bottom_y - tr.top_y - 2.0),
        )
        # Subtle clean shield outline + inner bore (no grain, no shadows, no labels).
        shell_fill = QtGui.QColor(pal.metal_stops[2])
        shell_fill.setAlphaF(0.24 if not pal.dark else 0.30)
        painter.setPen(QtGui.QPen(pal.metal_stops[-1] if not pal.dark else pal.metal_stops[1], 1.0))
        painter.setBrush(shell_fill)
        painter.drawRoundedRect(shield_rect, 4.0, 4.0)

        dewar_rect = QtCore.QRectF(
            cx - tr.dewar_r,
            shield_rect.top() + 3.0,
            tr.dewar_r * 2.0,
            max(8.0, shield_rect.height() - 6.0),
        )
        painter.setPen(QtCore.Qt.PenStyle.NoPen)
        painter.setBrush(pal.dewar_cavity)
        painter.drawRoundedRect(dewar_rect, 3.0, 3.0)

        # Station marks (clean horizontal ticks / bands).
        if geometry is not None:
            for st in geometry.stations:
                sy = tr.station_y(st)
                if sy is None:
                    continue
                if st.kind is StationKind.SQUID:
                    col = pal.teal
                    painter.setPen(QtGui.QPen(col, 1.5))
                    painter.drawLine(QtCore.QPointF(cx - tr.dewar_r + 2.0, sy), QtCore.QPointF(cx + tr.dewar_r - 2.0, sy))
                elif st.kind in (StationKind.AF_AXIAL, StationKind.AF_TRANSVERSE, StationKind.IRM):
                    col = pal.copper_stops[1]
                    painter.setPen(QtGui.QPen(col, 1.5))
                    painter.drawLine(QtCore.QPointF(cx - tr.coil_r, sy), QtCore.QPointF(cx - tr.quartz_r - 1.0, sy))
                    painter.drawLine(QtCore.QPointF(cx + tr.quartz_r + 1.0, sy), QtCore.QPointF(cx + tr.coil_r, sy))
                else:
                    col = pal.muted
                    painter.setPen(QtGui.QPen(col, 1.0))
                    painter.drawLine(QtCore.QPointF(cx - tr.dewar_r + 3.0, sy), QtCore.QPointF(cx - tr.quartz_r - 1.5, sy))
                    painter.drawLine(QtCore.QPointF(cx + tr.quartz_r + 1.5, sy), QtCore.QPointF(cx + tr.dewar_r - 3.0, sy))

        # Centered 2 px quartz axis.
        q_col = QtGui.QColor(pal.quartz_tint)
        q_col.setAlphaF(0.45)
        painter.setPen(QtGui.QPen(q_col, 2.0))
        painter.drawLine(QtCore.QPointF(cx, shield_rect.top()), QtCore.QPointF(cx, shield_rect.bottom()))

    def _paint_stations_static(
        self,
        painter: QtGui.QPainter,
        stations: tuple[Station, ...],
        tr: CutawayTransform,
        pal: TwinPalette,
    ) -> None:
        cx = tr.center_x
        by_kind = {st.kind: st for st in stations}

        # Dark SQUID pickup cavity + teal sense band.
        squid = by_kind.get(StationKind.SQUID)
        if squid is not None and squid.enabled:
            sy = tr.station_y(squid)
            if sy is not None:
                half_h = max(14.0, tr.station_half_height_px(squid))
                cav_r = min(tr.dewar_r - 3.0, tr.cavity_r)
                cav_rect = QtCore.QRectF(cx - cav_r, sy - half_h, cav_r * 2.0, half_h * 2.0)
                if tr.calibrated:
                    painter.setPen(QtGui.QPen(pal.teal, 1.0, QtCore.Qt.PenStyle.DotLine))
                    painter.setBrush(pal.pickup_cavity)
                    painter.drawRoundedRect(cav_rect, 5.0, 5.0)
                # Teal sense band flanking quartz bore.
                band_h = min(half_h * 0.72, 14.0)
                sense_fill = QtGui.QColor(pal.teal)
                sense_fill.setAlphaF(0.28)
                painter.setPen(QtGui.QPen(pal.teal, 1.3))
                painter.setBrush(sense_fill)
                band_w = max(5.0, min(cav_r - tr.quartz_r - 2.5, 13.0))
                left_band = QtCore.QRectF(cx - tr.quartz_r - 2.0 - band_w, sy - band_h, band_w, band_h * 2.0)
                right_band = QtCore.QRectF(cx + tr.quartz_r + 2.0, sy - band_h, band_w, band_h * 2.0)
                painter.drawRoundedRect(left_band, 2.5, 2.5)
                painter.drawRoundedRect(right_band, 2.5, 2.5)
                # Subtle sense coil horizontal loops.
                loop_pen = QtGui.QPen(pal.teal, 0.9)
                painter.setPen(loop_pen)
                for dy in (-band_h * 0.45, 0.0, band_h * 0.45):
                    painter.drawLine(
                        QtCore.QPointF(left_band.left() + 1.5, sy + dy),
                        QtCore.QPointF(left_band.right() - 1.5, sy + dy),
                    )
                    painter.drawLine(
                        QtCore.QPointF(right_band.left() + 1.5, sy + dy),
                        QtCore.QPointF(right_band.right() - 1.5, sy + dy),
                    )

        # Susceptibility bridge coil (warm bronze-copper bobbin).
        susc = by_kind.get(StationKind.SUSCEPTIBILITY)
        if susc is not None and susc.enabled:
            sy = tr.station_y(susc)
            if sy is not None:
                half_h = max(7.0, min(14.0, tr.station_half_height_px(susc)))
                r_out = min(tr.dewar_r - 4.0, tr.station_radius_px(susc))
                bob_w = max(5.0, r_out - tr.quartz_r - 2.0)
                olive_tint = QtGui.QColor(92, 132, 98, 70)
                _paint_copper_bobbin(
                    painter,
                    QtCore.QRectF(cx - tr.quartz_r - 2.0 - bob_w, sy - half_h, bob_w, half_h * 2.0),
                    pal,
                    tint=olive_tint,
                )
                _paint_copper_bobbin(
                    painter,
                    QtCore.QRectF(cx + tr.quartz_r + 2.0, sy - half_h, bob_w, half_h * 2.0),
                    pal,
                    tint=olive_tint,
                )

        # AF Axial (inner copper rings) & AF Transverse (outer opposed saddles).
        af_ax = by_kind.get(StationKind.AF_AXIAL)
        af_tr = by_kind.get(StationKind.AF_TRANSVERSE)
        if af_ax is not None and af_ax.enabled:
            sy = tr.station_y(af_ax)
            if sy is not None:
                half_h = max(8.0, min(18.0, tr.station_half_height_px(af_ax)))
                r_out = min(tr.dewar_r - 4.0, tr.station_radius_px(af_ax))
                ring_w = max(6.0, min(14.0, (r_out - tr.quartz_r - 2.0) * 0.62))
                _paint_copper_bobbin(
                    painter,
                    QtCore.QRectF(cx - tr.quartz_r - 2.0 - ring_w, sy - half_h, ring_w, half_h * 2.0),
                    pal,
                )
                _paint_copper_bobbin(
                    painter,
                    QtCore.QRectF(cx + tr.quartz_r + 2.0, sy - half_h, ring_w, half_h * 2.0),
                    pal,
                )
                if af_tr is not None and af_tr.enabled:
                    sy_t = tr.station_y(af_tr)
                    if sy_t is not None:
                        sad_w = max(4.0, min(9.0, r_out - tr.quartz_r - 2.0 - ring_w - 2.0))
                        sad_h = half_h * 0.78
                        if sad_w >= 3.5:
                            _paint_copper_bobbin(
                                painter,
                                QtCore.QRectF(cx - tr.quartz_r - 4.0 - ring_w - sad_w, sy_t - sad_h, sad_w, sad_h * 2.0),
                                pal,
                                vertical_hatches=True,
                            )
                            _paint_copper_bobbin(
                                painter,
                                QtCore.QRectF(cx + tr.quartz_r + 4.0 + ring_w, sy_t - sad_h, sad_w, sad_h * 2.0),
                                pal,
                                vertical_hatches=True,
                            )

        # IRM / ARM winding (distinct bobbin if separated, or shared housing accent if coinciding).
        irm = by_kind.get(StationKind.IRM)
        if irm is not None and irm.enabled:
            sy = tr.station_y(irm)
            if sy is not None:
                af_y = tr.station_y(af_ax) if af_ax is not None and af_ax.enabled else None
                coincides = af_y is not None and abs(sy - af_y) < 4.0
                if not coincides:
                    half_h = max(6.0, min(12.0, tr.station_half_height_px(irm) * 0.85))
                    r_out = min(tr.dewar_r - 4.0, tr.station_radius_px(irm))
                    bob_w = max(5.0, r_out - tr.quartz_r - 2.0)
                    crimson_tint = QtGui.QColor(122, 2, 25, 58)
                    _paint_copper_bobbin(
                        painter,
                        QtCore.QRectF(cx - tr.quartz_r - 2.0 - bob_w, sy - half_h, bob_w, half_h * 2.0),
                        pal,
                        tint=crimson_tint,
                    )
                    _paint_copper_bobbin(
                        painter,
                        QtCore.QRectF(cx + tr.quartz_r + 2.0, sy - half_h, bob_w, half_h * 2.0),
                        pal,
                        tint=crimson_tint,
                    )

        # LOAD & ZERO subtle reference datum brackets across bore.
        for kind in (StationKind.LOAD, StationKind.ZERO):
            st = by_kind.get(kind)
            if st is None or not st.enabled:
                continue
            sy = tr.station_y(st)
            if sy is None:
                continue
            datum_col = QtGui.QColor(pal.gold if kind is StationKind.LOAD else pal.muted)
            datum_col.setAlphaF(0.65)
            painter.setPen(QtGui.QPen(datum_col, 1.0, QtCore.Qt.PenStyle.DashLine))
            span_r = tr.dewar_r - 4.0
            painter.drawLine(QtCore.QPointF(cx - span_r, sy), QtCore.QPointF(cx - tr.quartz_r - 1.5, sy))
            painter.drawLine(QtCore.QPointF(cx + tr.quartz_r + 1.5, sy), QtCore.QPointF(cx + span_r, sy))

    def _paint_quartz_tube(
        self,
        painter: QtGui.QPainter,
        tube_rect: QtCore.QRectF,
        pal: TwinPalette,
    ) -> None:
        """Translucent quartz bore: #AEDEF1 12-24% alpha, two offset walls, 1 px white glint."""
        q_grad = QtGui.QLinearGradient(tube_rect.left(), 0.0, tube_rect.right(), 0.0)
        edge_col = QtGui.QColor(pal.quartz_tint)
        edge_col.setAlphaF(0.24)
        mid_col = QtGui.QColor(pal.quartz_tint)
        mid_col.setAlphaF(0.12)
        q_grad.setColorAt(0.0, edge_col)
        q_grad.setColorAt(0.25, mid_col)
        q_grad.setColorAt(0.75, mid_col)
        q_grad.setColorAt(1.0, edge_col)
        painter.setPen(QtCore.Qt.PenStyle.NoPen)
        painter.setBrush(q_grad)
        painter.drawRoundedRect(tube_rect, 2.0, 2.0)

        # Two offset translucent glass walls (outer + inner).
        outer_wall = QtGui.QColor(pal.quartz_tint)
        outer_wall.setAlphaF(0.55)
        inner_wall = QtGui.QColor(255, 255, 255)
        inner_wall.setAlphaF(0.26)
        painter.setPen(QtGui.QPen(outer_wall, 1.0))
        painter.drawLine(tube_rect.topLeft(), tube_rect.bottomLeft())
        painter.drawLine(tube_rect.topRight(), tube_rect.bottomRight())
        painter.setPen(QtGui.QPen(inner_wall, 0.8))
        painter.drawLine(
            QtCore.QPointF(tube_rect.left() + 1.6, tube_rect.top() + 1.0),
            QtCore.QPointF(tube_rect.left() + 1.6, tube_rect.bottom() - 1.0),
        )
        painter.drawLine(
            QtCore.QPointF(tube_rect.right() - 1.6, tube_rect.top() + 1.0),
            QtCore.QPointF(tube_rect.right() - 1.6, tube_rect.bottom() - 1.0),
        )

        # Crisp 1 px white specular highlight (46% light / 62% dark).
        glint = QtGui.QColor(255, 255, 255)
        glint.setAlphaF(pal.quartz_glint_alpha)
        glint_x = tube_rect.left() + max(2.2, tube_rect.width() * 0.27)
        painter.setPen(QtGui.QPen(glint, 1.0))
        painter.drawLine(QtCore.QPointF(glint_x, tube_rect.top() + 2.0), QtCore.QPointF(glint_x, tube_rect.bottom() - 2.0))

    def _vacuum_tube_path(self, tr: CutawayTransform) -> tuple[QtGui.QPainterPath, QtCore.QRectF]:
        """Elbowed 3 px vacuum tube outside the left shield wall + pump/valve module."""
        port_x = tr.center_x - tr.shield_r
        port_y = tr.top_y + min(42.0, (tr.bottom_y - tr.top_y) * 0.20)
        elbow_x = max(tr.ruler_rect.right() + 10.0, port_x - 16.0)
        pump_y = tr.bottom_y - 28.0
        path = QtGui.QPainterPath()
        path.moveTo(port_x, port_y)
        path.lineTo(elbow_x, port_y)
        path.lineTo(elbow_x, pump_y)
        pump_rect = QtCore.QRectF(elbow_x - 11.0, pump_y, 22.0, 18.0)
        return path, pump_rect

    def _paint_vacuum_assembly_static(
        self,
        painter: QtGui.QPainter,
        tr: CutawayTransform,
        pal: TwinPalette,
    ) -> None:
        if tr.instrument_rect.width() < tr.shield_r * 2.0 + 30.0:
            return
        path, pump_rect = self._vacuum_tube_path(tr)
        pipe_outer = QtGui.QPen(pal.metal_stops[-1], 4.2, QtCore.Qt.PenStyle.SolidLine, QtCore.Qt.PenCapStyle.RoundCap, QtCore.Qt.PenJoinStyle.RoundJoin)
        pipe_inner = QtGui.QPen(pal.metal_stops[1], 2.2, QtCore.Qt.PenStyle.SolidLine, QtCore.Qt.PenCapStyle.RoundCap, QtCore.Qt.PenJoinStyle.RoundJoin)
        painter.setBrush(QtCore.Qt.BrushStyle.NoBrush)
        painter.setPen(pipe_outer)
        painter.drawPath(path)
        painter.setPen(pipe_inner)
        painter.drawPath(path)

        # Valve collar midway along vertical drop.
        valve_y = (tr.top_y + tr.bottom_y) * 0.52
        elbow_x = pump_rect.center().x()
        valve_rect = QtCore.QRectF(elbow_x - 5.0, valve_y - 4.0, 10.0, 8.0)
        painter.setPen(QtGui.QPen(pal.metal_stops[-1], 1.0))
        painter.setBrush(pal.metal_stops[2])
        painter.drawRoundedRect(valve_rect, 2.0, 2.0)

        # Pump housing.
        painter.setBrush(_build_metal_brush(pump_rect.left(), pump_rect.right(), pal))
        painter.drawRoundedRect(pump_rect, 4.0, 4.0)
        painter.setFont(self._scaled_font(8, bold=True))
        painter.setPen(pal.ink if not pal.dark else QtGui.QColor("#F4EEF0"))
        painter.drawText(pump_rect, QtCore.Qt.AlignmentFlag.AlignCenter, "VAC")

    def _paint_cm_ruler(
        self,
        painter: QtGui.QPainter,
        tr: CutawayTransform,
        pal: TwinPalette,
    ) -> None:
        spine_x = tr.ruler_rect.right() - 2.0
        painter.setPen(QtGui.QPen(pal.outline, 1.0))
        painter.drawLine(QtCore.QPointF(spine_x, tr.top_y), QtCore.QPointF(spine_x, tr.bottom_y))

        font = self._scaled_font(10)
        painter.setFont(font)
        painter.setPen(pal.muted)
        painter.drawText(
            QtCore.QRectF(tr.ruler_rect.left(), tr.top_y - 16.0, tr.ruler_rect.width() - 4.0, 13.0),
            QtCore.Qt.AlignmentFlag.AlignRight | QtCore.Qt.AlignmentFlag.AlignVCenter,
            "cm",
        )
        ticks = tr.ruler_ticks()
        for z_cm, y in ticks:
            painter.setPen(QtGui.QPen(pal.muted, 1.0))
            painter.drawLine(QtCore.QPointF(spine_x - 5.0, y), QtCore.QPointF(spine_x, y))
            label = f"{z_cm:.0f}" if abs(z_cm - round(z_cm)) < 1e-6 else f"{z_cm:.1f}"
            painter.drawText(
                QtCore.QRectF(tr.ruler_rect.left(), y - 7.0, tr.ruler_rect.width() - 9.0, 14.0),
                QtCore.Qt.AlignmentFlag.AlignRight | QtCore.Qt.AlignmentFlag.AlignVCenter,
                label,
            )

    def _paint_station_callouts(
        self,
        painter: QtGui.QPainter,
        stations: tuple[Station, ...],
        tr: CutawayTransform,
        pal: TwinPalette,
    ) -> None:
        raw_items: list[tuple[float, str, StationKind]] = []
        # Coalesce coincident AF Axial + AF Transverse + ARM into one clean combined callout when at exact same z.
        af_y: float | None = None
        af_parts: list[str] = []
        other: list[Station] = []
        for st in stations:
            if not st.enabled:
                continue
            sy = tr.station_y(st)
            if sy is None:
                continue
            if tr.calibrated and st.kind in (StationKind.AF_AXIAL, StationKind.AF_TRANSVERSE, StationKind.ARM):
                if af_y is None or abs(sy - af_y) < 1.5:
                    af_y = sy if af_y is None else af_y
                    af_parts.append(
                        {"AF_AXIAL": "AF Ax", "AF_TRANSVERSE": "Tr", "ARM": "ARM"}[st.kind.name]
                    )
                    continue
            other.append(st)

        if af_y is not None and af_parts:
            raw_items.append((af_y, " / ".join(af_parts), StationKind.AF_AXIAL))
        for st in other:
            sy = tr.station_y(st)
            if sy is not None:
                raw_items.append((sy, _STATION_LABELS[st.kind], st.kind))

        placed = stagger_callouts(
            raw_items,
            min_gap=16.0,
            y_min=tr.callout_rect.top() + 8.0,
            y_max=tr.callout_rect.bottom() - 8.0,
        )
        anchor_x = tr.center_x + tr.shield_r + 2.0
        elbow_x = tr.callout_rect.left() - 2.0
        text_x = tr.callout_rect.left() + 4.0
        text_w = max(40.0, tr.callout_rect.width() - 6.0)
        font = self._scaled_font(11, bold=False)
        painter.setFont(font)

        for anchor_y, label_y, text, kind in placed:
            accent = pal.teal if kind is StationKind.SQUID else pal.muted
            leader_pen = QtGui.QPen(accent, 1.0)
            painter.setPen(leader_pen)
            leader = QtGui.QPainterPath()
            leader.moveTo(anchor_x, anchor_y)
            leader.lineTo(elbow_x - 6.0, anchor_y)
            leader.lineTo(elbow_x, label_y)
            leader.lineTo(text_x - 2.0, label_y)
            painter.drawPath(leader)

            # Anchor dot on shield edge.
            painter.setBrush(accent)
            painter.drawEllipse(QtCore.QPointF(anchor_x, anchor_y), 1.8, 1.8)

            # Label text with high contrast.
            painter.setPen(pal.teal if kind is StationKind.SQUID else pal.ink)
            elided = painter.fontMetrics().elidedText(text, QtCore.Qt.TextElideMode.ElideRight, int(text_w))
            painter.drawText(
                QtCore.QRectF(text_x, label_y - 8.0, text_w, 16.0),
                QtCore.Qt.AlignmentFlag.AlignLeft | QtCore.Qt.AlignmentFlag.AlignVCenter,
                elided,
            )

    def _paint_dynamic_layer(
        self,
        painter: QtGui.QPainter,
        rect: QtCore.QRectF,
        view: TwinView,
        tr: CutawayTransform,
        pal: TwinPalette,
    ) -> None:
        # 1. Dynamic vacuum suction dashes (full cutaway only, confirmed valve+pump only).
        if self._show_vacuum and not self._compact:
            self._paint_vacuum_dynamic(painter, view, tr, pal)

        # 2. Energized coil glows (driven strictly by envelope / IRM fade, never by requested target alone).
        self._paint_coil_glows(painter, view, tr, pal)

        # 3. Requested target ghost (gold dashed 4 on / 3 off, clamped with leader if offscreen).
        self._paint_target_ghost(painter, view, tr, pal)

        # 4. Moving quartz rod + specimen + rotation stripe + speed chevron.
        self._paint_specimen_and_rod(painter, view, tr, pal)

        # 5. End-view 14 px turning dial at top drive head (full view only).
        if not self._compact:
            self._paint_turn_dial(painter, view, tr, pal)

        # 6. SIMULATED 45-degree 1 px hatching at 6 px spacing over instrument cutaway (never over text).
        if view.snapshot.mode is Mode.SIMULATED:
            hatch_rect = tr.instrument_rect.adjusted(1.0, 1.0, -1.0, -1.0)
            _paint_simulated_hatching(painter, hatch_rect, pal)

    def _paint_vacuum_dynamic(
        self,
        painter: QtGui.QPainter,
        view: TwinView,
        tr: CutawayTransform,
        pal: TwinPalette,
    ) -> None:
        vac = view.snapshot.vacuum
        if vac is None or tr.instrument_rect.width() < tr.shield_r * 2.0 + 30.0:
            return
        path, pump_rect = self._vacuum_tube_path(tr)
        # Status LED on pump housing.
        if vac.fault:
            lamp = pal.fault_border
        elif vac.pump_on is True and vac.valve_connected is True:
            lamp = pal.teal
        elif vac.pump_on is True:
            lamp = pal.gold
        else:
            lamp = pal.muted
        painter.setPen(QtCore.Qt.PenStyle.NoPen)
        painter.setBrush(lamp)
        painter.drawEllipse(QtCore.QPointF(pump_rect.right() - 4.0, pump_rect.top() + 4.0), 2.3, 2.3)

        # Paint modelled suction dashes ONLY for confirmed connected valve + powered pump and no fault.
        if vac.valve_connected is True and vac.pump_on is True and not vac.fault:
            dash_pen = QtGui.QPen(pal.teal, 1.8)
            dash_pen.setDashPattern([4.0, 5.0])
            if not self._presenter.reduced_motion:
                dash_pen.setDashOffset(-(self._presenter.current_time_s * 14.0) % 9.0)
            painter.setPen(dash_pen)
            painter.setBrush(QtCore.Qt.BrushStyle.NoBrush)
            painter.drawPath(path)

    def _field_glow_strength(self, fv: FieldView, view: TwinView) -> tuple[float, QtGui.QColor]:
        """Return (0..1 strength, base glow color); 0 when off, stale, fault, or unverified."""
        if fv.stale or fv.phase in (FieldPhase.OFF, FieldPhase.FAULT, FieldPhase.UNKNOWN, FieldPhase.REQUESTED):
            return 0.0, QtGui.QColor()
        if fv.kind is FieldKind.IRM:
            alpha = self._presenter.irm_flash_alpha(view)
            return alpha, QtGui.QColor("#FDB515")
        if fv.envelope_mT is None and fv.normalized_envelope is None:
            return 0.0, QtGui.QColor()
        if fv.normalized_envelope is not None:
            norm = max(0.0, min(1.0, abs(fv.normalized_envelope)))
        else:
            denom = fv.requested_mT if fv.requested_mT and fv.requested_mT > 0 else None
            if denom is None:
                coil = next((c for c in view.snapshot.geometry.coils if c.kind is fv.kind), None)
                denom = coil.field_max_mT if coil and coil.field_max_mT else None
            if denom is None or denom <= 0:
                denom = max(1.0, abs(fv.envelope_mT or 0.0))
            norm = max(0.0, min(1.0, abs(fv.envelope_mT or 0.0) / denom))
        if norm <= 0.0:
            return 0.0, QtGui.QColor()
        if fv.kind is FieldKind.ARM_BIAS:
            return norm, QtGui.QColor("#67D6C4")
        if fv.kind is FieldKind.AF_TRANSVERSE:
            return norm, QtGui.QColor("#F59E0B")
        return norm, QtGui.QColor("#FDB515")

    def _paint_coil_glows(
        self,
        painter: QtGui.QPainter,
        view: TwinView,
        tr: CutawayTransform,
        pal: TwinPalette,
    ) -> None:
        del pal
        station_map = {
            FieldKind.AF_AXIAL: StationKind.AF_AXIAL,
            FieldKind.AF_TRANSVERSE: StationKind.AF_TRANSVERSE,
            FieldKind.IRM: StationKind.IRM,
            FieldKind.ARM_BIAS: StationKind.ARM,
        }
        stations = {st.kind: st for st in view.snapshot.geometry.stations}
        clip_rect = QtCore.QRectF(
            tr.center_x - tr.dewar_r,
            tr.top_y + 2.0,
            tr.dewar_r * 2.0,
            max(12.0, tr.bottom_y - tr.top_y - 4.0),
        )
        painter.save()
        clip = QtGui.QPainterPath()
        clip.addRoundedRect(clip_rect, 6.0, 6.0)
        painter.setClipPath(clip)

        for fv in view.fields:
            norm, base_col = self._field_glow_strength(fv, view)
            if norm <= 0.0:
                continue
            st = stations.get(station_map[fv.kind])
            if st is None or not st.enabled:
                continue
            sy = tr.station_y(st)
            if sy is None:
                continue
            # Spec: clipped radial gradient extending 8-18 px, opacity 0.1 + 0.45 * norm.
            glow_r = (8.0 + 10.0 * norm) if not self._compact else (6.0 + 6.0 * norm)
            reach = tr.station_radius_px(st) + glow_r
            opacity = min(0.65, 0.10 + 0.45 * norm)
            center = QtCore.QPointF(tr.center_x, sy)
            grad = QtGui.QRadialGradient(center, reach)
            c0 = QtGui.QColor(base_col)
            c0.setAlphaF(opacity)
            c1 = QtGui.QColor(base_col)
            c1.setAlphaF(opacity * 0.42)
            c2 = QtGui.QColor(base_col)
            c2.setAlphaF(0.0)
            grad.setColorAt(0.0, c0)
            grad.setColorAt(0.55, c1)
            grad.setColorAt(1.0, c2)
            painter.setPen(QtCore.Qt.PenStyle.NoPen)
            painter.setBrush(grad)
            painter.drawEllipse(center, reach, reach * 0.82)
        painter.restore()

    def _target_z_cm(self, view: TwinView) -> float | None:
        lift = axis_view(view, Axis.LIFT)
        if lift is None or lift.target is None:
            return None
        # Keep offset consistent with view.specimen_z_cm when both exist.
        if view.specimen_z_cm is not None and lift.position is not None:
            return lift.target - (lift.position - view.specimen_z_cm)
        return lift.target

    def _paint_target_ghost(
        self,
        painter: QtGui.QPainter,
        view: TwinView,
        tr: CutawayTransform,
        pal: TwinPalette,
    ) -> None:
        if not tr.calibrated:
            return
        target_z = self._target_z_cm(view)
        if target_z is None:
            return
        raw_y = tr.z_to_y(target_z)
        clamped_y = max(tr.top_y + 6.0, min(tr.bottom_y - 6.0, raw_y))
        offscreen = abs(raw_y - clamped_y) > 0.5
        cx = tr.center_x

        if self._compact:
            pen = QtGui.QPen(pal.gold, 1.5)
            pen.setDashPattern([3.0, 2.0])
            painter.setPen(pen)
            painter.drawLine(QtCore.QPointF(cx - 7.0, clamped_y), QtCore.QPointF(cx + 7.0, clamped_y))
            return

        # Gold dashed (4 px on / 3 px off) ghost at true target.
        ghost_rect = QtCore.QRectF(cx - 5.0, clamped_y - 6.0, 10.0, 12.0)
        pen = QtGui.QPen(pal.gold, 1.5)
        pen.setDashPattern([4.0, 3.0])
        painter.setPen(pen)
        fill = QtGui.QColor(pal.gold)
        fill.setAlphaF(0.16)
        painter.setBrush(fill)
        painter.drawRoundedRect(ghost_rect, 2.5, 2.5)

        # Horizontal alignment tick into bore.
        painter.drawLine(QtCore.QPointF(cx - tr.quartz_r - 6.0, clamped_y), QtCore.QPointF(cx - 6.0, clamped_y))
        if offscreen:
            # Leader arrow pointing toward offscreen target.
            arrow_dir = -1.0 if raw_y < clamped_y else 1.0
            tip_y = clamped_y + arrow_dir * 9.0
            painter.setPen(QtGui.QPen(pal.gold, 1.5))
            painter.drawLine(QtCore.QPointF(cx + 9.0, clamped_y), QtCore.QPointF(cx + 9.0, tip_y))
            painter.drawLine(QtCore.QPointF(cx + 6.5, tip_y - arrow_dir * 3.0), QtCore.QPointF(cx + 9.0, tip_y))
            painter.drawLine(QtCore.QPointF(cx + 11.5, tip_y - arrow_dir * 3.0), QtCore.QPointF(cx + 9.0, tip_y))

    def _paint_specimen_and_rod(
        self,
        painter: QtGui.QPainter,
        view: TwinView,
        tr: CutawayTransform,
        pal: TwinPalette,
    ) -> None:
        lift = axis_view(view, Axis.LIFT)
        turn = axis_view(view, Axis.TURN)
        if lift is None:
            return

        # Read view.specimen_z_cm directly per binding Addendum #4.
        specimen_z = view.specimen_z_cm
        showing_specimen = specimen_z is not None
        z_draw = specimen_z if showing_specimen else lift.position
        if z_draw is None or not tr.calibrated:
            # In uncalibrated mode, still show rod/specimen only if a station match is absent -> skip numeric placement.
            return

        y_raw = tr.z_to_y(z_draw)
        y = max(tr.top_y + 4.0, min(tr.bottom_y - 4.0, y_raw))
        cx = tr.center_x
        stale = lift.stale

        painter.save()
        if stale:
            painter.setOpacity(0.48)

        # 3 logical px translucent quartz sample rod from top drive head down to specimen/carriage.
        rod_top = tr.top_y - (4.0 if not self._compact else 1.0)
        rod_w = 2.0 if self._compact else 3.0
        rod_rect = QtCore.QRectF(cx - rod_w * 0.5, rod_top, rod_w, max(2.0, y - rod_top - (4.0 if showing_specimen else 0.0)))
        rod_fill = QtGui.QColor(pal.quartz_tint)
        rod_fill.setAlphaF(0.65)
        painter.setPen(QtCore.Qt.PenStyle.NoPen)
        painter.setBrush(rod_fill)
        painter.drawRect(rod_rect)
        rod_edge = QtGui.QPen(QtGui.QColor(255, 255, 255, 160), 0.7)
        if stale:
            rod_edge.setStyle(QtCore.Qt.PenStyle.DashLine)
        painter.setPen(rod_edge)
        painter.drawLine(rod_rect.topLeft(), rod_rect.bottomLeft())

        if showing_specimen:
            w_spec = 7.0 if self._compact else 10.0
            h_spec = 8.0 if self._compact else 12.0
            spec_rect = QtCore.QRectF(cx - w_spec * 0.5, y - h_spec * 0.5, w_spec, h_spec)

            # Quartz-rod collet mount just above specimen capsule.
            if not self._compact:
                collet = QtCore.QRectF(cx - 2.6, spec_rect.top() - 2.5, 5.2, 2.5)
                painter.setPen(QtGui.QPen(pal.metal_stops[-1], 0.8))
                painter.setBrush(pal.metal_stops[1])
                painter.drawRoundedRect(collet, 1.0, 1.0)

            # Opaque metallic gold specimen capsule with ink edge & 3D specular rim.
            spec_grad = QtGui.QLinearGradient(spec_rect.left(), spec_rect.top(), spec_rect.right(), spec_rect.top())
            spec_grad.setColorAt(0.0, QtGui.QColor("#B87600"))
            spec_grad.setColorAt(0.32, QtGui.QColor("#FFF0A8"))
            spec_grad.setColorAt(0.68, pal.gold)
            spec_grad.setColorAt(1.0, QtGui.QColor("#8C5700"))

            edge_pen = QtGui.QPen(pal.ink if not pal.dark else QtGui.QColor("#1B1E26"), 1.2)
            if stale:
                edge_pen.setStyle(QtCore.Qt.PenStyle.DashLine)
            painter.setPen(edge_pen)
            painter.setBrush(spec_grad)
            painter.drawRoundedRect(spec_rect, 2.2, 2.2)

            # 2 px rotation stripe: at yaw 0 deg centered front; moves horizontally as sin(turn),
            # solid on front half (cos >= 0), dashed on back half (cos < 0).
            if turn is not None and turn.position is not None:
                rad = math.radians(turn.position % 360.0)
                stripe_x = cx + math.sin(rad) * (w_spec * 0.36)
                front_half = math.cos(rad) >= 0.0
                stripe_pen = QtGui.QPen(pal.maroon_dark if front_half else pal.ink, 1.8 if not self._compact else 1.4)
                if not front_half:
                    stripe_pen.setDashPattern([2.0, 2.0])
                painter.setPen(stripe_pen)
                painter.drawLine(
                    QtCore.QPointF(stripe_x, spec_rect.top() + 1.5),
                    QtCore.QPointF(stripe_x, spec_rect.bottom() - 1.5),
                )
        else:
            # Height unknown -> draw carriage collar marker + note.
            collar = QtCore.QRectF(cx - 5.0, y - 2.5, 10.0, 5.0)
            painter.setPen(QtGui.QPen(pal.ink, 1.0))
            painter.setBrush(pal.muted)
            painter.drawRoundedRect(collar, 1.5, 1.5)
            if not self._compact:
                painter.setFont(self._scaled_font(9, bold=True))
                painter.setPen(pal.warning_text)
                # Size the box to the (possibly scaled) font so the note never clips.
                metrics = painter.fontMetrics()
                painter.drawText(
                    QtCore.QRectF(cx + 8.0, y - metrics.height() / 2, metrics.horizontalAdvance("Specimen pos unknown") + 4,
                                  metrics.height()),
                    QtCore.Qt.AlignmentFlag.AlignLeft | QtCore.Qt.AlignmentFlag.AlignVCenter,
                    "Specimen pos unknown",
                )

        # Direction chevron beside specimen + crisp speed pill in upper-left viewport (full view only).
        if not self._compact:
            if lift.phase in (MotionPhase.MOVING, MotionPhase.REQUESTED) and lift.direction != 0:
                dy = -1.0 if lift.direction > 0 else 1.0
                chev_x = cx - tr.quartz_r - 9.0
                chev_y = y + dy * 2.0
                painter.setPen(QtGui.QPen(pal.gold, 2.0, QtCore.Qt.PenStyle.SolidLine, QtCore.Qt.PenCapStyle.RoundCap))
                painter.drawLine(QtCore.QPointF(chev_x - 3.5, chev_y - dy * 3.0), QtCore.QPointF(chev_x, chev_y))
                painter.drawLine(QtCore.QPointF(chev_x + 3.5, chev_y - dy * 3.0), QtCore.QPointF(chev_x, chev_y))
                if lift.speed is not None and lift.speed > 0.0:
                    arrow = "▲" if lift.direction > 0 else "▼"
                    pill_y = tr.rect.top() + (29.0 if stale else 8.0)
                    pill_rect = QtCore.QRectF(tr.ruler_rect.right() + 8.0, pill_y, 76.0, 18.0)
                    painter.setPen(QtGui.QPen(pal.gold, 1.0))
                    painter.setBrush(pal.surface_strong)
                    painter.drawRoundedRect(pill_rect, 5.0, 5.0)
                    painter.setFont(self._scaled_font(9, bold=True))
                    painter.setPen(pal.ink)
                    painter.drawText(pill_rect, QtCore.Qt.AlignmentFlag.AlignCenter, f"{arrow} {lift.speed:.1f} cm/s")

            if stale:
                painter.setOpacity(1.0)
                badge = QtCore.QRectF(tr.ruler_rect.right() + 8.0, tr.rect.top() + 8.0, 78.0, 18.0)
                painter.setPen(QtGui.QPen(pal.warning_border, 1.1))
                painter.setBrush(pal.warning_bg)
                painter.drawRoundedRect(badge, 5.0, 5.0)
                painter.setFont(self._scaled_font(9, bold=True))
                painter.setPen(pal.warning_text)
                painter.drawText(badge, QtCore.Qt.AlignmentFlag.AlignCenter, f"Stale · {format_age(lift.age_s)}")

        painter.restore()

    def _paint_turn_dial(
        self,
        painter: QtGui.QPainter,
        view: TwinView,
        tr: CutawayTransform,
        pal: TwinPalette,
    ) -> None:
        """14 px end-view dial at top drive head: 0 deg points right (+X), +deg rotates CCW (+Y up)."""
        turn = axis_view(view, Axis.TURN)
        cx = tr.center_x
        cy = max(16.0, tr.top_y - 16.0)
        radius = 7.0  # 14 px diameter dial face

        # Drive head housing pill.
        housing = QtCore.QRectF(cx - 18.0, cy - 10.0, 36.0, 20.0)
        painter.setPen(QtGui.QPen(pal.metal_stops[-1], 1.0))
        painter.setBrush(_build_metal_brush(housing.left(), housing.right(), pal))
        painter.drawRoundedRect(housing, 5.0, 5.0)

        # Dial face.
        painter.setPen(QtGui.QPen(pal.outline, 1.0))
        painter.setBrush(pal.surface_strong)
        painter.drawEllipse(QtCore.QPointF(cx, cy), radius, radius)

        # +X tick mark.
        painter.setPen(QtGui.QPen(pal.muted, 0.9))
        painter.drawLine(QtCore.QPointF(cx + radius - 2.0, cy), QtCore.QPointF(cx + radius, cy))

        if turn is not None and turn.position is not None:
            wrapped = turn.position % 360.0
            rad = math.radians(wrapped)
            # 0 deg -> right (+X); positive angles rotate CCW (+Y up => smaller screen y).
            tip = QtCore.QPointF(cx + (radius - 1.5) * math.cos(rad), cy - (radius - 1.5) * math.sin(rad))
            painter.setPen(QtGui.QPen(pal.maroon, 1.8, QtCore.Qt.PenStyle.SolidLine, QtCore.Qt.PenCapStyle.RoundCap))
            painter.drawLine(QtCore.QPointF(cx, cy), tip)
            painter.setPen(QtCore.Qt.PenStyle.NoPen)
            painter.setBrush(pal.gold)
            painter.drawEllipse(QtCore.QPointF(cx, cy), 1.8, 1.8)

            # Readout next to drive head.
            painter.setFont(self._scaled_font(10, bold=True))
            painter.setPen(pal.ink)
            speed_txt = f" · {turn.speed:.0f}°/s" if turn.speed and turn.speed > 0.0 else ""
            painter.drawText(
                QtCore.QRectF(housing.right() + 6.0, cy - 8.0, 96.0, 16.0),
                QtCore.Qt.AlignmentFlag.AlignLeft | QtCore.Qt.AlignmentFlag.AlignVCenter,
                f"{wrapped:.0f}°{speed_txt}",
            )
        else:
            painter.setFont(self._scaled_font(10))
            painter.setPen(pal.muted)
            painter.drawText(
                QtCore.QRectF(housing.right() + 6.0, cy - 8.0, 54.0, 16.0),
                QtCore.Qt.AlignmentFlag.AlignLeft | QtCore.Qt.AlignmentFlag.AlignVCenter,
                "—°",
            )


class ChangerInsetWidget(QtWidgets.QWidget):
    """Separate labelled plan-view inset (128-196 px wide) for staggered XY tray or 7-link chain."""

    def __init__(self, presenter: TwinPresenter, *, parent: QtWidgets.QWidget | None = None) -> None:
        super().__init__(parent)
        self._presenter = presenter
        self._last_sig: tuple | None = None
        self.setMinimumWidth(148)
        self.setMaximumWidth(196)
        self.setFixedHeight(168)
        self.setAccessibleName("Changer plan view")
        self._presenter.view_changed.connect(self._on_view_changed)

    def _on_view_changed(self, view: TwinView | None) -> None:
        if not self.isVisible():
            return
        if view is None:
            sig = None
        else:
            snap = view.snapshot
            ch = snap.changer
            sig = (
                snap.epoch,
                snap.geometry.revision,
                snap.geometry.changer.kind,
                snap.geometry.changer.load_slot,
                snap.geometry.changer.slot_bounds,
                None if ch is None else (ch.observed_slot, ch.requested_slot, ch.specimen_held, ch.reference_verified),
            )
        if sig != self._last_sig:
            self._last_sig = sig
            self.update()

    def paintEvent(self, event: QtGui.QPaintEvent) -> None:  # type: ignore[override]
        del event
        painter = QtGui.QPainter(self)
        try:
            painter.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing, True)
            pal = resolve_twin_palette(self.palette())
            rect = QtCore.QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
            painter.setPen(QtGui.QPen(pal.outline, 1.0))
            painter.setBrush(pal.surface)
            painter.drawRoundedRect(rect, 10.0, 10.0)

            view = self._presenter.view
            if view is None or self._presenter.unavailable:
                self._paint_empty(painter, rect, pal, "Changer", "No data")
                return

            geom = view.snapshot.geometry
            changer_geom = geom.changer
            reading = view.snapshot.changer
            issues = set(geom.issues)

            if changer_geom.kind is ChangerKind.TRAY:
                self._paint_tray(painter, rect, changer_geom, reading, issues, pal)
            elif changer_geom.kind is ChangerKind.CHAIN:
                self._paint_chain(painter, rect, changer_geom, reading, issues, pal)
            else:
                slot = reading.observed_slot if reading else None
                subtitle = f"Slot {slot}" if slot is not None else "Changer unconfigured"
                self._paint_empty(painter, rect, pal, "Changer", subtitle)
        finally:
            painter.end()

    def _paint_empty(
        self,
        painter: QtGui.QPainter,
        rect: QtCore.QRectF,
        pal: TwinPalette,
        title: str,
        message: str,
    ) -> None:
        painter.setFont(_tabular_font(self.font(), 11, bold=True))
        painter.setPen(pal.ink)
        painter.drawText(rect.adjusted(10.0, 8.0, -10.0, -8.0), QtCore.Qt.AlignmentFlag.AlignTop | QtCore.Qt.AlignmentFlag.AlignLeft, title)
        painter.setFont(_tabular_font(self.font(), 10))
        painter.setPen(pal.muted)
        painter.drawText(rect.adjusted(10.0, 26.0, -10.0, -10.0), QtCore.Qt.AlignmentFlag.AlignCenter | QtCore.Qt.TextFlag.TextWordWrap, message)

    def _tray_layout(self, grid_rect, geom):
        pitch = max(8.0, min(14.0, (grid_rect.width() - 10.0) / 10.5, (grid_rect.height() - 10.0) / (9.0 * 0.88 + 1.0)))
        cell_r = max(3.0, min(4.3, pitch * 0.34))

        origin_x = grid_rect.center().x() - 5.25 * pitch
        origin_y = grid_rect.bottom() - 5.0

        centers: dict[int, QtCore.QPointF] = {}
        for hole in range(1, TRAY_GRID_COLS * TRAY_GRID_ROWS + 1):
            lx, ly = tray_logical_position(hole)
            px = origin_x + lx * pitch
            py = origin_y - ly * pitch  # row/Y up
            centers[hole] = QtCore.QPointF(px, py)
        return pitch, cell_r, centers

    def _paint_tray(self, painter: QtGui.QPainter, rect: QtCore.QRectF, geom, reading, issues: set, pal: TwinPalette) -> None:
        # Header + slot status tag.
        painter.setFont(_tabular_font(self.font(), 11, bold=True))
        painter.setPen(pal.ink)
        painter.drawText(QtCore.QRectF(rect.left() + 10.0, rect.top() + 6.0, rect.width() * 0.55, 16.0),
                         QtCore.Qt.AlignmentFlag.AlignLeft | QtCore.Qt.AlignmentFlag.AlignVCenter, "XY Tray Plan")
        obs_slot = reading.observed_slot if reading is not None else None
        req_slot = reading.requested_slot if reading is not None else None
        slot_tag = f"#{obs_slot}" if obs_slot is not None else "—"
        if req_slot is not None and req_slot != obs_slot:
            slot_tag = f"#{obs_slot if obs_slot is not None else '—'}→{req_slot}"
        painter.setFont(_tabular_font(self.font(), 10, bold=True))
        painter.setPen(pal.maroon)
        painter.drawText(QtCore.QRectF(rect.left() + rect.width() * 0.50, rect.top() + 6.0, rect.width() * 0.50 - 10.0, 16.0),
                         QtCore.Qt.AlignmentFlag.AlignRight | QtCore.Qt.AlignmentFlag.AlignVCenter, slot_tag)

        # Staggered tray: logical X right, row/Y up. Pitch 8-14 px, cell radius >= 3 px.
        grid_rect = QtCore.QRectF(rect.left() + 8.0, rect.top() + 25.0, rect.width() - 16.0, rect.height() - 49.0)
        # Subtle recessed brushed tray plate behind cups.
        plate_fill = QtGui.QColor(pal.metal_stops[2])
        plate_fill.setAlphaF(0.16 if not pal.dark else 0.22)
        painter.setPen(QtGui.QPen(pal.outline, 0.9))
        painter.setBrush(plate_fill)
        painter.drawRoundedRect(grid_rect, 6.0, 6.0)

        pitch, cell_r, centers = self._tray_layout(grid_rect, geom)
        drop_slot = geom.load_slot or TRAY_CENTER_DROP_HOLE

        # Draw tray cells.
        cell_fill = QtGui.QColor(pal.metal_stops[1] if not pal.dark else pal.metal_stops[0])
        cell_edge = QtGui.QColor(pal.metal_stops[-1])
        for hole, pt in centers.items():
            if hole == drop_slot:
                painter.setPen(QtGui.QPen(pal.muted, 1.0))
                painter.setBrush(pal.dewar_cavity)
                painter.drawEllipse(pt, cell_r + 0.5, cell_r + 0.5)
            else:
                painter.setPen(QtGui.QPen(cell_edge, 0.8))
                painter.setBrush(cell_fill)
                painter.drawEllipse(pt, cell_r, cell_r)

        # Observed ring: 2 px solid, 2 px outside cell.
        if obs_slot in centers:
            pt = centers[obs_slot]
            painter.setPen(QtGui.QPen(pal.maroon, 2.0))
            painter.setBrush(QtCore.Qt.BrushStyle.NoBrush)
            painter.drawEllipse(pt, cell_r + 2.0, cell_r + 2.0)

        # Requested ring: 1 px dotted, 4 px outside cell.
        if req_slot in centers:
            pt = centers[req_slot]
            dot_pen = QtGui.QPen(pal.gold, 1.2, QtCore.Qt.PenStyle.DotLine)
            painter.setPen(dot_pen)
            painter.setBrush(QtCore.Qt.BrushStyle.NoBrush)
            painter.drawEllipse(pt, cell_r + 4.0, cell_r + 4.0)

        # Footer ruler / scale label.
        foot_rect = QtCore.QRectF(rect.left() + 10.0, rect.bottom() - 22.0, rect.width() - 20.0, 16.0)
        painter.setFont(_tabular_font(self.font(), 9))
        if GeometryIssue.XY_SCALE_UNKNOWN in issues or geom.pitch_cm is None:
            painter.setPen(pal.muted)
            painter.drawText(foot_rect, QtCore.Qt.AlignmentFlag.AlignCenter, "XY scale unavailable")
        else:
            # Labelled plan-view scale bar (e.g. 2 slots in cm).
            bar_slots = 2.0
            bar_px = bar_slots * pitch
            bar_cm = bar_slots * geom.pitch_cm
            bx = foot_rect.left()
            by = foot_rect.center().y() + 2.0
            painter.setPen(QtGui.QPen(pal.muted, 1.2))
            painter.drawLine(QtCore.QPointF(bx, by), QtCore.QPointF(bx + bar_px, by))
            painter.drawLine(QtCore.QPointF(bx, by - 3.0), QtCore.QPointF(bx, by + 1.0))
            painter.drawLine(QtCore.QPointF(bx + bar_px, by - 3.0), QtCore.QPointF(bx + bar_px, by + 1.0))
            painter.drawText(
                QtCore.QRectF(bx + bar_px + 5.0, foot_rect.top(), foot_rect.width() - bar_px - 5.0, foot_rect.height()),
                QtCore.Qt.AlignmentFlag.AlignLeft | QtCore.Qt.AlignmentFlag.AlignVCenter,
                f"{bar_cm:.1f} cm",
            )

    def _paint_chain(self, painter: QtGui.QPainter, rect: QtCore.QRectF, geom, reading, issues: set, pal: TwinPalette) -> None:
        painter.setFont(_tabular_font(self.font(), 11, bold=True))
        painter.setPen(pal.ink)
        painter.drawText(QtCore.QRectF(rect.left() + 10.0, rect.top() + 6.0, rect.width() - 20.0, 16.0),
                         QtCore.Qt.AlignmentFlag.AlignLeft | QtCore.Qt.AlignmentFlag.AlignVCenter, "Chain Changer")

        obs_slot = reading.observed_slot if reading is not None else None
        req_slot = reading.requested_slot if reading is not None else None
        anchor = obs_slot if obs_slot is not None else (req_slot if req_slot is not None else geom.load_slot)
        if anchor is None or geom.slot_bounds is None:
            self._paint_empty(painter, rect, pal, "Chain Changer", "Reference unavailable")
            return

        lo, hi = geom.slot_bounds
        span = max(1, hi - lo + 1)
        cy = rect.center().y()
        cx = rect.center().x()

        # 7 rounded links (12x7 px) at 16 px centers with 1 px connectors, increasing slot to right.
        link_w, link_h = 12.0, 7.0
        step_x = 16.0
        start_x = cx - 3.0 * step_x

        painter.setPen(QtGui.QPen(pal.muted, 1.0))
        painter.drawLine(QtCore.QPointF(start_x - 6.0, cy), QtCore.QPointF(start_x + 6.0 * step_x + 6.0, cy))

        painter.setFont(_tabular_font(self.font(), 8))
        for idx, offset in enumerate(range(-3, 4)):
            slot = lo + ((anchor - lo + offset) % span)
            lx = start_x + idx * step_x
            lrect = QtCore.QRectF(lx - link_w * 0.5, cy - link_h * 0.5, link_w, link_h)
            painter.setPen(QtGui.QPen(pal.metal_stops[-1], 1.0))
            painter.setBrush(pal.metal_stops[1] if not pal.dark else pal.metal_stops[0])
            painter.drawRoundedRect(lrect, 2.5, 2.5)

            if obs_slot == slot:
                painter.setPen(QtGui.QPen(pal.maroon, 2.0))
                painter.setBrush(QtCore.Qt.BrushStyle.NoBrush)
                painter.drawRoundedRect(lrect.adjusted(-2.0, -2.0, 2.0, 2.0), 4.0, 4.0)
            if req_slot == slot:
                painter.setPen(QtGui.QPen(pal.gold, 1.2, QtCore.Qt.PenStyle.DotLine))
                painter.setBrush(QtCore.Qt.BrushStyle.NoBrush)
                painter.drawRoundedRect(lrect.adjusted(-4.0, -4.0, 4.0, 4.0), 5.0, 5.0)

            painter.setPen(pal.muted)
            painter.drawText(
                QtCore.QRectF(lx - 8.0, cy + 9.0, 16.0, 12.0),
                QtCore.Qt.AlignmentFlag.AlignCenter,
                str(slot),
            )

        foot_rect = QtCore.QRectF(rect.left() + 10.0, rect.bottom() - 22.0, rect.width() - 20.0, 16.0)
        painter.setFont(_tabular_font(self.font(), 9))
        painter.setPen(pal.muted)
        if GeometryIssue.CHAIN_PITCH_UNKNOWN in issues or geom.pitch_cm is None:
            painter.drawText(foot_rect, QtCore.Qt.AlignmentFlag.AlignCenter, "Chain pitch unavailable")
        else:
            painter.drawText(foot_rect, QtCore.Qt.AlignmentFlag.AlignCenter, f"Pitch {geom.pitch_cm:.2f} cm/slot")


class _BaseTraceWidget(QtWidgets.QWidget):
    """Shared QPainter trace surface (132 px high, UMN tokens, <=160 vertices, no pyqtgraph)."""

    def __init__(self, title: str, presenter: TwinPresenter, *, parent: QtWidgets.QWidget | None = None) -> None:
        super().__init__(parent)
        self._title = title
        self._presenter = presenter
        self._paint_count = 0
        self._last_vertex_counts: tuple[int, ...] = ()
        self.setFixedHeight(132)
        self.setMinimumWidth(220)
        self.setAccessibleName(title)
        self._presenter.view_changed.connect(self._on_view_changed)

    @property
    def paint_count(self) -> int:
        return self._paint_count

    @property
    def last_vertex_counts(self) -> tuple[int, ...]:
        return self._last_vertex_counts

    def _on_view_changed(self, _view: TwinView | None) -> None:
        if self.isVisible():
            self.update()

    def _draw_chrome(
        self,
        painter: QtGui.QPainter,
        rect: QtCore.QRectF,
        pal: TwinPalette,
        *,
        badge: str = "",
        y_unit: str = "",
    ) -> QtCore.QRectF:
        inner = rect.adjusted(0.5, 0.5, -0.5, -0.5)
        painter.setPen(QtGui.QPen(pal.outline, 1.0))
        painter.setBrush(pal.surface)
        painter.drawRoundedRect(inner, 10.0, 10.0)

        title_text = f"{self._title} ({y_unit})" if y_unit else self._title
        painter.setFont(_tabular_font(self.font(), 11, bold=True))
        painter.setPen(pal.ink)
        painter.drawText(
            QtCore.QRectF(inner.left() + 10.0, inner.top() + 5.0, inner.width() * 0.56, 16.0),
            QtCore.Qt.AlignmentFlag.AlignLeft | QtCore.Qt.AlignmentFlag.AlignVCenter,
            title_text,
        )
        if badge:
            painter.setFont(_tabular_font(self.font(), 9, bold=True))
            painter.setPen(pal.muted)
            painter.drawText(
                QtCore.QRectF(inner.left() + inner.width() * 0.44, inner.top() + 5.0, inner.width() * 0.52, 16.0),
                QtCore.Qt.AlignmentFlag.AlignRight | QtCore.Qt.AlignmentFlag.AlignVCenter,
                badge,
            )
        return QtCore.QRectF(inner.left() + 52.0, inner.top() + 27.0, max(40.0, inner.width() - 66.0), max(30.0, inner.height() - 48.0))

    def _draw_axes_grid(
        self,
        painter: QtGui.QPainter,
        plot: QtCore.QRectF,
        pal: TwinPalette,
        *,
        x_min: float,
        x_max: float,
        y_limit: float,
        y_ticks: tuple[float, ...],
        x_unit: str,
        y_unit: str,
        y_fmt,
    ) -> None:
        # Horizontal grid lines + zero axis.
        font = _tabular_font(self.font(), 9)
        painter.setFont(font)
        for val in y_ticks:
            frac = 0.5 - (val / (2.0 * y_limit)) if y_limit > 0 else 0.5
            y = plot.top() + frac * plot.height()
            is_zero = abs(val) < 1e-12
            pen = QtGui.QPen(pal.muted if is_zero else pal.outline, 1.1 if is_zero else 0.8)
            painter.setPen(pen)
            painter.drawLine(QtCore.QPointF(plot.left(), y), QtCore.QPointF(plot.right(), y))
            painter.setPen(pal.muted)
            painter.drawText(
                QtCore.QRectF(plot.left() - 46.0, y - 6.0, 42.0, 12.0),
                QtCore.Qt.AlignmentFlag.AlignRight | QtCore.Qt.AlignmentFlag.AlignVCenter,
                y_fmt(val),
            )

        # X axis ticks (1-2-5, <=5 ticks).
        x_span = max(1e-9, x_max - x_min)
        step = nice_step(x_span, max_ticks=5)
        tick = math.ceil(x_min / step) * step
        guard = 0
        while tick <= x_max + 1e-9 and guard < 6:
            fx = (tick - x_min) / x_span
            x = plot.left() + fx * plot.width()
            painter.setPen(QtGui.QPen(pal.outline, 0.8))
            painter.drawLine(QtCore.QPointF(x, plot.bottom()), QtCore.QPointF(x, plot.bottom() + 3.0))
            painter.setPen(pal.muted)
            lbl = f"{tick:.0f}" if abs(tick - round(tick)) < 1e-6 else f"{tick:.2g}"
            painter.drawText(
                QtCore.QRectF(x - 18.0, plot.bottom() + 3.0, 36.0, 12.0),
                QtCore.Qt.AlignmentFlag.AlignCenter,
                lbl,
            )
            tick += step
            guard += 1

        # X axis unit label (Y unit is cleanly rendered in the trace header to avoid tick collisions).
        del y_unit
        painter.setPen(pal.muted)
        painter.drawText(
            QtCore.QRectF(plot.right() - 42.0, plot.bottom() + 3.0, 44.0, 12.0),
            QtCore.Qt.AlignmentFlag.AlignRight | QtCore.Qt.AlignmentFlag.AlignVCenter,
            x_unit,
        )

    @staticmethod
    def _draw_glyph(painter: QtGui.QPainter, pt: QtCore.QPointF, axis_idx: int, color: QtGui.QColor, r: float = 2.6) -> None:
        """Distinct per-channel glyph: 0=circle (X), 1=square (Y), 2=triangle (Z)."""
        painter.setPen(QtGui.QPen(color, 1.0))
        painter.setBrush(color)
        if axis_idx == 0:
            painter.drawEllipse(pt, r, r)
        elif axis_idx == 1:
            painter.drawRect(QtCore.QRectF(pt.x() - r, pt.y() - r, r * 2.0, r * 2.0))
        else:
            poly = QtGui.QPolygonF([
                QtCore.QPointF(pt.x(), pt.y() - r * 1.15),
                QtCore.QPointF(pt.x() - r * 1.1, pt.y() + r),
                QtCore.QPointF(pt.x() + r * 1.1, pt.y() + r),
            ])
            painter.drawPolygon(poly)


class FieldTraceWidget(_BaseTraceWidget):
    """Specimen field trace (mT or 0-100%, seconds or normalized pulse fraction)."""

    def __init__(self, presenter: TwinPresenter, *, parent: QtWidgets.QWidget | None = None) -> None:
        super().__init__("Specimen field", presenter, parent=parent)
        self._op_key: tuple | None = None
        self._op_y_limit: float = 0.0
        self._last_sig: tuple | None = None

    def _on_view_changed(self, view: TwinView | None) -> None:
        if not self.isVisible():
            return
        if view is None:
            sig = None
        else:
            fv = self._select_field(view)
            if fv is None:
                sig = (view.snapshot.epoch, None)
            else:
                active = not fv.stale and fv.phase not in (FieldPhase.OFF, FieldPhase.FAULT, FieldPhase.UNKNOWN)
                sig = (
                    view.snapshot.epoch,
                    fv.kind,
                    fv.phase,
                    fv.stale,
                    fv.model_basis,
                    len(fv.trace_mT),
                    len(fv.trace_normalized),
                    None if fv.specimen_envelope_mT is None else round(fv.specimen_envelope_mT, 3),
                    round(self._presenter.current_time_s, 2) if active else None,
                )
        if sig != self._last_sig:
            self._last_sig = sig
            self.update()

    def _select_field(self, view: TwinView) -> FieldView | None:
        # Prefer an active field with a trace, otherwise the newest field with a trace.
        with_trace = [f for f in view.fields if f.trace_mT or f.trace_normalized]
        if not with_trace:
            return None
        for f in with_trace:
            if not f.stale and f.phase not in (FieldPhase.OFF, FieldPhase.FAULT, FieldPhase.UNKNOWN):
                return f
        return with_trace[0]

    def paintEvent(self, event: QtGui.QPaintEvent) -> None:  # type: ignore[override]
        del event
        self._paint_count += 1
        painter = QtGui.QPainter(self)
        try:
            painter.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing, True)
            pal = resolve_twin_palette(self.palette())
            rect = QtCore.QRectF(self.rect())
            view = self._presenter.view
            if view is None or self._presenter.unavailable:
                plot = self._draw_chrome(painter, rect, pal, y_unit="mT")
                self._draw_empty(painter, plot, pal)
                self._last_vertex_counts = ()
                return

            fv = self._select_field(view)
            if fv is None:
                plot = self._draw_chrome(painter, rect, pal, y_unit="mT")
                self._draw_empty(painter, plot, pal)
                self._last_vertex_counts = ()
                return

            calibrated_y = bool(fv.trace_mT)
            raw_coil = fv.trace_mT if calibrated_y else tuple((t, v * 100.0) for t, v in fv.trace_normalized)
            raw_spec = fv.specimen_trace_mT if calibrated_y and fv.specimen_trace_mT else ()
            coil_pts = decimate_curve(raw_coil, MAX_TRACE_VERTICES)
            spec_pts = decimate_curve(raw_spec, MAX_TRACE_VERTICES) if raw_spec else ()
            self._last_vertex_counts = tuple(len(s) for s in (coil_pts, spec_pts) if s)

            badge_parts = [fv.kind.name.replace("_", " ")]
            if fv.model_basis:
                badge_parts.append(fv.model_basis)
            y_unit = "mT" if calibrated_y else "%"
            plot = self._draw_chrome(painter, rect, pal, badge=" · ".join(badge_parts), y_unit=y_unit)

            xs = [p[0] for p in coil_pts]
            x_min = min(xs) if xs else 0.0
            x_max = max(xs) if xs else 1.0
            if x_max <= x_min:
                x_max = x_min + 1.0
            max_abs = max((abs(p[1]) for p in coil_pts), default=1.0)
            if spec_pts:
                max_abs = max(max_abs, max(abs(p[1]) for p in spec_pts))

            # Preserve y limits for the same operation unless exceeded.
            latest_ev = next((e for e in reversed(view.snapshot.fields) if e.kind is fv.kind), None)
            op_key = (view.snapshot.epoch, fv.kind, latest_ev.operation_id if latest_ev else "")
            if op_key != self._op_key:
                self._op_key = op_key
                self._op_y_limit = 0.0
            y_limit, y_ticks = nice_ticks_symmetric(max(max_abs, self._op_y_limit / 1.1), max_ticks=5)
            self._op_y_limit = max(self._op_y_limit, y_limit)
            if self._op_y_limit > y_limit:
                y_limit, y_ticks = nice_ticks_symmetric(self._op_y_limit / 1.1, max_ticks=5)

            self._draw_axes_grid(
                painter,
                plot,
                pal,
                x_min=x_min,
                x_max=x_max,
                y_limit=y_limit,
                y_ticks=y_ticks,
                x_unit="norm" if fv.trace_time_normalized else "s",
                y_unit="mT" if calibrated_y else "%",
                y_fmt=lambda v: f"{v:.0f}" if abs(v) >= 10 or abs(v) < 1e-9 else f"{v:.1f}",
            )

            def _to_pt(t: float, val: float) -> QtCore.QPointF:
                fx = (t - x_min) / (x_max - x_min)
                fy = 0.5 - val / (2.0 * y_limit)
                return QtCore.QPointF(plot.left() + fx * plot.width(), plot.top() + fy * plot.height())

            # Axis color: Axial -> Z (ink), Transverse -> X (maroon).
            series_col = pal.maroon if fv.kind is FieldKind.AF_TRANSVERSE else pal.ink
            # Coil trace (fainter dashed modelled line).
            if coil_pts:
                c_col = QtGui.QColor(series_col)
                c_col.setAlphaF(0.45 if spec_pts else 0.90)
                pen = QtGui.QPen(c_col, 1.3, QtCore.Qt.PenStyle.DashLine)
                painter.setPen(pen)
                painter.drawPolyline(QtGui.QPolygonF([_to_pt(t, v) for t, v in coil_pts]))

            # Attenuated on-specimen trace (crisp dashed modelled line + subtle translucent envelope fill).
            if spec_pts:
                spec_col = pal.maroon if fv.kind is FieldKind.AF_TRANSVERSE else pal.teal
                zero_y = plot.center().y()
                poly_pts = [_to_pt(t, v) for t, v in spec_pts]
                fill_poly = QtGui.QPolygonF(
                    [QtCore.QPointF(poly_pts[0].x(), zero_y), *poly_pts, QtCore.QPointF(poly_pts[-1].x(), zero_y)]
                )
                fill_col = QtGui.QColor(spec_col)
                fill_col.setAlphaF(0.11)
                painter.setPen(QtCore.Qt.PenStyle.NoPen)
                painter.setBrush(fill_col)
                painter.drawPolygon(fill_poly)

                pen = QtGui.QPen(spec_col, 1.6, QtCore.Qt.PenStyle.DashLine)
                painter.setPen(pen)
                painter.drawPolyline(QtGui.QPolygonF(poly_pts))

            # Subtle inline legend chip (Coil vs Specimen) with opaque backing so wave never collides.
            if coil_pts and spec_pts:
                chip = QtCore.QRectF(plot.left() + 4.0, plot.top() + 2.0, 108.0, 14.0)
                chip_bg = QtGui.QColor(pal.surface_strong)
                chip_bg.setAlphaF(0.88)
                painter.setPen(QtCore.Qt.PenStyle.NoPen)
                painter.setBrush(chip_bg)
                painter.drawRoundedRect(chip, 4.0, 4.0)

                painter.setFont(_tabular_font(self.font(), 8, bold=True))
                lx = chip.left() + 5.0
                ly = chip.center().y()
                painter.setPen(QtGui.QPen(series_col, 1.3, QtCore.Qt.PenStyle.DashLine))
                painter.drawLine(QtCore.QPointF(lx, ly), QtCore.QPointF(lx + 11.0, ly))
                painter.setPen(pal.muted)
                painter.drawText(QtCore.QRectF(lx + 14.0, ly - 6.0, 26.0, 12.0), QtCore.Qt.AlignmentFlag.AlignLeft | QtCore.Qt.AlignmentFlag.AlignVCenter, "Coil")
                lx += 42.0
                spec_col = pal.maroon if fv.kind is FieldKind.AF_TRANSVERSE else pal.teal
                painter.setPen(QtGui.QPen(spec_col, 1.6, QtCore.Qt.PenStyle.DashLine))
                painter.drawLine(QtCore.QPointF(lx, ly), QtCore.QPointF(lx + 11.0, ly))
                painter.setPen(spec_col)
                painter.drawText(QtCore.QRectF(lx + 14.0, ly - 6.0, 48.0, 12.0), QtCore.Qt.AlignmentFlag.AlignLeft | QtCore.Qt.AlignmentFlag.AlignVCenter, "Specimen")

            # Gold playhead cursor at current elapsed time if active.
            if latest_ev is not None and not fv.stale and fv.phase not in (FieldPhase.OFF, FieldPhase.FAULT):
                origin = next(
                    (e.t_started_s for e in reversed(view.snapshot.fields) if e.kind is fv.kind and e.t_started_s is not None),
                    latest_ev.stamp.t_s,
                )
                elapsed = self._presenter.current_time_s - origin
                if x_min <= elapsed <= x_max:
                    cx = plot.left() + ((elapsed - x_min) / (x_max - x_min)) * plot.width()
                    painter.setPen(QtGui.QPen(pal.gold, 1.5))
                    painter.drawLine(QtCore.QPointF(cx, plot.top()), QtCore.QPointF(cx, plot.bottom()))
        finally:
            painter.end()

    def _draw_empty(self, painter: QtGui.QPainter, plot: QtCore.QRectF, pal: TwinPalette) -> None:
        self._draw_axes_grid(
            painter, plot, pal, x_min=0.0, x_max=1.0, y_limit=1.0, y_ticks=(-1.0, 0.0, 1.0),
            x_unit="s", y_unit="mT", y_fmt=lambda v: f"{v:.0f}",
        )
        painter.setFont(_tabular_font(self.font(), 11))
        painter.setPen(pal.muted)
        painter.drawText(plot, QtCore.Qt.AlignmentFlag.AlignCenter, "No data")


class PickupTraceWidget(_BaseTraceWidget):
    """SQUID pickup response trace (positive-up cm or normalized q vs emu)."""

    def __init__(self, presenter: TwinPresenter, *, parent: QtWidgets.QWidget | None = None) -> None:
        super().__init__("SQUID pickup response", presenter, parent=parent)
        self._last_sig: tuple | None = None

    def _on_view_changed(self, view: TwinView | None) -> None:
        if not self.isVisible():
            return
        if view is None:
            sig = None
        else:
            modelled = view.pickup_modelled
            observed = view.snapshot.pickup_observed
            z_cursor = None
            if not view.pickup_normalized and view.specimen_z_cm is not None and (modelled or observed):
                pts = modelled or observed
                lo = min(pts[0].z_cm, pts[-1].z_cm)
                hi = max(pts[0].z_cm, pts[-1].z_cm)
                if lo <= view.specimen_z_cm <= hi:
                    z_cursor = round(view.specimen_z_cm, 2)
            sq = view.snapshot.squid
            sig = (
                view.snapshot.epoch,
                view.pickup_normalized,
                len(modelled),
                len(observed),
                None if sq is None else (sq.moment_emu, sq.angle_deg),
                z_cursor,
            )
        if sig != self._last_sig:
            self._last_sig = sig
            self.update()

    def paintEvent(self, event: QtGui.QPaintEvent) -> None:  # type: ignore[override]
        del event
        self._paint_count += 1
        painter = QtGui.QPainter(self)
        try:
            painter.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing, True)
            pal = resolve_twin_palette(self.palette())
            rect = QtCore.QRectF(self.rect())
            view = self._presenter.view
            if view is None or self._presenter.unavailable:
                plot = self._draw_chrome(painter, rect, pal, y_unit="emu")
                self._draw_empty(painter, plot, pal)
                self._last_vertex_counts = ()
                return

            modelled: tuple[PickupPoint, ...] = view.pickup_modelled
            observed: tuple[PickupPoint, ...] = view.snapshot.pickup_observed
            if not modelled and not observed:
                plot = self._draw_chrome(painter, rect, pal, y_unit="emu")
                self._draw_empty(painter, plot, pal)
                self._last_vertex_counts = ()
                return

            badge = "Pickup width unmeasured" if view.pickup_normalized else "Modelled (dashed) · Observed (glyphs)"
            plot = self._draw_chrome(painter, rect, pal, badge=badge, y_unit="emu")

            all_pts = (*modelled, *observed)
            xs = [p.z_cm for p in all_pts]
            x_min, x_max = min(xs), max(xs)
            if x_max <= x_min:
                x_min -= 1.0
                x_max += 1.0
            max_abs = max((max(abs(c) for c in p.moment_emu) for p in all_pts), default=1e-6)
            if max_abs <= 0.0:
                max_abs = 1e-6
            y_limit, y_ticks = nice_ticks_symmetric(max_abs, max_ticks=5)

            self._draw_axes_grid(
                painter,
                plot,
                pal,
                x_min=x_min,
                x_max=x_max,
                y_limit=y_limit,
                y_ticks=y_ticks,
                x_unit="q" if view.pickup_normalized else "cm",
                y_unit="emu",
                y_fmt=lambda v: "0" if abs(v) < 1e-18 else f"{v:.1e}",
            )

            def _to_pt(z: float, val: float) -> QtCore.QPointF:
                fx = (z - x_min) / (x_max - x_min)
                fy = 0.5 - val / (2.0 * y_limit)
                return QtCore.QPointF(plot.left() + fx * plot.width(), plot.top() + fy * plot.height())

            colors = (pal.maroon, pal.teal, pal.ink)
            vcounts: list[int] = []

            # Modelled X/Y/Z dashed lines.
            if modelled:
                for axis_idx, col in enumerate(colors):
                    raw = [(p.z_cm, p.moment_emu[axis_idx]) for p in modelled]
                    dec = decimate_curve(raw, MAX_TRACE_VERTICES)
                    vcounts.append(len(dec))
                    pen = QtGui.QPen(col, 1.4, QtCore.Qt.PenStyle.DashLine)
                    painter.setPen(pen)
                    painter.drawPolyline(QtGui.QPolygonF([_to_pt(z, v) for z, v in dec]))

            # Observed discrete sample glyphs (circle=X, square=Y, triangle=Z).
            if observed:
                step = max(1, len(observed) // MAX_TRACE_VERTICES)
                obs_slice = observed[::step][:MAX_TRACE_VERTICES]
                vcounts.append(len(obs_slice))
                for p in obs_slice:
                    for axis_idx, col in enumerate(colors):
                        self._draw_glyph(painter, _to_pt(p.z_cm, p.moment_emu[axis_idx]), axis_idx, col, r=2.5)

            self._last_vertex_counts = tuple(vcounts)

            # Gold specimen position cursor if in range.
            if not view.pickup_normalized and view.specimen_z_cm is not None and x_min <= view.specimen_z_cm <= x_max:
                cx = plot.left() + ((view.specimen_z_cm - x_min) / (x_max - x_min)) * plot.width()
                painter.setPen(QtGui.QPen(pal.gold, 1.4))
                painter.drawLine(QtCore.QPointF(cx, plot.top()), QtCore.QPointF(cx, plot.bottom()))

            # Compact X/Y/Z glyph legend in upper-left of plot.
            lx = plot.left() + 6.0
            ly = plot.top() + 8.0
            painter.setFont(_tabular_font(self.font(), 9, bold=True))
            for axis_idx, (name, col) in enumerate(zip(("X", "Y", "Z"), colors)):
                self._draw_glyph(painter, QtCore.QPointF(lx, ly), axis_idx, col, r=2.6)
                painter.setPen(col)
                painter.drawText(QtCore.QRectF(lx + 5.0, ly - 6.0, 14.0, 12.0), QtCore.Qt.AlignmentFlag.AlignLeft | QtCore.Qt.AlignmentFlag.AlignVCenter, name)
                lx += 24.0
        finally:
            painter.end()

    def _draw_empty(self, painter: QtGui.QPainter, plot: QtCore.QRectF, pal: TwinPalette) -> None:
        self._draw_axes_grid(
            painter, plot, pal, x_min=-3.0, x_max=3.0, y_limit=1.0, y_ticks=(-1.0, 0.0, 1.0),
            x_unit="cm", y_unit="emu", y_fmt=lambda v: f"{v:.0f}",
        )
        painter.setFont(_tabular_font(self.font(), 11))
        painter.setPen(pal.muted)
        painter.drawText(plot, QtCore.Qt.AlignmentFlag.AlignCenter, "No data")
