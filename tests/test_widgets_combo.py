"""Opt-in combo sizing for short and dynamically refreshed lists."""
import unittest

from PySide6 import QtWidgets

import sys
from pathlib import Path

# Source checkout: the shared backend and sibling modules sit next to this repository.
sys.path[:0] = [str(p) for p in Path(__file__).resolve().parents[2:3]]

from rapidpy_common.widgets import ContentComboBox


class ContentComboTests(unittest.TestCase):
    def test_closed_width_includes_the_styled_arrow_and_padding(self):
        app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
        box = ContentComboBox()
        self.addCleanup(box.deleteLater)
        box.setStyleSheet("QComboBox { padding-right: 56px; }")
        box.addItem("COM6 - Currently unavailable")
        box.show()
        app.processEvents()
        box.resize(box.minimumWidth(), box.height())
        option = QtWidgets.QStyleOptionComboBox()
        box.initStyleOption(option)
        field = box.style().subControlRect(
            QtWidgets.QStyle.CC_ComboBox, option, QtWidgets.QStyle.SC_ComboBoxEditField, box
        )
        self.assertGreaterEqual(field.width(), box.fontMetrics().horizontalAdvance(box.currentText()))

    def test_refresh_shrinks_popup_and_updates_closed_width(self):
        app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
        box = ContentComboBox()
        self.addCleanup(box.deleteLater)
        self.addCleanup(box.close)
        box.addItems([str(i) for i in range(12)])
        box.show()
        app.processEvents()
        box.showPopup()
        app.processEvents()
        view = box.view()
        self.assertEqual(view.verticalScrollBar().maximum(), 0)
        full_height = view.viewport().height()
        box.hidePopup()
        box.clear()
        longest = "COM31 · USB serial adapter on the sample changer"
        box.addItems(["Disabled", longest])
        app.processEvents()
        self.assertGreaterEqual(box.width(), box.fontMetrics().horizontalAdvance(longest) + 32)
        box.showPopup()
        app.processEvents()
        self.assertLess(view.viewport().height(), full_height)
        self.assertEqual(view.verticalScrollBar().maximum(), 0)
        self.assertEqual(box.currentText(), "Disabled")
        box.hidePopup()
