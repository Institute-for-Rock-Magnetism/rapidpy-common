"""Shared RapidPy v2 UI components built on rapidpy_common design tokens."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Literal

from PySide6 import QtCore, QtGui, QtWidgets

from .tokens import TOKENS


class PathEdit(QtWidgets.QLineEdit):
    """Show the whole path between edits. Keep normal single-line editing on focus."""

    def __init__(self, text=""):
        super().__init__(text)
        self.textChanged.connect(self._fit_path)

    def _text_rect(self):
        option = QtWidgets.QStyleOptionFrame()
        self.initStyleOption(option)
        rect = self.style().subElementRect(QtWidgets.QStyle.SE_LineEditContents, option, self)
        return rect.adjusted(2, 0, -2, 0)

    def _fit_path(self):
        rect = self._text_rect()
        metrics = self.fontMetrics()
        lines = metrics.boundingRect(0, 0, max(1, rect.width()), 0,
                                     QtCore.Qt.TextWrapAnywhere, self.displayText())
        self.setMinimumHeight(self.sizeHint().height() + max(0, lines.height() - metrics.height()))

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._fit_path()

    def paintEvent(self, event):
        rect = self._text_rect()
        if self.hasFocus() or self.fontMetrics().horizontalAdvance(self.displayText()) <= rect.width():
            return super().paintEvent(event)
        option = QtWidgets.QStyleOptionFrame()
        self.initStyleOption(option)
        painter = QtWidgets.QStylePainter(self)
        painter.drawPrimitive(QtWidgets.QStyle.PE_PanelLineEdit, option)
        painter.setPen(self.palette().color(QtGui.QPalette.Text))
        painter.drawText(rect, QtCore.Qt.AlignVCenter | QtCore.Qt.TextWrapAnywhere, self.displayText())


class ContentComboBox(QtWidgets.QComboBox):
    """Size to the current choices, including lists repopulated after show."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setSizeAdjustPolicy(self.SizeAdjustPolicy.AdjustToContents)
        self.setMaxVisibleItems(max(12, self.maxVisibleItems()))
        self.setStyleSheet("QComboBox { min-width: 0px; }")
        model = self.model()
        for signal in (model.rowsInserted, model.rowsRemoved, model.dataChanged, model.modelReset):
            signal.connect(self._fit_width)

    def _fit_width(self):
        # A stylesheet minimum overrides minimumSizeHint in a crowded layout.
        metrics = self.fontMetrics()
        longest = max((metrics.horizontalAdvance(self.itemText(i)) for i in range(self.count())), default=0)
        option = QtWidgets.QStyleOptionComboBox()
        self.initStyleOption(option)
        field = self.style().subControlRect(
            QtWidgets.QStyle.CC_ComboBox, option, QtWidgets.QStyle.SC_ComboBoxEditField, self
        )
        self.setMinimumWidth(longest + max(46, self.width() - field.width() + 2))
        # The open list shows every choice in full, even where the box itself is narrow.
        self.view().setMinimumWidth(longest + 2 * self.view().frameWidth() + 32)

    def showEvent(self, event):
        super().showEvent(event)
        self._fit_width()

    def showPopup(self):
        # Qt's popup height calculation can omit stylesheet padding.
        view = self.view()
        height = 0
        if 0 < self.count() <= 12:
            view.ensurePolished()
            height = sum(view.sizeHintForRow(i) for i in range(self.count()))
            height += 2 * view.frameWidth()
        view.setMinimumHeight(height)
        super().showPopup()


