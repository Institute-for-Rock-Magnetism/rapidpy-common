"""Offscreen tests for RapidPy v2 design tokens, WCAG contrast, and backward-compatible APIs."""

from __future__ import annotations

from dataclasses import FrozenInstanceError
import os
import re
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6 import QtCore, QtGui, QtWidgets
import pyqtgraph as pg

import sys
from pathlib import Path

# Source checkout: the shared backend and sibling modules sit next to this repository.
sys.path[:0] = [str(p) for p in Path(__file__).resolve().parents[2:3]]

from rapidpy_common import glass, palette, safety_ui, ui
from rapidpy_common.startup_closeout import Owner, PendingStatus
from rapidpy_common.tokens import RapidTokens, StatusStyle, TOKENS


_RGBA_RE = re.compile(r"rgba\(\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)\s*,\s*([0-9.]+)\s*\)")


def _parse_color(spec: str) -> tuple[int, int, int, float]:
    spec = spec.strip()
    if spec.startswith("#"):
        hex_str = spec[1:]
        return (
            int(hex_str[0:2], 16),
            int(hex_str[2:4], 16),
            int(hex_str[4:6], 16),
            1.0,
        )
    match = _RGBA_RE.fullmatch(spec)
    if match:
        return (
            int(match.group(1)),
            int(match.group(2)),
            int(match.group(3)),
            float(match.group(4)),
        )
    raise ValueError(f"Unsupported colour format: {spec!r}")


def _blend(fg_rgba: tuple[int, int, int, float], bg_rgb: tuple[int, int, int]) -> tuple[float, float, float]:
    r, g, b, a = fg_rgba
    return (
        r * a + bg_rgb[0] * (1.0 - a),
        g * a + bg_rgb[1] * (1.0 - a),
        b * a + bg_rgb[2] * (1.0 - a),
    )


def _relative_luminance(rgb: tuple[float, float, float]) -> float:
    def channel(value: float) -> float:
        s = value / 255.0
        return s / 12.92 if s <= 0.03928 else ((s + 0.055) / 1.055) ** 2.4

    r, g, b = rgb
    return 0.2126 * channel(r) + 0.7152 * channel(g) + 0.0722 * channel(b)


def _contrast_ratio(rgb1: tuple[float, float, float], rgb2: tuple[float, float, float]) -> float:
    l1 = _relative_luminance(rgb1)
    l2 = _relative_luminance(rgb2)
    hi, lo = (l1, l2) if l1 >= l2 else (l2, l1)
    return (hi + 0.05) / (lo + 0.05)


class DesignTokenTests(unittest.TestCase):
    WORST_CASE_BLOBS = (
        ("maroon_peak", (0xEA, 0xD7, 0xD6)),
        ("gold_peak", (0xFA, 0xEC, 0xD0)),
        ("teal_peak", (0xDD, 0xEC, 0xE8)),
    )

    def test_tokens_are_frozen_and_complete(self) -> None:
        self.assertIsInstance(TOKENS, RapidTokens)
        self.assertIsInstance(TOKENS.status_neutral, StatusStyle)
        with self.assertRaises(FrozenInstanceError):
            TOKENS.accent = "#000000"  # type: ignore[misc]
        self.assertEqual(TOKENS.accent, "#7A0219")
        self.assertEqual(TOKENS.highlight, "#FDB515")
        self.assertEqual(TOKENS.secondary, "#0F766E")
        self.assertEqual(TOKENS.plot_bg, "#FFFDF9")
        self.assertEqual(TOKENS.space_4, 10)
        self.assertEqual(TOKENS.radius_md, 8)
        self.assertEqual(TOKENS.radius_card, 16)
        self.assertEqual(TOKENS.header_min_height, 44)
        self.assertEqual(TOKENS.card_header_height, 38)
        self.assertEqual(TOKENS.side_rail_width, 36)

    def test_no_grainatlas_cool_blue_drift(self) -> None:
        forbidden = ("#2F6FDE", "#2563EB", "#EEF2F8", "#C9DBFF", "#17202E", "#556172", "#7D8899")
        qss_upper = glass.GLASSMORPHISM_QSS.upper()
        for hex_code in forbidden:
            self.assertNotIn(hex_code, qss_upper)
            self.assertNotIn(hex_code, str(TOKENS).upper())

    def test_wcag_aa_contrast_normal_text(self) -> None:
        text_rgb = _parse_color(TOKENS.text)[:3]
        muted_rgb = _parse_color(TOKENS.text_muted)[:3]
        glass_rgba = _parse_color(TOKENS.glass)
        glass_strong_rgba = _parse_color(TOKENS.glass_strong)

        for name, blob in self.WORST_CASE_BLOBS:
            with self.subTest(blob=name):
                on_glass = _blend(glass_rgba, blob)
                on_strong = _blend(glass_strong_rgba, blob)
                self.assertGreaterEqual(_contrast_ratio(text_rgb, on_glass), 4.5)
                self.assertGreaterEqual(_contrast_ratio(muted_rgb, on_strong), 4.5)

        for status_name in (
            "status_neutral",
            "status_info",
            "status_ready",
            "status_active",
            "status_warning",
            "status_error",
            "status_simulated",
            "banner_warning",
            "banner_danger",
        ):
            style: StatusStyle = getattr(TOKENS, status_name)
            fg = _parse_color(style.fg)[:3]
            bg_rgba = _parse_color(style.bg)
            for blob_name, blob in self.WORST_CASE_BLOBS:
                with self.subTest(status=status_name, blob=blob_name):
                    blended = _blend(bg_rgba, blob)
                    self.assertGreaterEqual(_contrast_ratio(fg, blended), 4.5)

        self.assertGreaterEqual(
            _contrast_ratio(_parse_color(TOKENS.console_fg)[:3], _parse_color(TOKENS.console_bg)[:3]),
            4.5,
        )
        self.assertGreaterEqual(
            _contrast_ratio(_parse_color(TOKENS.accent_contrast)[:3], _parse_color(TOKENS.accent)[:3]),
            4.5,
        )

    def test_wcag_contrast_plots_and_focus_boundaries(self) -> None:
        plot_bg = _parse_color(TOKENS.plot_bg)[:3]
        for pen in TOKENS.plot_pens:
            with self.subTest(pen=pen):
                self.assertGreaterEqual(_contrast_ratio(_parse_color(pen)[:3], plot_bg), 3.0)

        accent_rgb = _parse_color(TOKENS.accent)[:3]
        highlight_rgb = _parse_color(TOKENS.focus_ring_on_solid)[:3]
        self.assertGreaterEqual(_contrast_ratio(highlight_rgb, accent_rgb), 3.0)

        focus_blended = _blend(_parse_color(TOKENS.focus_ring), _parse_color(TOKENS.panel_opaque)[:3])
        self.assertGreaterEqual(_contrast_ratio(focus_blended, _parse_color(TOKENS.panel_opaque)[:3]), 3.0)


