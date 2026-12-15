"""Offscreen tests for rapidpy_common.workspace (CardWorkspace, dividers, keyboard, DensePlot fps)."""

from __future__ import annotations

import os
import time
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
import pyqtgraph as pg
from PySide6 import QtCore, QtGui, QtWidgets
from PySide6.QtTest import QTest

import sys
from pathlib import Path

# Source checkout: the shared backend and sibling modules sit next to this repository.
sys.path[:0] = [str(p) for p in Path(__file__).resolve().parents[2:3]]

from rapidpy_common.dense_plot import DensePlot, DenseSeries, waveform_curve
from rapidpy_common.workspace import (
    DEFAULT_SPLITS,
    HEADER,
    RAIL,
    CardSpec,
    CardWorkspace,
)


class CardWorkspaceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def _make_workspace(self, specs: list[CardSpec], **kwargs) -> CardWorkspace:
        ws = CardWorkspace(specs, **kwargs)
        self.addCleanup(ws.deleteLater)
        self.addCleanup(ws.hide)
        ws.resize(1280, 760)
        ws.show()
        self.app.processEvents()
        return ws

    def _three_card_specs(self) -> tuple[list[CardSpec], QtWidgets.QWidget]:
        overview = QtWidgets.QLabel("Overview")
        plot_body = QtWidgets.QWidget()
        lay = QtWidgets.QVBoxLayout(plot_body)
        lay.addWidget(QtWidgets.QLabel("Main Plot"), 1)
        lay.addWidget(overview)
        specs = [
            CardSpec("controls", "Controls", QtWidgets.QLabel("Ctrl"), ("left", 0), scrollable=False),
            CardSpec("console", "Console", QtWidgets.QLabel("Log"), ("left", 1), min_height=196),
            CardSpec(
                "plot",
                "Plot",
                plot_body,
                ("right", 0),
                min_width=440,
                min_height=320,
                collapse_target=overview,
                collapse_target_name="plot overview",
            ),
        ]
        return specs, overview

    def test_two_three_and_four_card_slot_invariants(self) -> None:
        # 2-card (1+1): swap only, never empties a column
        ws2 = self._make_workspace([
            CardSpec("a", "Card A", QtWidgets.QLabel("A"), ("left", 0)),
            CardSpec("b", "Card B", QtWidgets.QLabel("B"), ("right", 0)),
        ])
        self.assertEqual(ws2.slots, {"left": ["a"], "right": ["b"]})
        targets = ws2.move_targets("a")
        self.assertEqual(targets, [(("right", 0, True), "Swap with Card B")])
        ws2.move_card("a", "right", 0, swap=False)
        self.assertEqual(ws2.slots, {"left": ["b"], "right": ["a"]})

        # 4-card (2+2): all moves are swaps
        ws4 = self._make_workspace([
            CardSpec("a", "A", QtWidgets.QLabel("A"), ("left", 0)),
            CardSpec("b", "B", QtWidgets.QLabel("B"), ("left", 1)),
            CardSpec("c", "C", QtWidgets.QLabel("C"), ("right", 0)),
            CardSpec("d", "D", QtWidgets.QLabel("D"), ("right", 1)),
        ])
        self.assertEqual(ws4.slots, {"left": ["a", "b"], "right": ["c", "d"]})
        self.assertTrue(all(swap for (_, _, swap), _ in ws4.move_targets("a")))
        ws4.move_card("a", "right", 1, swap=True)
        self.assertEqual(ws4.slots, {"left": ["d", "b"], "right": ["c", "a"]})

        # Reject invalid card counts
        with self.assertRaises(ValueError):
            CardWorkspace([CardSpec("only", "Only", QtWidgets.QLabel(), ("left", 0))])

    def test_swap_collapse_side_rail_and_layout_changed_signal(self) -> None:
        specs, overview = self._three_card_specs()
        ws = self._make_workspace(specs, side_rail_label="Controls")
        changes: list[int] = []
        ws.layoutChanged.connect(lambda: changes.append(1))

        # No drop shadow effects anywhere on cards or workspace
        self.assertIsNone(ws.graphicsEffect())
        for card in ws.cards.values():
            self.assertIsNone(card.graphicsEffect())

        # Move + swap
        ws.move_card("console", "right", 1)
        self.assertEqual(ws.slots, {"left": ["controls"], "right": ["plot", "console"]})
        self.assertEqual(len(changes), 1)

        # Collapse body card vs collapse_target card
        ws.toggle("console")
        self.assertTrue(ws.cards["console"].body.isHidden())
        self.assertEqual(ws.cards["console"].height(), HEADER)
        ws.toggle("plot")
        self.assertTrue(overview.isHidden())
        self.assertFalse(ws.cards["plot"].body.isHidden())
        self.assertEqual(ws.cards["plot"].header.toggle.toolTip(), "Expand plot overview")

        # Side rail collapse & Space/click expand
        ws.collapse_side(True)
        self.assertTrue(ws.rail.isVisible())
        self.assertEqual(ws.rail.width(), RAIL)
        self.assertFalse(ws.cards["controls"].isVisible())
        ws.rail.setFocus()
        QTest.keyClick(ws.rail, QtCore.Qt.Key.Key_Space)
        self.assertFalse(ws.side_collapsed)
        self.assertTrue(ws.cards["controls"].isVisible())

        # snapshot() -> restore() does NOT emit layoutChanged
        saved = ws.snapshot()
        before_restore = len(changes)
        ws.reset()
        self.assertEqual(len(changes), before_restore + 1)
        self.assertEqual(ws.slots, {"left": ["controls", "console"], "right": ["plot"]})

        before_restore = len(changes)
        self.assertTrue(ws.restore(saved))
        self.assertEqual(len(changes), before_restore)
        self.assertEqual(ws.snapshot(), saved)

        # Invalid restore returns False without mutating state
        self.assertFalse(ws.restore({"slots": {"left": ["bad"], "right": []}}))
        self.assertEqual(ws.snapshot(), saved)

    def test_divider_keyboard_shift_home_double_click_and_wheel_ignored(self) -> None:
        specs, _ = self._three_card_specs()
        ws = self._make_workspace(specs)
        divider = ws.dividers["columns"]
        divider.setFocus()
        initial = divider.value()

        # Arrow nudges by 16px
        QTest.keyClick(divider, QtCore.Qt.Key.Key_Right)
        self.assertEqual(divider.value(), initial + 16)

        # Shift+Arrow nudges by 40px
        QTest.keyClick(divider, QtCore.Qt.Key.Key_Right, QtCore.Qt.KeyboardModifier.ShiftModifier)
        self.assertEqual(divider.value(), initial + 56)

        # Wheel is ignored
        wheel = QtGui.QWheelEvent(
            QtCore.QPointF(divider.rect().center()),
            QtCore.QPointF(divider.mapToGlobal(divider.rect().center())),
            QtCore.QPoint(),
            QtCore.QPoint(0, 120),
            QtCore.Qt.MouseButton.NoButton,
            QtCore.Qt.KeyboardModifier.NoModifier,
            QtCore.Qt.ScrollPhase.NoScrollPhase,
            False,
        )
        QtWidgets.QApplication.sendEvent(divider, wheel)
        self.assertFalse(wheel.isAccepted())
        self.assertEqual(divider.value(), initial + 56)

        # Double-click resets to default split
        QTest.mouseDClick(divider, QtCore.Qt.MouseButton.LeftButton, pos=divider.rect().center())
        self.assertAlmostEqual(ws.splits["columns"], DEFAULT_SPLITS["columns"], places=2)
        self.assertEqual(divider.value(), initial)

        # Home resets to default split
        QTest.keyClick(divider, QtCore.Qt.Key.Key_Left, QtCore.Qt.KeyboardModifier.ShiftModifier)
        self.assertEqual(divider.value(), initial - 40)
        QTest.keyClick(divider, QtCore.Qt.Key.Key_Home)
        self.assertEqual(divider.value(), initial)

    def test_header_keyboard_move_menu_without_extra_header_button(self) -> None:
        specs, _ = self._three_card_specs()
        ws = self._make_workspace(specs)
        header = ws.cards["console"].header
        self.assertEqual(header.focusPolicy(), QtCore.Qt.FocusPolicy.StrongFocus)
        self.assertCountEqual(
            header.findChildren(QtWidgets.QAbstractButton),
            [header.side, header.toggle],
        )

        header.setFocus()
        QTest.keyClick(header, QtCore.Qt.Key.Key_Return)
        menu = header._move_menu
        self.assertIsNotNone(menu)
        assert menu is not None
        labels = [act.text() for act in menu.actions()]
        self.assertIn("Below Plot", labels)
        below = next(act for act in menu.actions() if act.text() == "Below Plot")
        below.trigger()
        menu.close()
        self.assertEqual(ws.slots, {"left": ["controls"], "right": ["plot", "console"]})

    def test_header_actions_non_draggable_and_non_collapsible_cards(self) -> None:
        extra_btn = QtWidgets.QPushButton("Clear")
        ws = self._make_workspace(
            [
                CardSpec(
                    "fixed",
                    "Fixed",
                    QtWidgets.QLabel("A"),
                    ("left", 0),
                    draggable=False,
                    collapsible=False,
                    header_actions=(extra_btn,),
                ),
                CardSpec("other", "Other", QtWidgets.QLabel("B"), ("right", 0)),
            ],
            collapsible_side=False,
        )
        card = ws.cards["fixed"]
        self.assertEqual(card.header.cursor().shape(), QtCore.Qt.CursorShape.ArrowCursor)
        self.assertTrue(card.header.toggle.isHidden())
        self.assertTrue(card.header.side.isHidden())
        self.assertTrue(card.header.isAncestorOf(extra_btn))
        ws.toggle("fixed")
        self.assertFalse(ws.collapsed["fixed"])
        ws.collapse_side(True)
        self.assertFalse(ws.side_collapsed)

    def test_dense_plot_200k_samples_meets_30fps_budget(self) -> None:
        plot = pg.PlotWidget()
        plot.useOpenGL(False)
        ws = self._make_workspace([
            CardSpec("ctrl", "Controls", QtWidgets.QLabel("Controls"), ("left", 0)),
            CardSpec("plot", "Signal", plot, ("right", 0), min_width=440, scrollable=False),
        ])
        ws.resize(1680, 940)
        self.app.processEvents()
        self.assertIsNone(plot.graphicsEffect())
        self.assertIsNone(ws.cards["plot"].graphicsEffect())

        renderer = DensePlot(plot)
        times = np.linspace(0.0, 10.0, 200_000, dtype=np.float64)
        volts = np.sin(times * 25.0) + 0.15 * np.cos(times * 130.0)
        renderer.set_series([(waveform_curve(plot), DenseSeries(times, volts))])
        renderer.fit()
        self.app.processEvents()

        frame_ms: list[float] = []
        for tick in range(60):
            start = tick * 0.05
            t0 = time.perf_counter()
            plot.setXRange(start, start + 2.5, padding=0.0)
            self.app.processEvents()
            frame_ms.append((time.perf_counter() - t0) * 1000.0)

        p95 = float(np.percentile(frame_ms, 95))
        self.assertLess(p95, 33.3, f"DensePlot 200k-sample p95 frame time {p95:.2f} ms exceeded 33.3 ms (30 fps)")


if __name__ == "__main__":
    unittest.main()