class SegmentedControl(QtWidgets.QFrame):
    """Exclusive segmented button group with roving arrow-key navigation."""

    changed = QtCore.Signal(str)

    def __init__(
        self,
        options: Sequence[tuple[str, str]],
        *,
        value: str | None = None,
        compact: bool = False,
        parent: QtWidgets.QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        if not options:
            raise ValueError("SegmentedControl requires at least one option")
        self.setObjectName("segmentedControl")
        self.setProperty("compact", "true" if compact else "false")
        self.setAccessibleName("Mode selector")

        layout = QtWidgets.QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        self._group = QtWidgets.QButtonGroup(self)
        self._group.setExclusive(True)
        self._keys: list[str] = []
        self._buttons: dict[str, QtWidgets.QPushButton] = {}
        self._current: str = ""

        count = len(options)
        for index, (key, label) in enumerate(options):
            if key in self._buttons:
                raise ValueError(f"Duplicate SegmentedControl option key: {key!r}")
            btn = QtWidgets.QPushButton(label, self)
            btn.setObjectName("segmentBtn")
            btn.setCheckable(True)
            btn.setAccessibleName(label)
            btn.setCursor(QtCore.Qt.CursorShape.PointingHandCursor)
            if count == 1:
                pos = "only"
            elif index == 0:
                pos = "first"
            elif index == count - 1:
                pos = "last"
            else:
                pos = "middle"
            btn.setProperty("pos", pos)
            btn.setProperty("compact", "true" if compact else "false")
            btn.installEventFilter(self)
            layout.addWidget(btn)
            self._group.addButton(btn, index)
            self._keys.append(key)
            self._buttons[key] = btn

        self._group.idClicked.connect(self._on_id_clicked)

        initial = value if value is not None else self._keys[0]
        if initial not in self._buttons:
            raise KeyError(f"Unknown SegmentedControl value: {initial!r}")
        self._current = initial
        self._buttons[initial].setChecked(True)
        self._sync_cursors()

    def _sync_cursors(self) -> None:
        for btn in self._buttons.values():
            cursor = (
                QtCore.Qt.CursorShape.PointingHandCursor
                if btn.isEnabled() and self.isEnabled()
                else QtCore.Qt.CursorShape.ArrowCursor
            )
            btn.setCursor(cursor)

    def changeEvent(self, event: QtCore.QEvent) -> None:  # type: ignore[override]
        super().changeEvent(event)
        if event.type() == QtCore.QEvent.Type.EnabledChange:
            self._sync_cursors()

    def _on_id_clicked(self, index: int) -> None:
        if 0 <= index < len(self._keys):
            key = self._keys[index]
            if key != self._current:
                self._current = key
                self.changed.emit(key)

    def value(self) -> str:
        return self._current

    def set_value(self, key: str) -> None:
        if key not in self._buttons:
            raise KeyError(f"Unknown SegmentedControl value: {key!r}")
        changed = key != self._current
        self._current = key
        with QtCore.QSignalBlocker(self._group):
            self._buttons[key].setChecked(True)
        if changed:
            self.changed.emit(key)

    def eventFilter(self, watched: QtCore.QObject, event: QtCore.QEvent) -> bool:  # type: ignore[override]
        if event.type() == QtCore.QEvent.Type.KeyPress and isinstance(watched, QtWidgets.QPushButton):
            key_event = event
            assert isinstance(key_event, QtGui.QKeyEvent)
            code = key_event.key()
            if code in (
                QtCore.Qt.Key.Key_Left,
                QtCore.Qt.Key.Key_Right,
                QtCore.Qt.Key.Key_Home,
                QtCore.Qt.Key.Key_End,
            ):
                enabled_keys = [k for k in self._keys if self._buttons[k].isEnabled()]
                if not enabled_keys:
                    return False
                try:
                    cur_key = next(k for k, b in self._buttons.items() if b is watched)
                    pos = enabled_keys.index(cur_key)
                except (StopIteration, ValueError):
                    pos = 0
                if code == QtCore.Qt.Key.Key_Left:
                    nxt = enabled_keys[(pos - 1) % len(enabled_keys)]
                elif code == QtCore.Qt.Key.Key_Right:
                    nxt = enabled_keys[(pos + 1) % len(enabled_keys)]
                elif code == QtCore.Qt.Key.Key_Home:
                    nxt = enabled_keys[0]
                else:
                    nxt = enabled_keys[-1]
                self.set_value(nxt)
                self._buttons[nxt].setFocus()
                return True
        return super().eventFilter(watched, event)


class SideTabRail(QtWidgets.QWidget):
    """Vertical side-tab list paired with a stacked widget of scrollable pages."""

    currentChanged = QtCore.Signal(str)

    def __init__(
        self,
        pages: Sequence[tuple[str, str, QtWidgets.QWidget] | tuple[str, str, str, QtWidgets.QWidget]],
        *,
        rail_width: int = 108,
        parent: QtWidgets.QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        if not pages:
            raise ValueError("SideTabRail requires at least one page")

        self.setObjectName("sideTabRail")
        layout = QtWidgets.QHBoxLayout(self)
        layout.setContentsMargins(10, 10, 10, 10)
        layout.setSpacing(8)

        self.nav = QtWidgets.QListWidget(self)
        self.nav.setObjectName("sideTabs")
        self.nav.setAccessibleName("Control sections")
        self.nav.setFixedWidth(rail_width)
        self.nav.setHorizontalScrollBarPolicy(QtCore.Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.nav.setSizePolicy(QtWidgets.QSizePolicy.Policy.Fixed, QtWidgets.QSizePolicy.Policy.Expanding)

        self.stack = QtWidgets.QStackedWidget(self)
        self.stack.setObjectName("sideTabPages")

        self._keys: list[str] = []
        self.pages: dict[str, QtWidgets.QScrollArea] = {}

        for entry in pages:
            if len(entry) == 3:
                key, title, widget = entry
                tooltip = ""
            elif len(entry) == 4:
                key, title, tooltip, widget = entry
            else:
                raise ValueError(f"Expected 3-tuple or 4-tuple for SideTabRail page, got length {len(entry)}")
            if key in self.pages:
                raise ValueError(f"Duplicate SideTabRail key: {key!r}")

            item = QtWidgets.QListWidgetItem(title)
            item.setData(QtCore.Qt.ItemDataRole.UserRole, key)
            if tooltip:
                item.setToolTip(tooltip)
            item.setSizeHint(QtCore.QSize(max(40, rail_width - 10), 36))
            self.nav.addItem(item)

            scroll = QtWidgets.QScrollArea()
            scroll.setObjectName("panelScroll")
            scroll.setWidgetResizable(True)
            scroll.setFrameShape(QtWidgets.QFrame.Shape.NoFrame)
            scroll.setAccessibleName(f"{title} controls")
            scroll.setWidget(widget)
            self.stack.addWidget(scroll)
            self.pages[key] = scroll
            self._keys.append(key)

        self.nav.currentRowChanged.connect(self._on_row_changed)
        self.nav.setCurrentRow(0)

        layout.addWidget(self.nav)
        layout.addWidget(self.stack, 1)

    def _on_row_changed(self, row: int) -> None:
        if 0 <= row < len(self._keys):
            self.stack.setCurrentIndex(row)
            self.currentChanged.emit(self._keys[row])

    def current_key(self) -> str:
        row = self.nav.currentRow()
        if 0 <= row < len(self._keys):
            return self._keys[row]
        return self._keys[0]

    def set_current_key(self, key: str) -> None:
        if key not in self.pages:
            raise KeyError(f"Unknown SideTabRail key: {key!r}")
        self.nav.setCurrentRow(self._keys.index(key))


_BANNER_LEVELS = ("info", "warning", "danger")


class GlassBanner(QtWidgets.QFrame):
    """Semantic inline banner. Only ``info`` banners may be dismissed."""

    dismissed = QtCore.Signal()

    def __init__(
        self,
        level: Literal["info", "warning", "danger"] = "info",
        text: str = "",
        *,
        dismissible: bool = False,
        parent: QtWidgets.QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        normalized = level if level in _BANNER_LEVELS else "info"
        self.level = normalized
        self.setObjectName("glassBanner")
        self.setProperty("level", normalized)
        self.setMinimumHeight(36)

        layout = QtWidgets.QHBoxLayout(self)
        layout.setContentsMargins(12, 6, 10, 6)
        layout.setSpacing(10)

        self.label = QtWidgets.QLabel(text, self)
        self.label.setTextFormat(QtCore.Qt.TextFormat.PlainText)
        self.label.setWordWrap(True)
        layout.addWidget(self.label, 1)

        self._actions_layout = QtWidgets.QHBoxLayout()
        self._actions_layout.setContentsMargins(0, 0, 0, 0)
        self._actions_layout.setSpacing(6)
        layout.addLayout(self._actions_layout)

        # Safety rule: warning and danger banners can never be dismissed.
        self.dismiss_button: QtWidgets.QToolButton | None = None
        if dismissible and normalized == "info":
            btn = QtWidgets.QToolButton(self)
            btn.setObjectName("iconBtn")
            btn.setText("✕")
            btn.setFixedSize(26, 26)
            btn.setCursor(QtCore.Qt.CursorShape.PointingHandCursor)
            btn.setToolTip("Dismiss")
            btn.setAccessibleName("Dismiss banner")
            btn.clicked.connect(self._dismiss)
            layout.addWidget(btn)
            self.dismiss_button = btn

    def _dismiss(self) -> None:
        self.hide()
        self.dismissed.emit()

    def set_text(self, text: str) -> None:
        self.label.setText(text)

    def add_action(self, button: QtWidgets.QAbstractButton) -> None:
        self._actions_layout.addWidget(button)


class KpiPill(QtWidgets.QFrame):
    """Compact key/value telemetry readout cell with tabular/monospace value."""

    def __init__(self, label: str, initial: str = "—", parent: QtWidgets.QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("telemetryCell")
        layout = QtWidgets.QVBoxLayout(self)
        layout.setContentsMargins(9, 3, 9, 3)
        layout.setSpacing(0)

        self.key_label = QtWidgets.QLabel(label.upper(), self)
        self.key_label.setObjectName("telemetryKey")
        layout.addWidget(self.key_label)

        self.value_label = QtWidgets.QLabel(initial, self)
        self.value_label.setObjectName("telemetryValue")
        layout.addWidget(self.value_label)

    def set_value(self, text: str) -> None:
        self.value_label.setText(text)


class TelemetryStrip(QtWidgets.QFrame):
    """Pinned top telemetry and hardware safety action bar (zero drop shadow)."""

    def __init__(self, parent: QtWidgets.QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("telemetryStrip")
        self.setMinimumHeight(TOKENS.telemetry_min_height)

        layout = QtWidgets.QHBoxLayout(self)
        layout.setContentsMargins(10, 5, 10, 5)
        layout.setSpacing(8)

        self._cells_layout = QtWidgets.QHBoxLayout()
        self._cells_layout.setContentsMargins(0, 0, 0, 0)
        self._cells_layout.setSpacing(8)
        layout.addLayout(self._cells_layout)

        layout.addStretch(1)

        self._actions_layout = QtWidgets.QHBoxLayout()
        self._actions_layout.setContentsMargins(0, 0, 0, 0)
        self._actions_layout.setSpacing(8)
        layout.addLayout(self._actions_layout)

        self.kpis: dict[str, KpiPill] = {}

    def add_kpi(self, key: str, label: str, initial: str = "—") -> KpiPill:
        pill = KpiPill(label, initial, parent=self)
        self.kpis[key] = pill
        self._cells_layout.addWidget(pill)
        return pill

    def add_widget(self, label: str, widget: QtWidgets.QWidget) -> QtWidgets.QFrame:
        cell = QtWidgets.QFrame(self)
        cell.setObjectName("telemetryCell")
        cl = QtWidgets.QVBoxLayout(cell)
        cl.setContentsMargins(9, 3, 9, 3)
        cl.setSpacing(0)
        key_lbl = QtWidgets.QLabel(label.upper(), cell)
        key_lbl.setObjectName("telemetryKey")
        cl.addWidget(key_lbl)
        cl.addWidget(widget)
        self._cells_layout.addWidget(cell)
        return cell

    def add_safety_action(self, button: QtWidgets.QAbstractButton) -> None:
        self._actions_layout.addWidget(button)


class ConsolePanel(QtWidgets.QWidget):
    """Bounded warm-espresso log console with semantic line colouring and controls."""

    _LEVEL_COLORS = {
        "info": TOKENS.console_fg,
        "dim": TOKENS.console_dim,
        "ok": TOKENS.console_ok,
        "warn": TOKENS.console_warn,
        "warning": TOKENS.console_warn,
        "error": TOKENS.console_err,
        "err": TOKENS.console_err,
    }

    def __init__(
        self,
        *,
        max_blocks: int = 2000,
        show_footer: bool = False,
        parent: QtWidgets.QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        clamped = max(1, min(int(max_blocks), 5000))

        layout = QtWidgets.QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(5)

        self.edit = QtWidgets.QPlainTextEdit(self)
        self.edit.setObjectName("console")
        self.edit.setReadOnly(True)
        self.edit.setUndoRedoEnabled(False)
        self.edit.setTabChangesFocus(True)
        self.edit.setMaximumBlockCount(clamped)
        self.edit.setSizePolicy(
            QtWidgets.QSizePolicy.Policy.Expanding,
            QtWidgets.QSizePolicy.Policy.Expanding,
        )
        layout.addWidget(self.edit, 1)

        self.copy_button = QtWidgets.QPushButton("Copy")
        self.copy_button.setObjectName("compactBtn")
        self.copy_button.setAccessibleName("Copy console log")
        self.copy_button.clicked.connect(self._copy_to_clipboard)

        self.clear_button = QtWidgets.QPushButton("Clear")
        self.clear_button.setObjectName("compactBtn")
        self.clear_button.setAccessibleName("Clear console log")
        self.clear_button.clicked.connect(self.clear)

        self.autoscroll_button = QtWidgets.QPushButton("Auto-scroll")
        self.autoscroll_button.setObjectName("compactBtn")
        self.autoscroll_button.setCheckable(True)
        self.autoscroll_button.setChecked(True)
        self.autoscroll_button.setAccessibleName("Toggle console auto-scroll")

        self.footer_layout: QtWidgets.QHBoxLayout | None = None
        if show_footer:
            footer = QtWidgets.QHBoxLayout()
            footer.setContentsMargins(0, 0, 0, 0)
            footer.setSpacing(6)
            footer.addStretch(1)
            for btn in self.header_actions():
                footer.addWidget(btn)
            layout.addLayout(footer)
            self.footer_layout = footer

    def _copy_to_clipboard(self) -> None:
        clipboard = QtWidgets.QApplication.clipboard()
        if clipboard is None:
            return
        cursor = self.edit.textCursor()
        text = cursor.selectedText() if cursor.hasSelection() else self.edit.toPlainText()
        clipboard.setText(text)

    def header_actions(self) -> tuple[QtWidgets.QWidget, ...]:
        return (self.copy_button, self.clear_button, self.autoscroll_button)

    def append_line(self, text: str, level: str = "info") -> None:
        color = self._LEVEL_COLORS.get(level, TOKENS.console_fg)
        fmt = QtGui.QTextCharFormat()
        fmt.setForeground(QtGui.QBrush(QtGui.QColor(color)))

        cursor = self.edit.textCursor()
        cursor.movePosition(QtGui.QTextCursor.MoveOperation.End)
        if self.edit.document().characterCount() > 1 or bool(self.edit.toPlainText()):
            cursor.insertBlock()
        cursor.setCharFormat(fmt)
        cursor.insertText(text)

        if self.autoscroll_button.isChecked():
            bar = self.edit.verticalScrollBar()
            if bar is not None:
                bar.setValue(bar.maximum())

    def clear(self) -> None:
        self.edit.clear()


class PlotReadoutRow(QtWidgets.QWidget):
    """Fixed-height hover readout row that never emits LayoutRequest on text changes."""

    def __init__(
        self,
        initial: str = "",
        *,
        height: int = 18,
        parent: QtWidgets.QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.label = QtWidgets.QLabel(initial, self)
        self.label.setObjectName("hint")
        self.setFixedHeight(height)

    def resizeEvent(self, event: QtGui.QResizeEvent) -> None:  # type: ignore[override]
        super().resizeEvent(event)
        self.label.setGeometry(self.rect())

    def set_text(self, text: str) -> None:
        self.label.setText(text)
