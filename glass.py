"""Glassmorphism visual language shared by the standalone RapidPy instrument apps.

Qt Widgets cannot sample and blur what is behind a widget, so the frosted look
is built from three layers that are cheap to paint:

* ``GlassBackdrop`` paints a warm gradient with large, soft radial colour
  fields (maroon, gold, teal).  Everything placed on it is translucent, so the
  fields read through the panels the way a blurred backdrop would.
* Cards are translucent warm parchment with a bright hairline border and warm
  bottom rim.  ``CardWorkspace`` paints card outline shadows directly so live
  plots are never rasterized by ``QGraphicsDropShadowEffect``.
* Text, inputs and status chips stay high-contrast so readings and safety
  labels remain legible over the coloured backdrop.

``apply_glassmorphism_theme`` layers on top of ``apply_liquid_glass_theme`` so
the font selection, combo/spin arrows, scrollbars and window bounds guard are
shared with every other RapidPy app.  Only widgets inside a ``GlassBackdrop``
become transparent; dialogs, menus and popups keep their opaque surfaces.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from PySide6 import QtCore, QtGui, QtWidgets

from .tokens import RapidTokens, TOKENS
from .layout_store import allow_maximize
from .ui import apply_liquid_glass_theme


@dataclass(frozen=True)
class GlassPalette:
    maroon: str = TOKENS.accent
    maroon_dark: str = TOKENS.accent_pressed
    gold: str = TOKENS.highlight
    teal: str = TOKENS.secondary
    ink: str = TOKENS.text
    muted: str = TOKENS.text_muted
    plot_pens: tuple[str, ...] = TOKENS.plot_pens


GLASS = GlassPalette()

_STATUS_LEVELS = ("neutral", "ready", "active", "warning", "error", "simulated")


class GlassBackdrop(QtWidgets.QWidget):
    """Paint the soft colour field that the translucent panels sit on."""

    def __init__(self, parent: QtWidgets.QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("glassBackdrop")
        self.setAttribute(QtCore.Qt.WidgetAttribute.WA_StyledBackground, True)

    @staticmethod
    def _blob(painter: QtGui.QPainter, center: QtCore.QPointF, radius: float, rgba: tuple[int, int, int, int]) -> None:
        gradient = QtGui.QRadialGradient(center, radius)
        color = QtGui.QColor(*rgba)
        gradient.setColorAt(0.0, color)
        mid = QtGui.QColor(color)
        mid.setAlpha(int(rgba[3] * 0.45))
        gradient.setColorAt(0.55, mid)
        edge = QtGui.QColor(color)
        edge.setAlpha(0)
        gradient.setColorAt(1.0, edge)
        painter.setBrush(QtGui.QBrush(gradient))
        painter.drawEllipse(center, radius, radius)

    def paintEvent(self, event: QtGui.QPaintEvent) -> None:  # type: ignore[override]
        painter = QtGui.QPainter(self)
        painter.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing, True)
        w, h = float(self.width()), float(self.height())

        stop0, stop1, stop2 = TOKENS.wallpaper_stops
        base = QtGui.QLinearGradient(0, 0, w, h)
        base.setColorAt(0.0, QtGui.QColor(stop0))
        base.setColorAt(0.45, QtGui.QColor(stop1))
        base.setColorAt(1.0, QtGui.QColor(stop2))
        painter.fillRect(self.rect(), base)

        painter.setPen(QtCore.Qt.PenStyle.NoPen)
        span = max(w, h)
        self._blob(painter, QtCore.QPointF(w * 0.10, h * 0.05), span * 0.48, (122, 2, 25, 70))
        self._blob(painter, QtCore.QPointF(w * 0.86, h * 0.12), span * 0.40, (253, 181, 21, 92))
        self._blob(painter, QtCore.QPointF(w * 0.62, h * 0.98), span * 0.46, (15, 118, 110, 52))
        self._blob(painter, QtCore.QPointF(w * 0.02, h * 0.92), span * 0.30, (253, 181, 21, 46))
        painter.end()
        super().paintEvent(event)


def build_glass_qss(tokens: RapidTokens = TOKENS) -> str:
    """Build the shared RapidPy v2 glassmorphism stylesheet from *tokens*."""
    t = tokens
    return f"""