class BackwardCompatibilityTests(unittest.TestCase):
    def setUp(self) -> None:
        self.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def test_existing_public_names_still_import(self) -> None:
        for name in (
            "GlassPalette",
            "GLASS",
            "GLASSMORPHISM_QSS",
            "GlassBackdrop",
            "GlassHeader",
            "set_status_chip",
            "install_glass_shell",
            "apply_glassmorphism_theme",
            "style_glass_plot",
            "fit_workspace_window",
            "apply_glass_shadow",
            "build_glass_qss",
        ):
            self.assertTrue(hasattr(glass, name), f"rapidpy_common.glass missing {name}")

        for name in (
            "MIN_WINDOW_WIDTH",
            "MIN_WINDOW_HEIGHT",
            "WORKSPACE_FRACTION",
            "clamp_window_geometry",
            "workspace_window_size",
            "apply_window_bounds_guard",
            "apply_liquid_glass_theme",
            "load_app_icon",
            "set_app_icon",
            "apply_card_shadow",
        ):
            self.assertTrue(hasattr(ui, name), f"rapidpy_common.ui missing {name}")

        for name in ("SafetyBanner", "LifecycleRunner", "CloseoutGuard", "ask_close_unverified"):
            self.assertTrue(hasattr(safety_ui, name), f"rapidpy_common.safety_ui missing {name}")

        for name in ("MAROON", "GOLD", "NEUTRAL_BG", "CARD_BG", "TEXT"):
            self.assertTrue(hasattr(palette, name), f"rapidpy_common.palette missing {name}")

    def test_status_chip_supports_simulated_and_accessible_description(self) -> None:
        label = QtWidgets.QLabel()
        self.addCleanup(label.deleteLater)
        for level in ("neutral", "ready", "active", "warning", "error", "simulated"):
            glass.set_status_chip(label, f"State {level}", level)
            self.assertEqual(label.objectName(), "statusChip")
            self.assertEqual(label.property("status"), level)
            self.assertEqual(label.text(), f"State {level}")
            self.assertEqual(label.accessibleDescription(), f"{level} state: State {level}")
        glass.set_status_chip(label, "Fallback", "unknown_level")
        self.assertEqual(label.property("status"), "neutral")

    def test_glass_header_no_shadow_and_badge_auto_hide(self) -> None:
        mode = QtWidgets.QLabel("Mode")
        header = glass.GlassHeader("Tester", "Sub", badge="RapidPy", mode_widget=mode)
        self.addCleanup(header.deleteLater)
        self.assertIsNone(header.graphicsEffect())
        self.assertIs(header.mode_widget, mode)
        header.show()
        self.app.processEvents()
        header.setMaximumSize(16777215, 16777215)
        header.resize(1100, 48)
        self.app.processEvents()
        self.assertTrue(header.badge_label.isVisible())
        header.resize(960, 48)
        self.app.processEvents()
        self.assertFalse(header.badge_label.isVisible())
        header.hide()

    def test_install_glass_shell_backward_compat_and_additive_kwargs(self) -> None:
        win1 = QtWidgets.QMainWindow()
        self.addCleanup(win1.deleteLater)
        body1 = QtWidgets.QWidget()
        hdr1 = glass.install_glass_shell(win1, body1, title="Legacy App", subtitle="Desc")
        self.assertIsInstance(hdr1, glass.GlassHeader)
        self.assertTrue(win1.centralWidget().isAncestorOf(body1))

        win2 = QtWidgets.QMainWindow()
        self.addCleanup(win2.deleteLater)
        body2 = QtWidgets.QWidget()
        banner = QtWidgets.QFrame()
        strip = QtWidgets.QFrame()
        hdr2 = glass.install_glass_shell(
            win2,
            body2,
            title="Modern App",
            margins=10,
            banner=banner,
            telemetry_strip=strip,
        )
        self.assertIsInstance(hdr2, glass.GlassHeader)
        self.assertTrue(win2.centralWidget().isAncestorOf(banner))
        self.assertTrue(win2.centralWidget().isAncestorOf(strip))
        self.assertTrue(win2.centralWidget().isAncestorOf(body2))

    def test_style_glass_plot_uses_opaque_warm_canvas(self) -> None:
        plot = pg.PlotWidget()
        self.addCleanup(plot.deleteLater)
        glass.style_glass_plot(plot, x_label="Time (s)", y_label="Voltage (V)")
        brush = plot.backgroundBrush()
        self.assertEqual(brush.color().name().upper(), TOKENS.plot_bg)
        self.assertEqual(brush.color().alpha(), 255)

    def test_safety_banner_uses_shared_tokens_and_word_wrap(self) -> None:
        banner = safety_ui.SafetyBanner()
        self.addCleanup(banner.deleteLater)
        self.assertEqual(banner.objectName(), "safetyBanner")
        self.assertEqual(banner.styleSheet(), "")
        self.assertTrue(banner.label.wordWrap())
        banner.show_status(PendingStatus("own", "Outputs held by previous run.", Owner("adwin_comms"), None))
        self.assertFalse(banner.isHidden())
        self.assertFalse(banner.recover_button.isHidden())
        self.assertEqual(banner.label.text(), "Outputs held by previous run.")

    def test_disabled_controls_render_measurably_faded_vs_enabled(self) -> None:
        import numpy as np

        glass.apply_glassmorphism_theme(self.app)
        host = glass.GlassBackdrop()
        self.addCleanup(host.deleteLater)
        self.addCleanup(host.hide)
        layout = QtWidgets.QVBoxLayout(host)
        card = QtWidgets.QFrame(host)
        card.setObjectName("card")
        grid = QtWidgets.QGridLayout(card)
        layout.addWidget(card)

        def _make_btn(text: str, name: str = "") -> QtWidgets.QPushButton:
            btn = QtWidgets.QPushButton(text)
            if name:
                btn.setObjectName(name)
            return btn

        def _make_tool(text: str, name: str = "") -> QtWidgets.QToolButton:
            btn = QtWidgets.QToolButton()
            btn.setText(text)
            if name:
                btn.setObjectName(name)
            return btn

        cases = [
            ("secondary", lambda: _make_btn("Run Self-Test")),
            ("compactBtn", lambda: _make_btn("Run Self-Test", "compactBtn")),
            ("accent", lambda: _make_btn("Connect / Boot", "accent")),
            ("danger", lambda: _make_btn("Clear Fault", "danger")),
            ("tool", lambda: _make_tool("Action")),
            ("checkbox", lambda: QtWidgets.QCheckBox("Force reboot")),
            ("lineedit", lambda: QtWidgets.QLineEdit("ADwin9.btl")),
        ]
        pairs: list[tuple[str, QtWidgets.QWidget, QtWidgets.QWidget]] = []
        for row, (label, factory) in enumerate(cases):
            en = factory()
            dis = factory()
            dis.setEnabled(False)
            grid.addWidget(en, row, 0)
            grid.addWidget(dis, row, 1)
            pairs.append((label, en, dis))

        host.resize(520, 420)
        host.show()
        self.app.processEvents()

        img = host.grab().toImage().convertToFormat(QtGui.QImage.Format.Format_RGBA8888)
        arr = np.frombuffer(img.constBits(), dtype=np.uint8).reshape(img.height(), img.width(), 4)[:, :, :3]

        def text_region_p2_lum(widget: QtWidgets.QWidget) -> float:
            pos = widget.mapTo(host, QtCore.QPoint(0, 0))
            # Inset 3px to sample interior text/fill rather than outer focus/border edge
            sub = arr[
                pos.y() + 3 : pos.y() + max(4, widget.height() - 3),
                pos.x() + 3 : pos.x() + max(4, widget.width() - 3),
            ]
            lum = 0.2126 * sub[:, :, 0] + 0.7152 * sub[:, :, 1] + 0.0722 * sub[:, :, 2]
            return float(np.percentile(lum, 2))

        for label, en, dis in pairs:
            with self.subTest(control=label):
                en_lum = text_region_p2_lum(en)
                dis_lum = text_region_p2_lum(dis)
                self.assertGreater(
                    dis_lum - en_lum,
                    35.0,
                    f"Disabled {label} should render measurably faded (enabled p2={en_lum:.1f}, disabled p2={dis_lum:.1f})",
                )


if __name__ == "__main__":
    unittest.main()
