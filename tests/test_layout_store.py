"""Offscreen tests for rapidpy_common.layout_store."""

from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6 import QtCore, QtWidgets

import sys

# Source checkout: the shared backend and sibling modules sit next to this repository.
sys.path[:0] = [str(p) for p in Path(__file__).resolve().parents[2:3]]

from rapidpy_common.layout_store import (
    LAYOUT_VERSION,
    clamp_window_to_screen,
    clear_layout,
    load_layout,
    restore_window_geometry,
    save_layout,
    validate_layout_record,
)
from rapidpy_common.ui import _refit_top_level_windows, apply_window_bounds_guard


def _sample_record() -> dict:
    return {
        "version": LAYOUT_VERSION,
        "geometry": [40, 50, 900, 620],
        "maximized": False,
        "slots": {"left": ["controls", "console"], "right": ["plot"]},
        "splits": {"columns": 0.41, "left": 0.64, "right": 0.64},
        "collapsed": {"controls": False, "console": False, "plot": False},
        "side_collapsed": False,
        "tabs": {"controls": "board", "diagnostics": 0},
    }


class LayoutStoreTests(unittest.TestCase):
    CARD_KEYS = ("controls", "console", "plot")
    TAB_SPECS = {"controls": ("board", "relays", "sine"), "diagnostics": range(2)}

    def setUp(self) -> None:
        self.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "config.json"

    def test_the_title_bar_stays_on_the_screen_however_a_window_places_itself(self) -> None:
        class Careless(QtWidgets.QWidget):
            def _fit_to_screen(self, screen=None):
                # The inside of the window at the top of the screen puts its title bar above it.
                self.setGeometry(self.screen().availableGeometry())

        window = Careless()
        self.addCleanup(window.deleteLater)
        window.show()
        self.app.processEvents()
        if window.frameGeometry() == window.geometry():
            self.skipTest("This platform draws no window border.")
        _refit_top_level_windows(self.app, include=lambda candidate: candidate is window)
        self.assertTrue(window.screen().availableGeometry().contains(window.frameGeometry()), window.frameGeometry())

    def test_restored_minimum_reserves_the_action_row(self) -> None:
        window = QtWidgets.QWidget()
        self.addCleanup(window.deleteLater)
        row = QtWidgets.QHBoxLayout(window)
        for text in ("Connect", "Home all", "Stop all"):
            row.addWidget(QtWidgets.QPushButton(text))
        restore_window_geometry(window, None, preferred=(600, 400), min_size=(120, 100))
        window.resize(window.minimumSize())
        window.show()
        self.app.processEvents()
        for action in window.findChildren(QtWidgets.QPushButton):
            self.assertGreaterEqual(action.width(), action.minimumSizeHint().width())
            self.assertTrue(window.rect().contains(action.geometry()))

    def test_valid_record_and_round_trip_preserves_siblings(self) -> None:
        record = _sample_record()
        self.assertTrue(validate_layout_record(record, card_keys=self.CARD_KEYS, tab_specs=self.TAB_SPECS))

        self.path.write_text(
            json.dumps({
                "board_num": 3,
                "legacy_relay_settings": {"axial": 3},
                "dock_state": "old_qt_blob",
                "controls_tab": "sine",
            }),
            encoding="utf-8",
        )
        ok = save_layout(self.path, record, legacy_keys=("dock_state", "controls_tab"))
        self.assertTrue(ok)

        raw = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(raw["board_num"], 3)
        self.assertEqual(raw["legacy_relay_settings"], {"axial": 3})
        self.assertNotIn("dock_state", raw)
        self.assertNotIn("controls_tab", raw)
        self.assertEqual(raw["layout"], record)

        loaded = load_layout(self.path, card_keys=self.CARD_KEYS, tab_specs=self.TAB_SPECS)
        self.assertEqual(loaded, record)

        cleared = clear_layout(self.path, legacy_keys=("dock_state", "controls_tab"))
        self.assertTrue(cleared)
        raw_after = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(raw_after, {"board_num": 3, "legacy_relay_settings": {"axial": 3}})
        self.assertIsNone(load_layout(self.path, card_keys=self.CARD_KEYS, tab_specs=self.TAB_SPECS))

    def test_version_and_corrupt_records_fall_back_to_none(self) -> None:
        base = _sample_record()
        invalid_records = [
            None,
            "not-a-dict",
            [],
            dict(base, version=1),
            dict(base, version=LAYOUT_VERSION + 1),
            dict(base, version=True),
            dict(base, slots={"left": ["controls", "console", "plot"], "right": []}),
            dict(base, slots={"left": ["plot", "plot"], "right": ["console"]}),
            dict(base, slots={"left": ["controls"], "right": ["plot"]}),
            dict(base, splits={"columns": 0.0, "left": 0.5, "right": 0.5}),
            dict(base, splits={"columns": 1.0, "left": 0.5, "right": 0.5}),
            dict(base, splits={"columns": float("nan"), "left": 0.5, "right": 0.5}),
            dict(base, splits={"columns": float("inf"), "left": 0.5, "right": 0.5}),
            dict(base, splits={"columns": True, "left": 0.5, "right": 0.5}),
            dict(base, collapsed={"controls": 1, "console": False, "plot": False}),
            dict(base, collapsed={"controls": False}),
            dict(base, side_collapsed=1),
            dict(base, geometry=[0, 0, 0, 500]),
            dict(base, geometry=[0, 0, 70000, 500]),
            dict(base, geometry=[2_000_000, 0, 800, 600]),
            dict(base, geometry=[0, 0, 800.5, 600]),
            dict(base, maximized="false"),
            dict(base, tabs={"controls": "removed", "diagnostics": 0}),
            dict(base, tabs={"controls": "board", "diagnostics": 99}),
            dict(base, tabs={"controls": "board", "diagnostics": True}),
            dict(base, tabs={"controls": "board"}),
        ]
        for candidate in invalid_records:
            with self.subTest(candidate=candidate):
                self.assertFalse(
                    validate_layout_record(candidate, card_keys=self.CARD_KEYS, tab_specs=self.TAB_SPECS)
                )

        # Corrupt JSON file returns None safely
        self.path.write_text("{broken json", encoding="utf-8")
        self.assertIsNone(load_layout(self.path, card_keys=self.CARD_KEYS, tab_specs=self.TAB_SPECS))

        # Non-dict JSON root returns None safely
        self.path.write_text("[1, 2, 3]", encoding="utf-8")
        self.assertIsNone(load_layout(self.path, card_keys=self.CARD_KEYS, tab_specs=self.TAB_SPECS))

        # Missing file returns None and clear_layout succeeds without creating a file
        missing = Path(self.tmp.name) / "missing.json"
        self.assertIsNone(load_layout(missing, card_keys=self.CARD_KEYS))
        self.assertTrue(clear_layout(missing))
        self.assertFalse(missing.exists())

    def test_clamp_and_restore_window_geometry_with_bounds_guard(self) -> None:
        apply_window_bounds_guard(self.app)
        win = QtWidgets.QMainWindow()
        self.addCleanup(win.deleteLater)
        self.addCleanup(win.hide)

        area = (win.screen() or self.app.primaryScreen()).availableGeometry()
        target_w = min(740, area.width())
        target_h = min(560, area.height())
        record = _sample_record()
        record["geometry"] = [area.left() + 16, area.top() + 18, target_w, target_h]

        restored = restore_window_geometry(win, record, preferred=(1680, 940), min_size=(640, 480))
        self.assertTrue(restored)
        self.assertTrue(win.property("_rapidpy_layout_managed"))
        win.show()
        self.app.processEvents()
        self.assertEqual(win.size(), QtCore.QSize(target_w, target_h))
        self.assertTrue(area.contains(win.frameGeometry()))

        # Off-screen window is clamped back inside availableGeometry
        win.move(-8000, -8000)
        clamp_window_to_screen(win)
        self.assertTrue(area.contains(win.frameGeometry()))

        # Oversized window shrinks to fit screen without error
        win.resize(area.width() + 500, area.height() + 500)
        clamp_window_to_screen(win)
        self.assertLessEqual(win.frameGeometry().width(), area.width())
        self.assertLessEqual(win.frameGeometry().height(), area.height())

        # None record falls back cleanly
        self.assertFalse(restore_window_geometry(win, None, preferred=(1280, 800)))


if __name__ == "__main__":
    unittest.main()