QWidget#glassBackdrop,
QWidget#glassBackdrop QWidget {{
    background: transparent;
    color: {t.text};
}}
QWidget#glassBackdrop QFrame#glassHeader {{
    min-height: {t.header_min_height}px;
    background: {t.glass_strong};
    border: 1px solid {t.glass_border};
    border-bottom: 1px solid {t.glass_edge};
    border-radius: {t.radius_lg}px;
}}
QWidget#glassBackdrop QLabel#glassHeaderTitle {{
    color: {t.accent};
    font-size: 17px;
    font-weight: 700;
}}
QWidget#glassBackdrop QLabel#glassHeaderSubtitle {{
    color: {t.text_muted};
    font-size: 11.5px;
}}
QWidget#glassBackdrop QLabel#glassHeaderBadge {{
    color: {t.accent_contrast};
    background: qlineargradient(x1:0, y1:0, x2:1, y2:1, stop:0 {t.accent}, stop:1 {t.accent_pressed});
    border: 1px solid rgba(255, 255, 255, 0.45);
    border-radius: {t.radius_sm}px;
    padding: 3px 8px;
    font-size: 11px;
    font-weight: 700;
    letter-spacing: 0.4px;
}}
QWidget#glassBackdrop QLabel:disabled {{
    color: {t.disabled_text};
}}
QWidget#glassBackdrop QFrame#workspaceCard {{
    background: {t.glass};
    border: 1px solid {t.glass_border};
    border-bottom-color: {t.glass_edge};
    border-radius: {t.radius_card}px;
}}
QWidget#glassBackdrop QLabel#panelTitle {{
    color: {t.text};
    font-size: 14px;
    font-weight: 600;
}}
QWidget#glassBackdrop QToolButton {{
    background: {t.glass_strong};
    border: 1px solid {t.hairline};
    border-bottom-color: {t.glass_edge};
    border-radius: {t.radius_sm}px;
    padding: 4px 8px;
    color: {t.text};
    font-weight: 600;
}}
QWidget#glassBackdrop QToolButton:hover {{
    background: rgba(255, 253, 250, 0.96);
    border-color: rgba(122, 2, 25, 0.38);
}}
QWidget#glassBackdrop QToolButton:pressed {{
    background: {t.press};
}}
QWidget#glassBackdrop QToolButton:checked {{
    background: {t.accent_soft};
    border-color: {t.accent};
    color: {t.accent};
}}
QWidget#glassBackdrop QToolButton:focus {{
    border: 2px solid {t.focus_ring};
    padding: 3px 7px;
}}
QWidget#glassBackdrop QToolButton:disabled {{
    color: {t.disabled_text};
    background: {t.disabled_bg};
    border: 1px dashed {t.disabled_border};
}}
QWidget#glassBackdrop QToolButton:checked:disabled {{
    color: rgba(122, 2, 25, 0.42);
    background: rgba(122, 2, 25, 0.06);
    border: 1px dashed rgba(122, 2, 25, 0.28);
}}
QWidget#glassBackdrop QToolButton#cardToggle {{
    background: rgba(255, 253, 250, 0.55);
    border: 1px solid {t.hairline};
    color: {t.text_muted};
    border-radius: {t.radius_sm}px;
    padding: 0;
}}
QWidget#glassBackdrop QToolButton#iconBtn {{
    background: transparent;
    border: 1px solid transparent;
    color: {t.text_muted};
    border-radius: {t.radius_sm}px;
    padding: 0;
}}
QWidget#glassBackdrop QToolButton#cardToggle:hover,
QWidget#glassBackdrop QToolButton#cardToggle:focus,
QWidget#glassBackdrop QToolButton#iconBtn:hover,
QWidget#glassBackdrop QToolButton#iconBtn:focus {{
    background: {t.accent_soft};
    border-color: {t.accent};
    color: {t.accent};
}}
QWidget#glassBackdrop QToolButton#cardToggle:disabled {{
    color: {t.disabled_text};
    background: rgba(255, 253, 250, 0.30);
    border: 1px dashed {t.disabled_border};
}}
QWidget#glassBackdrop QToolButton#iconBtn:disabled {{
    color: {t.disabled_text};
    background: transparent;
    border: 1px dashed rgba(46, 27, 32, 0.16);
}}
QWidget#glassBackdrop QToolButton#accent {{
    color: {t.accent_contrast};
    background: {t.accent};
    border: 1px solid {t.accent_pressed};
    font-weight: 700;
}}
QWidget#glassBackdrop QToolButton#accent:disabled {{
    color: {t.disabled_accent_text};
    background: {t.disabled_accent_bg};
    border: 1px dashed {t.disabled_accent_border};
}}
QWidget#glassBackdrop QToolButton#danger {{
    color: {t.status_error.fg};
    background: {t.status_error.bg};
    border: 1px solid {t.status_error.border};
    font-weight: 700;
}}
QWidget#glassBackdrop QToolButton#danger:disabled {{
    color: {t.disabled_danger_text};
    background: {t.disabled_danger_bg};
    border: 1px dashed {t.disabled_danger_border};
}}
QWidget#glassBackdrop QFrame#telemetryStrip {{
    min-height: {t.telemetry_min_height}px;
    background: {t.glass};
    border: 1px solid {t.glass_border};
    border-bottom: 1px solid {t.glass_edge};
    border-radius: {t.radius_lg}px;
}}
QWidget#glassBackdrop QFrame#telemetryCell {{
    background: rgba(255, 253, 250, 0.72);
    border: 1px solid {t.hairline};
    border-radius: {t.radius_md}px;
}}
QWidget#glassBackdrop QLabel#telemetryKey {{
    color: {t.text_muted};
    font-size: 9.5px;
    font-weight: 700;
    letter-spacing: 0.5px;
}}
QWidget#glassBackdrop QLabel#telemetryValue {{
    color: {t.text};
    font-family: {t.font_mono};
    font-size: 13px;
    font-weight: 700;
}}
QWidget#glassBackdrop QLabel#adcReadout {{
    background: {t.glass_strong};
    border: 1px solid rgba(122, 2, 25, 0.22);
    border-radius: {t.radius_md}px;
    padding: 3px 9px;
    color: {t.accent_pressed};
    font-family: {t.font_mono};
    font-size: 12px;
    font-weight: 700;
}}
QWidget#glassBackdrop QLabel#digoutBadge {{
    background: rgba(255, 253, 250, 0.78);
    border: 1px solid {t.hairline};
    border-radius: {t.radius_md}px;
    padding: 3px 9px;
    color: {t.text};
    font-family: {t.font_mono};
    font-size: 11.5px;
    font-weight: 700;
}}
QWidget#glassBackdrop QFrame#safetyBanner {{
    background: {t.banner_warning.bg};
    border: 1px solid {t.banner_warning.border};
    border-left: 4px solid {t.banner_warning.fg};
    border-radius: {t.radius_md}px;
    min-height: 36px;
}}
QWidget#glassBackdrop QFrame#safetyBanner QLabel {{
    color: {t.banner_warning.fg};
    font-weight: 700;
}}
QWidget#glassBackdrop QFrame#safetyBanner QPushButton,
QWidget#glassBackdrop QFrame#glassBanner[level="warning"] QPushButton {{
    background: rgba(255, 253, 250, 0.94);
    border: 1px solid {t.banner_warning.border};
    color: {t.banner_warning.fg};
    font-weight: 600;
}}
QWidget#glassBackdrop QFrame#safetyBanner QPushButton:hover:enabled,
QWidget#glassBackdrop QFrame#glassBanner[level="warning"] QPushButton:hover:enabled {{
    background: #FFFFFF;
    border-color: {t.banner_warning.fg};
}}
QWidget#glassBackdrop QFrame#safetyBanner QPushButton:disabled,
QWidget#glassBackdrop QFrame#glassBanner[level="warning"] QPushButton:disabled {{
    color: rgba(92, 59, 0, 0.45);
    background: rgba(255, 253, 250, 0.42);
    border: 1px dashed rgba(183, 121, 10, 0.48);
}}
QWidget#glassBackdrop QFrame#glassBanner[level="info"] {{
    background: {t.status_info.bg};
    border: 1px solid {t.status_info.border};
    border-left: 4px solid {t.status_info.fg};
    border-radius: {t.radius_md}px;
}}
QWidget#glassBackdrop QFrame#glassBanner[level="info"] QLabel {{
    color: {t.status_info.fg};
    font-weight: 600;
}}
QWidget#glassBackdrop QFrame#glassBanner[level="warning"] {{
    background: {t.banner_warning.bg};
    border: 1px solid {t.banner_warning.border};
    border-left: 4px solid {t.banner_warning.fg};
    border-radius: {t.radius_md}px;
}}
QWidget#glassBackdrop QFrame#glassBanner[level="warning"] QLabel {{
    color: {t.banner_warning.fg};
    font-weight: 700;
}}
QWidget#glassBackdrop QFrame#glassBanner[level="danger"] {{
    background: {t.banner_danger.bg};
    border: 1px solid {t.banner_danger.border};
    border-left: 4px solid {t.banner_danger.fg};
    border-radius: {t.radius_md}px;
}}
QWidget#glassBackdrop QFrame#glassBanner[level="danger"] QLabel {{
    color: {t.banner_danger.fg};
    font-weight: 700;
}}
QWidget#glassBackdrop QFrame#glassBanner[level="danger"] QPushButton {{
    background: rgba(255, 253, 250, 0.94);
    border: 1px solid {t.banner_danger.border};
    color: {t.banner_danger.fg};
    font-weight: 600;
}}
QWidget#glassBackdrop QFrame#glassBanner[level="danger"] QPushButton:hover:enabled {{
    background: #FFFFFF;
    border-color: {t.banner_danger.fg};
}}
QWidget#glassBackdrop QFrame#glassBanner[level="danger"] QPushButton:disabled {{
    color: rgba(92, 0, 18, 0.45);
    background: rgba(255, 253, 250, 0.42);
    border: 1px dashed rgba(143, 29, 44, 0.48);
}}
QWidget#glassBackdrop QFrame#card {{
    background: {t.glass};
    border: 1px solid {t.glass_border};
    border-bottom-color: {t.glass_edge};
    border-radius: {t.radius_lg}px;
}}
QWidget#glassBackdrop QFrame#livePanel {{
    background: {t.glass};
    border: 1px solid {t.glass_border};
    border-bottom-color: {t.glass_edge};
    border-radius: {t.radius_lg}px;
}}
QWidget#glassBackdrop QFrame#plotContainer {{
    background: rgba(255, 253, 250, 0.72);
    border: 1px solid {t.hairline};
    border-radius: {t.radius_md}px;
}}
QWidget#glassBackdrop QLabel#title {{
    color: {t.accent};
    font-size: 18px;
    font-weight: 700;
}}
QWidget#glassBackdrop QLabel#cardTitle {{
    color: {t.accent};
    font-size: 13px;
    font-weight: 700;
}}
QWidget#glassBackdrop QLabel#subtitle {{
    color: {t.text_muted};
}}
QWidget#glassBackdrop QLabel#sectionHeader {{
    color: {t.accent};
    font-size: 12px;
    font-weight: 600;
    letter-spacing: 0.3px;
}}
QWidget#glassBackdrop QLabel#hint,
QWidget#glassBackdrop QLabel#rangeHint {{
    color: {t.text_muted};
    font-size: 11.5px;
}}
QWidget#glassBackdrop QLabel#fieldLabel {{
    color: {t.text};
    font-weight: 600;
}}
QWidget#glassBackdrop QLabel#mono {{
    font-family: {t.font_mono};
}}
QWidget#glassBackdrop QLabel#valuePill,
QWidget#glassBackdrop QPlainTextEdit#valuePill,
QWidget#glassBackdrop QPlainTextEdit#statusPill {{
    background: rgba(255, 253, 250, 0.72);
    border: 1px solid {t.hairline};
    border-radius: {t.radius_md}px;
    padding: 6px 10px;
    color: {t.text};
    font-family: {t.font_mono};
    font-weight: 600;
}}
QWidget#glassBackdrop QLabel#readingDisplay {{
    background: {t.glass_strong};
    border: 1px solid {t.glass_border};
    border-bottom-color: {t.glass_edge};
    border-radius: {t.radius_lg}px;
    padding: 12px 16px;
    color: {t.accent};
    font-family: {t.font_mono};
}}
QWidget#glassBackdrop QLabel#statusChip {{
    min-height: 20px;
    background: {t.status_neutral.bg};
    border: 1px solid {t.status_neutral.border};
    border-radius: {t.radius_md}px;
    padding: 3px 9px;
    color: {t.status_neutral.fg};
    font-size: 11.5px;
    font-weight: 700;
    letter-spacing: 0.2px;
}}
QWidget#glassBackdrop QLabel#statusChip[status="ready"] {{
    color: {t.status_ready.fg};
    background: {t.status_ready.bg};
    border-color: {t.status_ready.border};
}}
QWidget#glassBackdrop QLabel#statusChip[status="active"] {{
    color: {t.status_active.fg};
    background: {t.status_active.bg};
    border-color: {t.status_active.border};
}}
QWidget#glassBackdrop QLabel#statusChip[status="warning"] {{
    color: {t.status_warning.fg};
    background: {t.status_warning.bg};
    border-color: {t.status_warning.border};
}}
QWidget#glassBackdrop QLabel#statusChip[status="error"] {{
    color: {t.status_error.fg};
    background: {t.status_error.bg};
    border-color: {t.status_error.border};
}}
QWidget#glassBackdrop QLabel#statusChip[status="simulated"] {{
    color: {t.status_simulated.fg};
    background: {t.status_simulated.bg};
    border-color: {t.status_simulated.border};
}}
QWidget#glassBackdrop QFrame#segmentedControl {{
    background: {t.glass_strong};
    border: 1px solid {t.hairline};
    border-radius: {t.radius_md}px;
}}
QWidget#glassBackdrop QPushButton#segmentBtn {{
    min-height: 22px;
    padding: 4px 10px;
    border: none;
    border-left: 1px solid {t.hairline};
    border-radius: 0px;
    background: transparent;
    color: {t.text_muted};
    font-weight: 600;
}}
QWidget#glassBackdrop QPushButton#segmentBtn[compact="true"] {{
    min-height: 18px;
    padding: 2px 8px;
    font-size: 12px;
}}
QWidget#glassBackdrop QPushButton#segmentBtn[pos="first"] {{
    border-left: none;
    border-top-left-radius: 7px;
    border-bottom-left-radius: 7px;
}}
QWidget#glassBackdrop QPushButton#segmentBtn[pos="last"] {{
    border-top-right-radius: 7px;
    border-bottom-right-radius: 7px;
}}
QWidget#glassBackdrop QPushButton#segmentBtn[pos="only"] {{
    border-left: none;
    border-radius: 7px;
}}
QWidget#glassBackdrop QPushButton#segmentBtn:hover:enabled {{
    background: {t.row_hover};
    color: {t.text};
}}
QWidget#glassBackdrop QPushButton#segmentBtn:checked {{
    background: {t.accent_soft};
    color: {t.accent};
    font-weight: 700;
    border: 1px solid {t.accent};
}}
QWidget#glassBackdrop QPushButton#segmentBtn:focus {{
    border: 2px solid {t.focus_ring};
    padding: 3px 9px;
}}
QWidget#glassBackdrop QPushButton#segmentBtn[compact="true"]:focus {{
    padding: 1px 7px;
}}
QWidget#glassBackdrop QPushButton#segmentBtn:disabled {{
    color: {t.disabled_text};
    background: rgba(255, 253, 250, 0.36);
}}
QWidget#glassBackdrop QPushButton#segmentBtn:checked:disabled {{
    color: rgba(122, 2, 25, 0.45);
    background: rgba(122, 2, 25, 0.06);
    border: 1px dashed rgba(122, 2, 25, 0.30);
}}
QWidget#glassBackdrop QPushButton {{
    background: {t.glass_strong};
    border: 1px solid {t.hairline};
    border-bottom-color: {t.glass_edge};
    border-radius: {t.radius_md}px;
    padding: 5px 12px;
    color: {t.text};
    font-weight: 600;
}}
QWidget#glassBackdrop QPushButton:hover {{
    background: rgba(255, 253, 250, 0.96);
    border-color: rgba(122, 2, 25, 0.38);
}}
QWidget#glassBackdrop QPushButton:pressed {{
    background: {t.press};
}}
QWidget#glassBackdrop QPushButton:checked {{
    background: {t.accent_soft};
    border-color: {t.accent};
    color: {t.accent};
    font-weight: 700;
}}
QWidget#glassBackdrop QPushButton:focus {{
    border: 2px solid {t.focus_ring};
    padding: 4px 11px;
}}
QWidget#glassBackdrop QPushButton:disabled {{
    color: {t.disabled_text};
    background: {t.disabled_bg};
    border: 1px dashed {t.disabled_border};
}}
QWidget#glassBackdrop QPushButton:checked:disabled {{
    color: rgba(122, 2, 25, 0.42);
    background: rgba(122, 2, 25, 0.06);
    border: 1px dashed rgba(122, 2, 25, 0.28);
}}
QWidget#glassBackdrop QPushButton#compactBtn,
QWidget#glassBackdrop QPushButton[size="compact"] {{
    padding: 3px 9px;
    border-radius: {t.radius_sm}px;
    font-size: 12px;
}}
QWidget#glassBackdrop QPushButton#compactBtn:focus,
QWidget#glassBackdrop QPushButton[size="compact"]:focus {{
    padding: 2px 8px;
}}
QWidget#glassBackdrop QPushButton#compactBtn:disabled,
QWidget#glassBackdrop QPushButton[size="compact"]:disabled {{
    color: {t.disabled_text};
    background: {t.disabled_bg};
    border: 1px dashed {t.disabled_border};
}}
QWidget#glassBackdrop QPushButton#accent {{
    color: {t.accent_contrast};
    background: {t.accent};
    border: 1px solid {t.accent_pressed};
    font-weight: 700;
}}
QWidget#glassBackdrop QPushButton#accent:hover {{
    background: {t.accent_hover};
}}
QWidget#glassBackdrop QPushButton#accent:pressed {{
    background: {t.accent_pressed};
}}
QWidget#glassBackdrop QPushButton#accent:focus:enabled {{
    border: 2px solid {t.focus_ring_on_solid};
    padding: 4px 11px;
}}
QWidget#glassBackdrop QPushButton#accent:disabled {{
    color: {t.disabled_accent_text};
    background: {t.disabled_accent_bg};
    border: 1px dashed {t.disabled_accent_border};
}}
QWidget#glassBackdrop QPushButton#safetyStop {{
    color: {t.banner_warning.fg};
    background: rgba(254, 243, 199, 0.94);
    border: 1px solid rgba(180, 83, 9, 0.55);
    border-radius: {t.radius_md}px;
    padding: 5px 12px;
    font-weight: 700;
}}
QWidget#glassBackdrop QPushButton#safetyStop:hover:enabled {{
    background: rgba(253, 230, 138, 0.98);
    border-color: rgba(180, 83, 9, 0.82);
}}
QWidget#glassBackdrop QPushButton#safetyStop:focus:enabled {{
    border: 2px solid {t.focus_ring};
    padding: 4px 11px;
}}
QWidget#glassBackdrop QPushButton#safetyStop:disabled {{
    color: rgba(73, 59, 62, 0.48);
    background: {t.disabled_bg};
    border: 1px dashed rgba(122, 2, 25, 0.28);
    font-weight: 600;
}}
QWidget#glassBackdrop QPushButton#danger {{
    color: {t.status_error.fg};
    background: {t.status_error.bg};
    border: 1px solid {t.status_error.border};
    font-weight: 700;
}}
QWidget#glassBackdrop QPushButton#danger:hover:enabled {{
    background: #FECACA;
}}
QWidget#glassBackdrop QPushButton#danger:disabled {{
    color: {t.disabled_danger_text};
    background: {t.disabled_danger_bg};
    border: 1px dashed {t.disabled_danger_border};
}}
QWidget#glassBackdrop QPushButton#safetyRecover,
QWidget#glassBackdrop QPushButton[variant="danger-solid"] {{
    color: #FFF9EB;
    background: qlineargradient(x1:0, y1:0, x2:1, y2:1, stop:0 #B91C1C, stop:1 {t.accent_pressed});
    border: 1px solid rgba(255, 255, 255, 0.40);
    border-radius: {t.radius_md}px;
    padding: 5px 12px;
    font-weight: 700;
}}
QWidget#glassBackdrop QPushButton#safetyRecover:hover:enabled,
QWidget#glassBackdrop QPushButton[variant="danger-solid"]:hover:enabled {{
    background: qlineargradient(x1:0, y1:0, x2:1, y2:1, stop:0 #DC2626, stop:1 #6B0218);
}}
QWidget#glassBackdrop QPushButton#safetyRecover:focus:enabled,
QWidget#glassBackdrop QPushButton[variant="danger-solid"]:focus:enabled {{
    border: 2px solid {t.focus_ring_on_solid};
    padding: 4px 11px;
}}
QWidget#glassBackdrop QPushButton#safetyRecover:disabled,
QWidget#glassBackdrop QPushButton[variant="danger-solid"]:disabled {{
    color: {t.disabled_danger_text};
    background: {t.disabled_danger_bg};
    border: 1px dashed {t.disabled_danger_border};
    font-weight: 600;
}}
QWidget#glassBackdrop QPushButton#relayToggle {{
    min-height: 28px;
    padding: 3px 7px;
    border-radius: {t.radius_md}px;
    font-size: 11.5px;
    font-weight: 600;
}}
QWidget#glassBackdrop QPushButton#relayToggle:disabled {{
    color: {t.disabled_text};
    background: {t.disabled_bg};
    border: 1px dashed {t.disabled_border};
}}
QWidget#glassBackdrop QPushButton#relayToggle:checked {{
    color: #FFFFFF;
    background: #166534;
    border: 1px solid #14532D;
    font-weight: 700;
}}
QWidget#glassBackdrop QPushButton#relayToggle:checked:focus:enabled {{
    border: 2px solid {t.focus_ring_on_solid};
    padding: 2px 6px;
}}
QWidget#glassBackdrop QPushButton#relayToggle:checked:disabled {{
    color: rgba(255, 255, 255, 0.86);
    background: rgba(22, 101, 52, 0.50);
    border: 1px dashed #14532D;
}}
QWidget#glassBackdrop QLineEdit,
QWidget#glassBackdrop QComboBox,
QWidget#glassBackdrop QSpinBox,
QWidget#glassBackdrop QDoubleSpinBox {{
    background: rgba(255, 253, 250, 0.90);
    border: 1px solid {t.hairline};
    border-radius: {t.radius_md}px;
    padding: 4px 8px;
    color: {t.text};
    selection-background-color: {t.accent};
    selection-color: {t.accent_contrast};
}}
QWidget#glassBackdrop QComboBox {{
    padding-right: 32px;
}}
QWidget#glassBackdrop QSpinBox,
QWidget#glassBackdrop QDoubleSpinBox {{
    padding-right: 28px;
}}
QWidget#glassBackdrop QLineEdit:focus,
QWidget#glassBackdrop QComboBox:focus,
QWidget#glassBackdrop QSpinBox:focus,
QWidget#glassBackdrop QDoubleSpinBox:focus {{
    border: 2px solid {t.focus_ring};
    background: #FFFFFF;
    padding: 3px 7px;
}}
QWidget#glassBackdrop QComboBox:focus {{
    padding-right: 31px;
}}
QWidget#glassBackdrop QSpinBox:focus,
QWidget#glassBackdrop QDoubleSpinBox:focus {{
    padding-right: 27px;
}}
QWidget#glassBackdrop QLineEdit:disabled,
QWidget#glassBackdrop QComboBox:disabled,
QWidget#glassBackdrop QSpinBox:disabled,
QWidget#glassBackdrop QDoubleSpinBox:disabled {{
    color: {t.disabled_text};
    background: {t.disabled_bg};
    border: 1px dashed rgba(46, 27, 32, 0.24);
}}
QWidget#glassBackdrop QComboBox::drop-down:disabled,
QWidget#glassBackdrop QAbstractSpinBox::up-button:disabled,
QWidget#glassBackdrop QAbstractSpinBox::down-button:disabled {{
    background: rgba(46, 27, 32, 0.04);
}}
QWidget#glassBackdrop QLineEdit[refused="true"],
QWidget#glassBackdrop QComboBox[refused="true"],
QWidget#glassBackdrop QSpinBox[refused="true"],
QWidget#glassBackdrop QDoubleSpinBox[refused="true"],
QWidget#glassBackdrop QLineEdit[invalid="true"],
QWidget#glassBackdrop QComboBox[invalid="true"],
QWidget#glassBackdrop QSpinBox[invalid="true"],
QWidget#glassBackdrop QDoubleSpinBox[invalid="true"] {{
    border: 2px solid {t.status_error.border};
    background: {t.status_error.bg};
    color: {t.status_error.fg};
    padding: 3px 7px;
}}
QWidget#glassBackdrop QGroupBox {{
    background: rgba(255, 253, 250, 0.56);
    border: 1px solid {t.glass_border};
    border-bottom-color: {t.glass_edge};
    border-radius: {t.radius_lg}px;
    margin-top: 4px;
    padding: 26px 10px 10px 10px;
    font-weight: 700;
}}
QWidget#glassBackdrop QGroupBox::title {{
    subcontrol-origin: border;
    subcontrol-position: top left;
    top: 8px;
    left: 14px;
    padding: 0 2px;
    background: transparent;
    color: {t.accent};
    font-weight: 700;
}}
QWidget#glassBackdrop QPlainTextEdit,
QWidget#glassBackdrop QTextEdit,
QWidget#glassBackdrop QListWidget,
QWidget#glassBackdrop QTreeWidget {{
    background: rgba(255, 253, 250, 0.72);
    border: 1px solid {t.hairline};
    border-radius: {t.radius_md}px;
    padding: 4px;
}}
QWidget#glassBackdrop QPlainTextEdit:disabled,
QWidget#glassBackdrop QTextEdit:disabled,
QWidget#glassBackdrop QListWidget:disabled,
QWidget#glassBackdrop QTreeWidget:disabled {{
    color: {t.disabled_text};
    background: {t.disabled_bg};
    border: 1px dashed rgba(46, 27, 32, 0.22);
}}
QWidget#glassBackdrop QListWidget#sideTabs {{
    background: rgba(255, 253, 250, 0.44);
    border: 1px solid {t.glass_border};
    border-right: 1px solid {t.hairline};
    border-radius: {t.radius_lg}px;
    padding: 4px;
    outline: none;
}}
QWidget#glassBackdrop QListWidget#sideTabs::item {{
    color: {t.text_muted};
    font-size: 12.5px;
    font-weight: 600;
    padding: 4px 8px;
    margin: 2px 0px;
    border-radius: {t.radius_sm}px;
    border-left: 3px solid transparent;
}}
QWidget#glassBackdrop QListWidget#sideTabs::item:hover {{
    background: {t.row_hover};
    color: {t.text};
}}
QWidget#glassBackdrop QListWidget#sideTabs::item:selected {{
    background: {t.glass_strong};
    color: {t.accent};
    font-weight: 700;
    border-left: 3px solid {t.accent};
}}
QWidget#glassBackdrop QPlainTextEdit#console {{
    background: {t.console_bg};
    color: {t.console_fg};
    border: 1px solid rgba(255, 255, 255, 0.14);
    border-radius: {t.radius_md}px;
    padding: 6px 8px;
    font-family: {t.font_mono};
    font-size: 12px;
    selection-background-color: {t.accent};
    selection-color: {t.accent_contrast};
}}
QWidget#glassBackdrop QTableWidget,
QWidget#glassBackdrop QTableView {{
    background: {t.panel_opaque};
    alternate-background-color: rgba(122, 2, 25, 0.025);
    border: 1px solid {t.hairline};
    border-radius: {t.radius_md}px;
    gridline-color: {t.hairline};
    selection-background-color: {t.accent_soft};
    selection-color: {t.text};
}}
QWidget#glassBackdrop QHeaderView::section {{
    background: {t.glass_strong};
    border: none;
    border-bottom: 1px solid {t.hairline};
    padding: 5px 8px;
    color: {t.text_muted};
    font-size: 12px;
    font-weight: 600;
}}
QWidget#glassBackdrop QTabWidget::pane {{
    background: rgba(255, 253, 250, 0.36);
    border: 1px solid {t.glass_border};
    border-radius: {t.radius_lg}px;
    top: -1px;
}}
QWidget#glassBackdrop QTabBar::tab {{
    background: rgba(255, 253, 250, 0.44);
    border: 1px solid {t.glass_border};
    border-radius: {t.radius_md}px;
    padding: 5px 13px;
    margin: 2px 4px 4px 0px;
    color: {t.text_muted};
    font-weight: 600;
}}
QWidget#glassBackdrop QTabBar::tab:selected {{
    background: {t.glass_strong};
    color: {t.accent};
    border-bottom: 2px solid {t.accent};
}}
QWidget#glassBackdrop QTabBar::tab:disabled {{
    background: rgba(255, 253, 250, 0.28);
    color: {t.disabled_text};
    border: 1px dashed rgba(46, 27, 32, 0.20);
}}
QWidget#glassBackdrop QTabBar::tab:selected:disabled {{
    background: rgba(255, 253, 250, 0.46);
    color: rgba(122, 2, 25, 0.44);
    border: 1px dashed rgba(122, 2, 25, 0.30);
    border-bottom: 2px dashed rgba(122, 2, 25, 0.38);
}}
QWidget#glassBackdrop QTabWidget#diagTabs::pane {{
    background: transparent;
    border: none;
    border-top: 1px solid {t.hairline};
    top: -1px;
}}
QWidget#glassBackdrop QTabWidget#diagTabs QTabBar::tab {{
    padding: 5px 12px;
    border-radius: {t.radius_md}px;
    margin: 0px 4px 5px 0px;
    font-size: 12px;
}}
QWidget#glassBackdrop QTabWidget#diagTabs QTabBar::tab:disabled {{
    background: rgba(255, 253, 250, 0.28);
    color: {t.disabled_text};
    border: 1px dashed rgba(46, 27, 32, 0.20);
}}
QWidget#glassBackdrop QSplitter::handle {{
    background: transparent;
}}
QWidget#glassBackdrop QSplitter::handle:hover {{
    background: {t.accent_soft};
    border-radius: 3px;
}}
QWidget#glassBackdrop QCheckBox,
QWidget#glassBackdrop QRadioButton {{
    spacing: 7px;
}}
QWidget#glassBackdrop QCheckBox:disabled,
QWidget#glassBackdrop QRadioButton:disabled {{
    color: {t.disabled_text};
}}
QWidget#glassBackdrop QCheckBox::indicator,
QWidget#glassBackdrop QRadioButton::indicator {{
    width: 15px;
    height: 15px;
    background: {t.panel_opaque};
    border: 1px solid rgba(122, 2, 25, 0.45);
}}
QWidget#glassBackdrop QCheckBox::indicator {{
    border-radius: {t.radius_xs}px;
}}
QWidget#glassBackdrop QRadioButton::indicator {{
    border-radius: {t.radius_md}px;
}}
QWidget#glassBackdrop QCheckBox::indicator:checked,
QWidget#glassBackdrop QRadioButton::indicator:checked {{
    background: qradialgradient(cx:0.5, cy:0.5, radius:0.6, fx:0.5, fy:0.5,
        stop:0 {t.accent}, stop:0.55 {t.accent}, stop:0.62 {t.highlight}, stop:1 {t.highlight});
    border: 1px solid {t.accent};
}}
QWidget#glassBackdrop QCheckBox::indicator:disabled,
QWidget#glassBackdrop QRadioButton::indicator:disabled {{
    background: {t.disabled_bg};
    border: 1px dashed rgba(46, 27, 32, 0.36);
}}
QWidget#glassBackdrop QCheckBox::indicator:checked:disabled,
QWidget#glassBackdrop QRadioButton::indicator:checked:disabled {{
    background: rgba(122, 2, 25, 0.30);
    border: 1px dashed rgba(122, 2, 25, 0.42);
}}
QWidget#glassBackdrop QProgressBar {{
    background: {t.hairline};
    border: none;
    border-radius: 3px;
    text-align: center;
    min-height: 6px;
}}
QWidget#glassBackdrop QProgressBar::chunk {{
    background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 {t.accent}, stop:1 {t.highlight});
    border-radius: 3px;
}}
QWidget#glassBackdrop QScrollArea {{
    border: none;
}}
"""


GLASSMORPHISM_QSS = build_glass_qss(TOKENS)


def apply_glassmorphism_theme(app: QtWidgets.QApplication) -> None:
    """Apply the shared RapidPy theme plus the glassmorphism layer (idempotent)."""

    apply_liquid_glass_theme(app)
    if GLASSMORPHISM_QSS not in app.styleSheet():
        app.setStyleSheet(app.styleSheet() + GLASSMORPHISM_QSS)


def apply_glass_shadow(widget: QtWidgets.QWidget, *, blur: float = 36.0, offset_y: float = 10.0, alpha: int = 40) -> None:
    """Soft, warm elevation for static non-plot panels.

    NEVER apply to a live plot (``pg.PlotWidget``, ``GraphicsLayoutWidget``,
    ``StageScene``, ``VerticalProfileWidget``, ``WebcamWidget``) or any
    ancestor container of a live plot.
    """

    shadow = QtWidgets.QGraphicsDropShadowEffect(widget)
    shadow.setBlurRadius(blur)
    shadow.setOffset(0, offset_y)
    shadow.setColor(QtGui.QColor(60, 20, 30, alpha))
    widget.setGraphicsEffect(shadow)


def set_status_chip(label: QtWidgets.QLabel, text: str, level: str = "neutral") -> None:
    """Show state as words plus colour so it never relies on colour alone."""

    normalized = level if level in _STATUS_LEVELS else "neutral"
    label.setObjectName("statusChip")
    label.setProperty("status", normalized)
    label.setText(text)
    label.adjustSize()
    label.setAccessibleDescription(f"{normalized} state: {text}")
    style = label.style()
    style.unpolish(label)
    style.polish(label)


class GlassHeader(QtWidgets.QFrame):
    """Single-row window header: optional icon, title, subtitle, mode widget, trailing actions, status chip & badge."""

    def __init__(
        self,
        title: str,
        subtitle: str = "",
        *,
        badge: str = "",
        icon: QtGui.QIcon | None = None,
        mode_widget: QtWidgets.QWidget | None = None,
        parent: QtWidgets.QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("glassHeader")
        self.setMinimumHeight(TOKENS.header_min_height)
        self._badge_text = badge

        layout = QtWidgets.QHBoxLayout(self)
        layout.setContentsMargins(14, 6, 12, 6)
        layout.setSpacing(10)

        self.icon_label = QtWidgets.QLabel(self)
        self.icon_label.setFixedSize(28, 28)
        self.icon_label.setAccessibleName(f"{title} icon")
        if icon is not None and not icon.isNull():
            self.icon_label.setPixmap(icon.pixmap(28, 28))
            layout.addWidget(self.icon_label)
        else:
            self.icon_label.hide()

        text_box = QtWidgets.QWidget(self)
        text_box.setSizePolicy(QtWidgets.QSizePolicy.Policy.Expanding, QtWidgets.QSizePolicy.Policy.Preferred)
        text_col = QtWidgets.QVBoxLayout(text_box)
        text_col.setContentsMargins(0, 0, 0, 0)
        text_col.setSpacing(0)
        left_top = QtCore.Qt.AlignmentFlag.AlignLeft | QtCore.Qt.AlignmentFlag.AlignVCenter
        self.title_label = QtWidgets.QLabel(title, text_box)
        self.title_label.setObjectName("glassHeaderTitle")
        self.title_label.setAlignment(left_top)
        text_col.addWidget(self.title_label)
        self.subtitle_label = QtWidgets.QLabel(subtitle, text_box)
        self.subtitle_label.setObjectName("glassHeaderSubtitle")
        self.subtitle_label.setAlignment(left_top)
        self.subtitle_label.setWordWrap(True)
        self.subtitle_label.setVisible(bool(subtitle))
        text_col.addWidget(self.subtitle_label)
        layout.addWidget(text_box, stretch=1)

        self.mode_widget = mode_widget
        if mode_widget is not None:
            layout.addWidget(mode_widget)

        self.trailing = QtWidgets.QHBoxLayout()
        self.trailing.setSpacing(6)
        layout.addLayout(self.trailing)

        fixed = (QtWidgets.QSizePolicy.Policy.Fixed, QtWidgets.QSizePolicy.Policy.Fixed)
        self.status_chip = QtWidgets.QLabel(self)
        self.status_chip.setSizePolicy(*fixed)
        set_status_chip(self.status_chip, "Idle")
        self.status_chip.setAccessibleName(f"{title} status")
        layout.addWidget(self.status_chip)

        self.badge_label = QtWidgets.QLabel(badge, self)
        self.badge_label.setObjectName("glassHeaderBadge")
        self.badge_label.setSizePolicy(*fixed)
        if badge:
            layout.addWidget(self.badge_label)
        else:
            self.badge_label.hide()

    def resizeEvent(self, event: QtGui.QResizeEvent) -> None:  # type: ignore[override]
        super().resizeEvent(event)
        if self._badge_text:
            self.badge_label.setVisible(self.width() >= 1020)

    def set_status(self, text: str, level: str = "neutral") -> None:
        set_status_chip(self.status_chip, text, level)


def install_glass_shell(
    window: QtWidgets.QMainWindow,
    content: QtWidgets.QWidget,
    *,
    title: str,
    subtitle: str = "",
    badge: str = "RapidPy",
    margins: int = 14,
    icon: QtGui.QIcon | None = None,
    mode_widget: QtWidgets.QWidget | None = None,
    banner: QtWidgets.QWidget | Sequence[QtWidgets.QWidget] | None = None,
    telemetry_strip: QtWidgets.QWidget | None = None,
) -> GlassHeader:
    """Place ``content`` under a glass header on a painted backdrop.

    The backdrop becomes the window's central widget and the original content
    is re-parented beneath the header (and any pinned banners / telemetry strip),
    so existing widget references stay valid.
    """

    backdrop = GlassBackdrop()
    outer = QtWidgets.QVBoxLayout(backdrop)
    outer.setContentsMargins(margins, margins, margins, margins)
    outer.setSpacing(6 if margins <= 10 else 10)
    header = GlassHeader(title, subtitle, badge=badge, icon=icon, mode_widget=mode_widget)
    outer.addWidget(header)
    if banner is not None:
        banners = [banner] if isinstance(banner, QtWidgets.QWidget) else list(banner)
        for item in banners:
            item.setParent(backdrop)
            outer.addWidget(item)
    if telemetry_strip is not None:
        telemetry_strip.setParent(backdrop)
        outer.addWidget(telemetry_strip)
    content.setParent(backdrop)
    outer.addWidget(content, stretch=1)
    window.setCentralWidget(backdrop)
    return header


def style_glass_plot(plot_widget, *, x_label: str | None = None, y_label: str | None = None) -> None:
    """Give a pyqtgraph PlotWidget an opaque warm parchment canvas matching v2 cards."""

    plot_widget.setBackground(QtGui.QColor(TOKENS.plot_bg))
    item = plot_widget.getPlotItem()
    axis_pen = QtGui.QPen(QtGui.QColor(TOKENS.text_muted), 1)
    text_pen = QtGui.QPen(QtGui.QColor(TOKENS.text))
    for name in ("left", "bottom", "right", "top"):
        axis = item.getAxis(name)
        axis.setPen(axis_pen)
        axis.setTextPen(text_pen)
    if x_label is not None:
        item.setLabel("bottom", x_label, color=TOKENS.text)
    if y_label is not None:
        item.setLabel("left", y_label, color=TOKENS.text)
    item.showGrid(x=True, y=True, alpha=0.14)


def fit_workspace_window(
    window: QtWidgets.QWidget,
    preferred: tuple[int, int],
    *,
    screen: QtGui.QScreen | None = None,
    fraction: float = 0.94,
) -> tuple[int, int]:
    """Size a data-dense instrument window to the visible working area.

    The shared bounds guard deliberately keeps generic windows compact; the
    instrument panels need room for their plots and controls, so they opt in
    to this handler instead.  The window may grow to the working area but its
    minimum never exceeds it, so nothing is forced off-screen or clipped.
    """

    screen = screen or window.screen() or QtWidgets.QApplication.primaryScreen()
    if screen is None:
        return window.width(), window.height()
    area = screen.availableGeometry()
    # Client sizes: leave room for the title bar and borders.
    outer, client = window.frameGeometry(), window.geometry()
    room_w = max(1, area.width() - (outer.width() - client.width()))
    room_h = max(1, area.height() - (outer.height() - client.height()))
    width = max(1, min(int(preferred[0]), int(area.width() * fraction), room_w))
    height = max(1, min(int(preferred[1]), int(area.height() * fraction), room_h))
    minimum = window.minimumSize()
    window.setMinimumSize(min(minimum.width(), room_w), min(minimum.height(), room_h))
    allow_maximize(window)
    if window.isMaximized() or window.isFullScreen():
        return area.width(), area.height()
    window.resize(width, height)
    frame = window.frameGeometry()
    x = max(area.left(), min(frame.left(), area.right() - frame.width() + 1))
    y = max(area.top(), min(frame.top(), area.bottom() - frame.height() + 1))
    window.move(x, y)
    return width, height
