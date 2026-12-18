"""Offscreen tests for rapidpy_common.widgets."""

from __future__ import annotations

import os
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6 import QtCore, QtWidgets
from PySide6.QtTest import QTest

import sys
from pathlib import Path

# Source checkout: the shared backend and sibling modules sit next to this repository.
sys.path[:0] = [str(p) for p in Path(__file__).resolve().parents[2:3]]

from rapidpy_common.widgets import (
    ConsolePanel,
    GlassBanner,
    KpiPill,
    PathEdit,
    PlotReadoutRow,
    SegmentedControl,
    SideTabRail,
    TelemetryStrip,
)


class SharedWidgetsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def test_long_path_wraps_between_edits_without_changing_the_value(self) -> None:
        path = "C:/" + "calibration/" * 8 + "readings.csv"
        edit = PathEdit(path)
        self.addCleanup(edit.deleteLater)
        edit.resize(180, 30)
        edit.show()
        edit.clearFocus()
        self.app.processEvents()
        self.assertGreater(edit.height(), edit.sizeHint().height())
        self.assertFalse(edit.grab().isNull())
        edit.setFocus()
        self.assertEqual(edit.text(), path)
        edit.setText("short.csv")
        self.assertEqual(edit.minimumHeight(), edit.sizeHint().height())

    def test_segmented_control_selection_and_roving_keyboard(self) -> None:
        seg = SegmentedControl([("live", "Live"), ("history", "History"), ("diag", "Diag")], value="live")
        self.addCleanup(seg.deleteLater)
        self.addCleanup(seg.hide)
        seg.show()
        self.app.processEvents()

        seen: list[str] = []
        seg.changed.connect(seen.append)
        self.assertEqual(seg.value(), "live")

        seg._buttons["live"].setFocus()
        QTest.keyClick(seg._buttons["live"], QtCore.Qt.Key.Key_Right)
        self.assertEqual(seg.value(), "history")
        QTest.keyClick(seg._buttons["history"], QtCore.Qt.Key.Key_End)
        self.assertEqual(seg.value(), "diag")
        QTest.keyClick(seg._buttons["diag"], QtCore.Qt.Key.Key_Home)
        self.assertEqual(seg.value(), "live")
        QTest.keyClick(seg._buttons["live"], QtCore.Qt.Key.Key_Left)
        self.assertEqual(seg.value(), "diag")
        self.assertEqual(seen, ["history", "diag", "live", "diag"])

        seg.set_value("history")
        self.assertEqual(seg.value(), "history")
        with self.assertRaises(KeyError):
            seg.set_value("missing")

        seg.setEnabled(False)
        self.assertEqual(seg._buttons["live"].cursor().shape(), QtCore.Qt.CursorShape.ArrowCursor)

    def test_side_tab_rail_three_and_four_tuples(self) -> None:
        w1 = QtWidgets.QLabel("Page 1")
        w2 = QtWidgets.QLabel("Page 2")
        rail = SideTabRail([
            ("one", "First", w1),
            ("two", "Second", "Second page tooltip", w2),
        ], rail_width=112)
        self.addCleanup(rail.deleteLater)
        self.addCleanup(rail.hide)
        rail.show()
        self.app.processEvents()

        seen: list[str] = []
        rail.currentChanged.connect(seen.append)

        self.assertEqual(rail.nav.objectName(), "sideTabs")
        self.assertEqual(rail.stack.objectName(), "sideTabPages")
        self.assertEqual(rail.nav.item(1).toolTip(), "Second page tooltip")
        self.assertEqual(rail.current_key(), "one")
        self.assertIs(rail.stack.currentWidget(), rail.pages["one"])

        rail.set_current_key("two")
        self.assertEqual(rail.current_key(), "two")
        self.assertIs(rail.stack.currentWidget(), rail.pages["two"])
        self.assertEqual(seen, ["two"])

        rail.nav.setFocus()
        QTest.keyClick(rail.nav, QtCore.Qt.Key.Key_Up)
        self.assertEqual(rail.current_key(), "one")

        with self.assertRaises(KeyError):
            rail.set_current_key("missing")

    def test_glass_banner_safety_dismiss_policy(self) -> None:
        info = GlassBanner("info", "Ready to run.", dismissible=True)
        self.addCleanup(info.deleteLater)
        info.show()
        self.assertIsNotNone(info.dismiss_button)
        dismissed: list[bool] = []
        info.dismissed.connect(lambda: dismissed.append(True))
        assert info.dismiss_button is not None
        info.dismiss_button.click()
        self.assertTrue(info.isHidden())
        self.assertEqual(dismissed, [True])

        # Safety invariant: warning and danger banners ignore dismissible=True
        for level in ("warning", "danger"):
            banner = GlassBanner(level, "Interlock active", dismissible=True)  # type: ignore[arg-type]
            self.addCleanup(banner.deleteLater)
            self.assertIsNone(banner.dismiss_button)
            self.assertTrue(banner.label.wordWrap())
            action = QtWidgets.QPushButton("Inspect")
            banner.add_action(action)
            self.assertTrue(banner.isAncestorOf(action))
            banner.set_text("Updated warning")
            self.assertEqual(banner.label.text(), "Updated warning")

    def test_telemetry_strip_and_kpi_pill(self) -> None:
        strip = TelemetryStrip()
        self.addCleanup(strip.deleteLater)
        self.assertIsNone(strip.graphicsEffect())

        pill = strip.add_kpi("field", "Live Field", "0.00 mT")
        self.assertIsInstance(pill, KpiPill)
        pill.set_value("12.34 mT")
        self.assertEqual(pill.value_label.text(), "12.34 mT")

        chip = QtWidgets.QLabel("Connected")
        cell = strip.add_widget("Status", chip)
        self.assertTrue(cell.isAncestorOf(chip))

        stop_btn = QtWidgets.QPushButton("Stop")
        strip.add_safety_action(stop_btn)
        self.assertTrue(strip.isAncestorOf(stop_btn))

    def test_console_panel_bounds_semantic_lines_and_actions(self) -> None:
        panel = ConsolePanel(max_blocks=99999, show_footer=True)
        self.addCleanup(panel.deleteLater)
        self.assertEqual(panel.edit.maximumBlockCount(), 5000)
        self.assertTrue(panel.edit.isReadOnly())
        self.assertFalse(panel.edit.isUndoRedoEnabled())
        self.assertTrue(panel.edit.tabChangesFocus())
        self.assertEqual(len(panel.header_actions()), 3)

        panel.append_line("Connected", level="ok")
        panel.append_line("Caution", level="warn")
        panel.append_line("Fault", level="error")
        lines = panel.edit.toPlainText().splitlines()
        self.assertEqual(lines, ["Connected", "Caution", "Fault"])

        panel.clear()
        self.assertEqual(panel.edit.toPlainText(), "")

    def test_plot_readout_row_emits_no_layout_request(self) -> None:
        host = QtWidgets.QWidget()
        self.addCleanup(host.deleteLater)
        self.addCleanup(host.hide)
        layout = QtWidgets.QVBoxLayout(host)
        row = PlotReadoutRow("Initial")
        layout.addWidget(row)
        host.resize(400, 80)
        host.show()
        self.app.processEvents()

        requests: list[QtCore.QObject] = []

        class _Filter(QtCore.QObject):
            def eventFilter(self, watched, event):
                if event.type() == QtCore.QEvent.Type.LayoutRequest:
                    requests.append(watched)
                return False

        watcher = _Filter(host)
        host.installEventFilter(watcher)
        for i in range(10):
            row.set_text(f"t={i * 0.001:.3f}s V={i * 0.1:.2f}V")
            self.app.processEvents()
        self.assertEqual(requests, [])

    def test_warning_and_danger_banners_render_high_salience_tinted_backgrounds(self) -> None:
        import numpy as np
        from PySide6 import QtGui
        from rapidpy_common import glass, safety_ui
        from rapidpy_common.startup_closeout import Owner, PendingStatus

        glass.apply_glassmorphism_theme(self.app)
        host = glass.GlassBackdrop()
        self.addCleanup(host.deleteLater)
        self.addCleanup(host.hide)
        layout = QtWidgets.QVBoxLayout(host)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.setSpacing(10)

        warn = GlassBanner("warning", "Relay wiring needs confirmation")
        warn_btn = QtWidgets.QPushButton("Relay Wiring Setup...")
        warn_btn.setObjectName("compactBtn")
        warn.add_action(warn_btn)
        layout.addWidget(warn)

        safety = safety_ui.SafetyBanner()
        safety.show_status(PendingStatus("own", "Outputs held by previous run.", Owner("adwin_comms"), None))
        layout.addWidget(safety)

        danger = GlassBanner("danger", "Over-voltage interlock tripped")
        layout.addWidget(danger)

        host.resize(760, 220)
        host.show()
        self.app.processEvents()

        img = host.grab().toImage().convertToFormat(QtGui.QImage.Format.Format_RGBA8888)
        arr = np.frombuffer(img.constBits(), dtype=np.uint8).reshape(img.height(), img.width(), 4)[:, :, :3]

        def median_bg_rgb(widget: QtWidgets.QWidget) -> tuple[float, float, float]:
            pos = widget.mapTo(host, QtCore.QPoint(0, 0))
            # Sample right-of-text interior strip where banner background fill is unobstructed
            y0, y1 = pos.y() + 6, pos.y() + max(8, widget.height() - 6)
            x0, x1 = pos.x() + widget.width() // 2, pos.x() + max(widget.width() // 2 + 10, widget.width() - 180)
            patch = arr[y0:y1, x0:x1]
            return tuple(float(np.median(patch[:, :, c])) for c in range(3))

        for name, widget in (("GlassBanner(warning)", warn), ("SafetyBanner", safety)):
            with self.subTest(banner=name):
                r, g, b = median_bg_rgb(widget)
                # Unmistakable amber tint: high R, warm G, noticeably suppressed B
                self.assertGreater(r, g, f"{name} expected R > G, got RGB=({r:.1f}, {g:.1f}, {b:.1f})")
                self.assertGreater(g, b, f"{name} expected G > B, got RGB=({r:.1f}, {g:.1f}, {b:.1f})")
                self.assertGreaterEqual(r - b, 45.0, f"{name} background is too pale/neutral: RGB=({r:.1f}, {g:.1f}, {b:.1f})")
                self.assertGreaterEqual(g - b, 25.0, f"{name} background lacks amber chroma: RGB=({r:.1f}, {g:.1f}, {b:.1f})")

        dr, dg, db = median_bg_rgb(danger)
        self.assertGreaterEqual(dr - dg, 18.0, f"Danger banner should be maroon-tinted: RGB=({dr:.1f}, {dg:.1f}, {db:.1f})")
        self.assertGreaterEqual(dr - db, 15.0, f"Danger banner should be maroon-tinted: RGB=({dr:.1f}, {dg:.1f}, {db:.1f})")


if __name__ == "__main__":
    unittest.main()
