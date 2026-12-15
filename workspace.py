"""Two-column slot workspace for RapidPy cards with hairline dividers and side rail.

Generalized from ``RapidPy/adwin_comms/adwin_comms/workspace.py``. Only resize
and explicit user actions place cards; live plots never receive drop-shadow
effects because card outlines are painted directly in ``CardWorkspace.paintEvent``.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
import math
from typing import Literal

from PySide6 import QtCore, QtGui, QtWidgets
from PySide6.QtCore import QRect, Qt

from .tokens import TOKENS

GAP = TOKENS.splitter_gutter  # 10
HEADER = TOKENS.card_header_height + 2  # 40 (38px header + 1px top/bottom border)
RAIL = TOKENS.side_rail_width  # 36
DEFAULT_SPLITS: dict[str, float] = {"columns": 0.41, "left": 0.64, "right": 0.64}


@dataclass(frozen=True)
class CardSpec:
    """Declarative specification for one card hosted in a ``CardWorkspace``."""

    key: str
    title: str
    body: QtWidgets.QWidget
    default_slot: tuple[Literal["left", "right"], int]
    min_width: int = 344
    min_height: int = 160
    scrollable: bool = True
    draggable: bool = True
    collapsible: bool = True
    collapse_target: QtWidgets.QWidget | None = None
    collapse_target_name: str = ""
    header_actions: Sequence[QtWidgets.QWidget] = ()


class HairlineDivider(QtWidgets.QSlider):
    """Native slider focus/accessibility with a quiet painted hairline track."""

    def __init__(self, workspace: CardWorkspace, name: str) -> None:
        self.across = name == "columns"
        super().__init__(Qt.Orientation.Horizontal if self.across else Qt.Orientation.Vertical, workspace)
        self.setAccessibleName("Left column width" if self.across else f"{name.title()} column top height")
        self.setToolTip("Drag or use arrow keys to resize (Shift+Arrow for larger steps). Home or double-click resets.")
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setCursor(Qt.CursorShape.SizeHorCursor if self.across else Qt.CursorShape.SizeVerCursor)
        self.setSingleStep(16)
        self.setInvertedAppearance(not self.across)
        self.name = name
        self.extent = 1
        self.origin = 0
        self.valueChanged.connect(self._changed)

    def position(self, extent: int, low: int, high: int, fraction: float) -> int:
        self.extent = max(1, extent)
        with QtCore.QSignalBlocker(self):
            self.setRange(low, max(low, extent - high))
            self.setValue(round(extent * fraction))
        return self.value()

    def _changed(self, value: int) -> None:
        parent = self.parentWidget()
        if isinstance(parent, CardWorkspace):
            parent.set_split(self.name, value / self.extent)

    def enterEvent(self, event: QtGui.QEnterEvent) -> None:  # type: ignore[override]
        self.update()

    def leaveEvent(self, event: QtCore.QEvent) -> None:  # type: ignore[override]
        self.update()

    def paintEvent(self, event: QtGui.QPaintEvent) -> None:  # type: ignore[override]
        painter = QtGui.QPainter(self)
        painter.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing)
        active = self.underMouse() or self.isSliderDown() or self.hasFocus()
        if active:
            painter.fillRect(self.rect(), QtGui.QColor(122, 2, 25, 24))
            thickness = 3
            color = QtGui.QColor(TOKENS.accent)
        else:
            thickness = 2
            color = QtGui.QColor(60, 34, 40, 40)
        inset = (GAP - thickness) // 2
        if self.across:
            track = QtCore.QRect(inset, 12, thickness, max(0, self.height() - 24))
        else:
            track = QtCore.QRect(12, inset, max(0, self.width() - 24), thickness)
        painter.fillRect(track, color)

    def _coordinate(self, event: QtGui.QMouseEvent) -> int:
        point = event.globalPosition().toPoint()
        return point.x() if self.across else point.y()

    def mousePressEvent(self, event: QtGui.QMouseEvent) -> None:  # type: ignore[override]
        if event.button() == Qt.MouseButton.LeftButton:
            self.origin = self._coordinate(event) - self.value()
            self.setSliderDown(True)
            self.update()

    def mouseMoveEvent(self, event: QtGui.QMouseEvent) -> None:  # type: ignore[override]
        if self.isSliderDown():
            self.setValue(self._coordinate(event) - self.origin)

    def mouseReleaseEvent(self, event: QtGui.QMouseEvent) -> None:  # type: ignore[override]
        self.setSliderDown(False)
        self.update()

    def mouseDoubleClickEvent(self, event: QtGui.QMouseEvent) -> None:  # type: ignore[override]
        if event.button() == Qt.MouseButton.LeftButton:
            self.setSliderDown(False)
            parent = self.parentWidget()
            if isinstance(parent, CardWorkspace):
                parent.set_split(self.name, parent.default_splits[self.name])

    def wheelEvent(self, event: QtGui.QWheelEvent) -> None:  # type: ignore[override]
        event.ignore()

    def keyPressEvent(self, event: QtGui.QKeyEvent) -> None:  # type: ignore[override]
        step = 40 if (event.modifiers() & Qt.KeyboardModifier.ShiftModifier) else self.singleStep()
        if event.key() == Qt.Key.Key_Home:
            parent = self.parentWidget()
            if isinstance(parent, CardWorkspace):
                parent.set_split(self.name, parent.default_splits[self.name])
        elif event.key() in (Qt.Key.Key_Left, Qt.Key.Key_Up):
            self.setValue(self.value() - step)
        elif event.key() in (Qt.Key.Key_Right, Qt.Key.Key_Down):
            self.setValue(self.value() + step)
        else:
            super().keyPressEvent(event)


class Chevron(QtWidgets.QToolButton):
    """Optically centered vector chevron button independent of font fallback."""

    _ANGLES = {"⌃": 0, "⌄": 180, "‹": -90, "›": 90}

    def __init__(self, symbol: str, action: str, parent: QtWidgets.QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("cardToggle")
        self.setFixedSize(TOKENS.control_compact, TOKENS.control_compact)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setText(symbol)
        self.setToolTip(action)
        self.setAccessibleName(action)

    def paintEvent(self, event: QtGui.QPaintEvent) -> None:  # type: ignore[override]
        painter = QtWidgets.QStylePainter(self)
        option = QtWidgets.QStyleOptionToolButton()
        self.initStyleOption(option)
        option.text = ""
        painter.drawComplexControl(QtWidgets.QStyle.ComplexControl.CC_ToolButton, option)
        painter.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing)
        painter.translate(self.width() / 2.0, self.height() / 2.0)
        painter.rotate(self._ANGLES.get(self.text(), 0))
        color = TOKENS.accent if (self.underMouse() or self.hasFocus()) else TOKENS.text_muted
        painter.setPen(QtGui.QPen(QtGui.QColor(color), 1.6, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
        painter.drawPolyline([QtCore.QPoint(-4, 2), QtCore.QPoint(0, -2), QtCore.QPoint(4, 2)])


class CardHeader(QtWidgets.QWidget):
    """38px card header with Braille grip, title, actions, collapse chevrons & Move menu."""

    def __init__(self, workspace: CardWorkspace, spec: CardSpec) -> None:
        super().__init__()
        self.workspace = workspace
        self.spec = spec
        self.key = spec.key
        self.press: QtCore.QPoint | None = None
        self.revealed_side = False
        self._move_menu: QtWidgets.QMenu | None = None

        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus if spec.draggable else Qt.FocusPolicy.NoFocus)
        self.setCursor(Qt.CursorShape.OpenHandCursor if spec.draggable else Qt.CursorShape.ArrowCursor)
        if spec.draggable:
            self.setToolTip("Drag to move or swap cards. Enter/Space opens move menu. Esc cancels.")
        self.setAccessibleName(f"{spec.title} header")
        self.setFixedHeight(HEADER - 2)

        row = QtWidgets.QHBoxLayout(self)
        row.setContentsMargins(14, 0, 9, 0)
        row.setSpacing(6)
        if spec.draggable:
            row.addSpacing(18)

        self.title_label = QtWidgets.QLabel(spec.title)
        self.title_label.setObjectName("panelTitle")
        self.title_label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        row.addWidget(self.title_label, 1)

        for action_widget in spec.header_actions:
            row.addWidget(action_widget)

        self.side = Chevron("‹", "Collapse left column")
        self.side.clicked.connect(lambda: workspace.collapse_side(True))
        row.addWidget(self.side)

        self.toggle = Chevron("⌃", "")
        self.toggle.clicked.connect(lambda: workspace.toggle(spec.key))
        row.addWidget(self.toggle)

    def paintEvent(self, event: QtGui.QPaintEvent) -> None:  # type: ignore[override]
        painter = QtGui.QPainter(self)
        painter.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing)
        if self.spec.draggable:
            painter.setPen(Qt.PenStyle.NoPen)
            dot_color = (
                QtGui.QColor(TOKENS.text_muted)
                if (self.underMouse() or self.hasFocus())
                else QtGui.QColor(75, 55, 60, 140)
            )
            painter.setBrush(dot_color)
            for x in (15, 20):
                for y in (-5, 0, 5):
                    painter.drawEllipse(QtCore.QPointF(x, self.height() / 2 + y), 1.35, 1.35)
        if self.hasFocus():
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.setPen(QtGui.QPen(QtGui.QColor(122, 2, 25, 217), 2))
            painter.drawRoundedRect(self.rect().adjusted(2, 2, -2, -2), 10, 10)
        parent = self.parentWidget()
        if parent is not None and hasattr(parent, "body") and not parent.body.isHidden():
            painter.fillRect(12, self.height() - 1, self.width() - 24, 1, QtGui.QColor(46, 27, 32, 33))

    def enterEvent(self, event: QtGui.QEnterEvent) -> None:  # type: ignore[override]
        self.update()

    def leaveEvent(self, event: QtCore.QEvent) -> None:  # type: ignore[override]
        self.update()

    def mousePressEvent(self, event: QtGui.QMouseEvent) -> None:  # type: ignore[override]
        if not self.spec.draggable:
            return
        if event.button() == Qt.MouseButton.LeftButton:
            self.press = event.globalPosition().toPoint()
            self.setFocus()
            self.setCursor(Qt.CursorShape.ClosedHandCursor)

    def mouseMoveEvent(self, event: QtGui.QMouseEvent) -> None:  # type: ignore[override]
        if self.press is None or not self.spec.draggable:
            return
        point = event.globalPosition().toPoint()
        if self.workspace.overlay.isHidden():
            if (point - self.press).manhattanLength() < QtWidgets.QApplication.startDragDistance():
                return
            self.revealed_side = self.workspace.side_collapsed
            if self.revealed_side:
                self.workspace.collapse_side(False)
            self.workspace.begin_drag(self.key)
        self.workspace.overlay.highlight(self.workspace.mapFromGlobal(point))

    def finish_drag(self, target: tuple[str, int, bool] | None = None) -> None:
        self.press = None
        if self.spec.draggable:
            self.setCursor(Qt.CursorShape.OpenHandCursor)
        self.workspace.overlay.hide()
        if target:
            self.workspace.move_card(self.key, *target)
        if self.revealed_side and (not target or target[0] != "left"):
            self.workspace.collapse_side(True)
        self.revealed_side = False

    def build_move_menu(self) -> QtWidgets.QMenu:
        menu = QtWidgets.QMenu(self)
        targets = self.workspace.move_targets(self.key, include_collapsed_left=True)
        for (side, row, swap), label in targets:
            action = menu.addAction(label)

            def _apply(_checked: bool = False, s: str = side, r: int = row, sw: bool = swap) -> None:
                if s == "left" and self.workspace.side_collapsed:
                    self.workspace.collapse_side(False)
                self.workspace.move_card(self.key, s, r, swap=sw)

            action.triggered.connect(_apply)
        return menu

    def open_move_menu(self, global_pos: QtCore.QPoint | None = None) -> QtWidgets.QMenu | None:
        if not self.spec.draggable:
            return None
        menu = self.build_move_menu()
        if not menu.actions():
            return None
        self._move_menu = menu
        pos = global_pos if global_pos is not None else self.mapToGlobal(QtCore.QPoint(14, self.height()))
        menu.popup(pos)
        return menu

    def contextMenuEvent(self, event: QtGui.QContextMenuEvent) -> None:  # type: ignore[override]
        if self.spec.draggable:
            self.open_move_menu(event.globalPos())
            event.accept()
        else:
            super().contextMenuEvent(event)

    def keyPressEvent(self, event: QtGui.QKeyEvent) -> None:  # type: ignore[override]
        if event.key() == Qt.Key.Key_Escape and self.press is not None:
            self.finish_drag()
        elif (
            self.spec.draggable
            and self.press is None
            and (
                event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_Space)
                or (event.key() == Qt.Key.Key_F10 and bool(event.modifiers() & Qt.KeyboardModifier.ShiftModifier))
            )
        ):
            self.open_move_menu()
        else:
            super().keyPressEvent(event)

    def focusOutEvent(self, event: QtGui.QFocusEvent) -> None:  # type: ignore[override]
        if self.press is not None:
            self.finish_drag()
        self.update()
        super().focusOutEvent(event)

    def mouseReleaseEvent(self, event: QtGui.QMouseEvent) -> None:  # type: ignore[override]
        if self.press is None or event.button() != Qt.MouseButton.LeftButton:
            return
        overlay = self.workspace.overlay
        pos = self.workspace.mapFromGlobal(event.globalPosition().toPoint())
        target = None if overlay.isHidden() else overlay.hit(pos)
        self.finish_drag(target)


class GlassCard(QtWidgets.QFrame):
    """Glass card container hosting a ``CardHeader`` and optional scroll body."""

    def __init__(self, workspace: CardWorkspace, spec: CardSpec) -> None:
        super().__init__(workspace)
        self.setObjectName("workspaceCard")
        self.setAccessibleName(spec.title)
        self.spec = spec
        self.header = CardHeader(workspace, spec)
        self.content = spec.body
        body: QtWidgets.QWidget = spec.body
        if spec.scrollable:
            scroll = QtWidgets.QScrollArea()
            scroll.setFrameShape(QtWidgets.QFrame.Shape.NoFrame)
            scroll.setWidgetResizable(True)
            scroll.setWidget(spec.body)
            body = scroll
        self.body = body
        layout = QtWidgets.QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        layout.addWidget(self.header)
        layout.addWidget(self.body, 1)


class SideRail(QtWidgets.QFrame):
    """36px collapsed left-column rail with expand chevron and rotated label."""

    def __init__(self, workspace: CardWorkspace, label: str = "Controls") -> None:
        super().__init__(workspace)
        self.workspace = workspace
        self.label_text = label
        self.setObjectName("workspaceCard")
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setToolTip(f"Expand {label} column")
        self.setAccessibleName(f"Expand {label} column")
        self.expand = Chevron("›", "Expand left column", parent=self)
        self.expand.move(5, 7)
        self.expand.clicked.connect(lambda: workspace.collapse_side(False))

    def paintEvent(self, event: QtGui.QPaintEvent) -> None:  # type: ignore[override]
        super().paintEvent(event)
        painter = QtGui.QPainter(self)
        painter.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing)
        painter.setRenderHint(QtGui.QPainter.RenderHint.TextAntialiasing)
        if self.hasFocus():
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.setPen(QtGui.QPen(QtGui.QColor(122, 2, 25, 217), 2))
            painter.drawRoundedRect(self.rect().adjusted(2, 2, -2, -2), TOKENS.radius_card - 2, TOKENS.radius_card - 2)
        if self.label_text and self.height() > 64:
            font = QtGui.QFont(self.font())
            font.setPixelSize(12)
            font.setWeight(QtGui.QFont.Weight.DemiBold)
            painter.setFont(font)
            painter.setPen(QtGui.QColor(TOKENS.text_muted))
            painter.save()
            available_h = self.height() - 48
            painter.translate(self.width() / 2.0, 44 + available_h / 2.0)
            painter.rotate(-90)
            text_rect = QtCore.QRectF(-available_h / 2.0, -self.width() / 2.0, available_h, self.width())
            painter.drawText(text_rect, Qt.AlignmentFlag.AlignCenter, self.label_text)
            painter.restore()

    def mousePressEvent(self, event: QtGui.QMouseEvent) -> None:  # type: ignore[override]
        if event.button() == Qt.MouseButton.LeftButton:
            self.workspace.collapse_side(False)
        else:
            super().mousePressEvent(event)

    def keyPressEvent(self, event: QtGui.QKeyEvent) -> None:  # type: ignore[override]
        if event.key() in (Qt.Key.Key_Space, Qt.Key.Key_Return, Qt.Key.Key_Enter):
            self.workspace.collapse_side(False)
        else:
            super().keyPressEvent(event)


class DropOverlay(QtWidgets.QWidget):
    """Translucent drop-zone overlay shown while dragging a card header."""

    def __init__(self, workspace: CardWorkspace) -> None:
        super().__init__(workspace)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.hide()
        self.targets: dict[tuple[str, int, bool], tuple[QRect, str]] = {}
        self.active: tuple[str, int, bool] | None = None

    def hit(self, pos: QtCore.QPoint) -> tuple[str, int, bool] | None:
        return next((key for key, (rect, _) in self.targets.items() if rect.contains(pos)), None)

    def highlight(self, pos: QtCore.QPoint) -> None:
        self.active = self.hit(pos)
        self.update()

    def paintEvent(self, event: QtGui.QPaintEvent) -> None:  # type: ignore[override]
        painter = QtGui.QPainter(self)
        painter.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing)
        painter.fillRect(self.rect(), QtGui.QColor(255, 251, 248, 125))
        font = self.font()
        font.setBold(True)
        painter.setFont(font)
        accent = QtGui.QColor(TOKENS.accent)
        for key, (rect, label) in self.targets.items():
            active = key == self.active
            fill = QtGui.QColor(accent)
            fill.setAlpha(55 if active else 31)
            painter.setPen(QtGui.QPen(accent, 3 if active else 1))
            painter.setBrush(fill)
            painter.drawRoundedRect(rect, 14, 14)
            badge = painter.fontMetrics().boundingRect(label).adjusted(-14, -6, 14, 6)
            badge.moveCenter(rect.center())
            painter.setBrush(accent if active else QtGui.QColor("#FFFBF8"))
            painter.drawRoundedRect(badge, 8, 8)
            painter.setPen(QtGui.QColor(TOKENS.accent_contrast) if active else accent)
            painter.drawText(badge, Qt.AlignmentFlag.AlignCenter, label)


class CardWorkspace(QtWidgets.QWidget):
    """Two columns of cards. Larger workspaces may opt into a third row."""

    layoutChanged = QtCore.Signal()

    def __init__(
        self,
        cards: Sequence[CardSpec],
        *,
        default_splits: dict[str, float] | None = None,
        max_per_col: int = 2,
        collapsible_side: bool = True,
        side_rail_label: str = "Controls",
        parent: QtWidgets.QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        if max_per_col not in (2, 3) or not (2 <= len(cards) <= 2 * max_per_col):
            raise ValueError(f"CardWorkspace supports 2 to {2 * max_per_col} cards, got {len(cards)}")
        self.max_per_col = max_per_col

        self.specs: dict[str, CardSpec] = {}
        raw_slots: dict[str, list[tuple[int, str]]] = {"left": [], "right": []}
        for spec in cards:
            if spec.key in self.specs:
                raise ValueError(f"Duplicate CardSpec key: {spec.key!r}")
            side, order = spec.default_slot
            if side not in ("left", "right"):
                raise ValueError(f"Invalid default_slot side {side!r} for card {spec.key!r}")
            self.specs[spec.key] = spec
            raw_slots[side].append((order, spec.key))

        self.default_slots: dict[str, list[str]] = {
            side: [key for _, key in sorted(entries, key=lambda item: item[0])]
            for side, entries in raw_slots.items()
        }
        if not all(1 <= len(column) <= max_per_col for column in self.default_slots.values()):
            raise ValueError(
                f"Default slots must have 1..{max_per_col} cards per column, got {self.default_slots!r}"
            )

        self.default_splits: dict[str, float] = DEFAULT_SPLITS.copy()
        if max_per_col == 3:
            self.default_splits.update(left_lower=.5, right_lower=.5)
        if default_splits is not None:
            self.default_splits.update(default_splits)
        self.collapsible_side = bool(collapsible_side)

        self.cards: dict[str, GlassCard] = {spec.key: GlassCard(self, spec) for spec in cards}
        self.dividers = {name: HairlineDivider(self, name) for name in self.default_splits}
        self.rail = SideRail(self, label=side_rail_label)
        self.expand = self.rail.expand
        self.overlay = DropOverlay(self)

        self.slots: dict[str, list[str]] = {}
        self.splits: dict[str, float] = {}
        self.collapsed: dict[str, bool] = {}
        self._hidden_cards: set[str] = set()
        self.side_collapsed: bool = False
        self.columns: dict[str, QRect] = {"left": QRect(), "right": QRect()}

        self._apply_defaults()

    def _default_state(self) -> dict:
        return {
            "slots": {k: v.copy() for k, v in self.default_slots.items()},
            "splits": self.default_splits.copy(),
            "collapsed": dict.fromkeys(self.specs, False),
            "side_collapsed": False,
        }

    def _apply_defaults(self) -> None:
        self.restore(self._default_state())

    def reset(self) -> None:
        self.restore(self._default_state())
        self.layoutChanged.emit()

    def valid_state(self, state: object) -> bool:
        if not isinstance(state, dict):
            return False
        slots = state.get("slots")
        splits = state.get("splits")
        collapsed = state.get("collapsed")
        return (
            isinstance(slots, dict)
            and set(slots.keys()) == {"left", "right"}
            and all(isinstance(column, list) and 1 <= len(column) <= self.max_per_col for column in slots.values())
            and all(isinstance(key, str) for column in slots.values() for key in column)
            and sorted(slots["left"] + slots["right"]) == sorted(self.specs)
            and isinstance(splits, dict)
            and splits.keys() == self.default_splits.keys()
            and all(type(value) in (float, int) and 0 < value < 1 for value in splits.values())
            and isinstance(collapsed, dict)
            and set(collapsed.keys()) == set(self.specs)
            and all(type(value) is bool for value in collapsed.values())
            and type(state.get("side_collapsed")) is bool
        )

    def restore(self, state: dict) -> bool:
        if not self.valid_state(state):
            return False
        for card in self.cards.values():
            if card.header.press is not None:
                card.header.finish_drag()
        self.slots = {k: list(v) for k, v in state["slots"].items()}
        self.splits = {k: float(v) for k, v in state["splits"].items()}
        self.collapsed = {
            k: bool(v) if self.specs[k].collapsible else False
            for k, v in state["collapsed"].items()
        }
        self.side_collapsed = bool(state["side_collapsed"]) if self.collapsible_side else False
        self._sync_cards()
        return True

    def snapshot(self) -> dict:
        return {
            "slots": {k: v.copy() for k, v in self.slots.items()},
            "splits": self.splits.copy(),
            "collapsed": self.collapsed.copy(),
            "side_collapsed": self.side_collapsed,
        }

    def collapse_side(self, collapsed: bool) -> None:
        target = bool(collapsed) if self.collapsible_side else False
        self.side_collapsed = target
        self._sync_cards()
        self.layoutChanged.emit()

    def toggle(self, key: str) -> None:
        if key not in self.specs or not self.specs[key].collapsible:
            return
        self.collapsed[key] = not self.collapsed[key]
        self._sync_cards()
        self.layoutChanged.emit()

    def set_card_visible(self, key: str, visible: bool) -> None:
        """Omit a card from placement without losing its slot or saved geometry."""
        if key not in self.cards:
            raise KeyError(key)
        if visible:
            self._hidden_cards.discard(key)
        else:
            self._hidden_cards.add(key)
        self._sync_cards()

    def _sync_cards(self) -> None:
        self.rail.setVisible(self.collapsible_side and self.side_collapsed)
        for key, card in self.cards.items():
            spec = self.specs[key]
            card.setVisible(key not in self._hidden_cards
                            and not (self.side_collapsed and key in self.slots["left"]))
            card.header.side.setVisible(self.collapsible_side and key == self.slots["left"][0])
            card.header.toggle.setVisible(spec.collapsible)
            collapsed = self.collapsed[key]
            target = spec.collapse_target if spec.collapse_target is not None else card.body
            target.setVisible(not collapsed)
            name = spec.collapse_target_name or spec.title
            button = card.header.toggle
            button.setText("⌄" if collapsed else "⌃")
            button.setToolTip(("Expand " if collapsed else "Collapse ") + name)
            button.setAccessibleName(button.toolTip())
            card.header.update()
        self._place()

    def set_split(self, name: str, fraction: float) -> None:
        if name not in self.dividers or not math.isfinite(fraction):
            return
        self.splits[name] = max(0.05, min(0.95, float(fraction)))
        self._place()
        self.layoutChanged.emit()

    def resizeEvent(self, event: QtGui.QResizeEvent) -> None:  # type: ignore[override]
        super().resizeEvent(event)
        self._place()

    def _place(self) -> None:
        width, height = self.width() - GAP, self.height()
        visible = {side: [k for k in keys if k not in self._hidden_cards]
                   for side, keys in self.slots.items()}
        split = self.dividers["columns"]
        split.setVisible(not self.side_collapsed and all(visible.values()))
        self.rail.setGeometry(0, 0, RAIL, height)
        left = RAIL
        if not visible["left"]:
            left = -GAP
        elif not visible["right"]:
            left = self.width()
        elif not self.side_collapsed:
            limits = [max(self.specs[k].min_width for k in visible[side]) for side in ("left", "right")]
            if sum(limits) + 48 > width:
                limits = [round(width * 0.44)] * 2
            left = split.position(width, *limits, self.splits["columns"])
            split.setGeometry(left, 0, GAP, height)
        self.columns = {
            "left": QRect(0, 0, left, height),
            "right": QRect(left + GAP, 0, width - left, height),
        }
        for side, rect in self.columns.items():
            keys = visible[side]
            handle = self.dividers[side]
            folded = [self.specs[k].collapse_target is None and self.collapsed[k] for k in keys]
            hidden = not keys or (self.side_collapsed and side == "left")
            if self.max_per_col == 3 and (hidden or len(keys) != 3):
                self.dividers[side + "_lower"].hide()
            if len(keys) == 3:
                handle.setVisible(not hidden and not folded[0] and not all(folded[1:]))
                self.dividers[side + "_lower"].setVisible(not hidden and not any(folded[1:]))
                if not hidden:
                    self._place_three(side, rect, keys, folded)
                continue
            adjustable = len(keys) == 2 and not any(folded) and not hidden
            handle.setVisible(adjustable)
            if hidden:
                continue
            available = height - GAP
            if adjustable:
                limits = [self.specs[k].min_height for k in keys]
                # Keep travel for the divider even on a small screen. Bodies
                # scroll when the preferred minima cannot both fit.
                if sum(limits) + 48 > available:
                    limits = [round(available * 0.40)] * 2
                top = handle.position(available, *limits, self.splits[side])
                handle.setGeometry(rect.x(), top, rect.width(), GAP)
            elif len(keys) == 1:
                top = height
            else:
                top = HEADER if folded[0] else available - HEADER
            self.cards[keys[0]].setGeometry(rect.x(), 0, rect.width(), HEADER if folded[0] else top)
            if len(keys) == 2:
                bottom = HEADER if folded[1] else available - top
                self.cards[keys[1]].setGeometry(rect.x(), top + GAP, rect.width(), bottom)
        self.update()

    def _place_three(self, side, rect, keys, folded):
        # The lower divider splits the space remaining after the first card.
        # A folded row takes just its header and leaves the others adjustable.
        available = rect.height() - 2 * GAP - HEADER * sum(folded)
        limits = [self.specs[k].min_height for k, closed in zip(keys, folded) if not closed]
        if limits and sum(limits) + 32 > available:
            limits = [max(HEADER, int(available * .85 / len(limits)))] * len(limits)
        y = 0
        for i, (key, closed) in enumerate(zip(keys, folded)):
            height = HEADER
            if not closed:
                low = limits.pop(0)
                height = available
                if limits:
                    name = side if i == 0 else side + "_lower"
                    handle = self.dividers[name]
                    height = handle.position(available, low, sum(limits), self.splits[name])
                    handle.setGeometry(rect.x(), y + height, rect.width(), GAP)
                available -= height
            self.cards[key].setGeometry(rect.x(), y, rect.width(), height)
            y += height + GAP

    def paintEvent(self, event: QtGui.QPaintEvent) -> None:  # type: ignore[override]
        # Shadow the outlines only. A QGraphicsEffect would rasterize live plots.
        painter = QtGui.QPainter(self)
        painter.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing)
        shadow_color = QtGui.QColor(*TOKENS.card_shadow_rgba)
        radius = TOKENS.radius_card
        for card in (*self.cards.values(), self.rail):
            if not card.isHidden():
                rect = card.geometry().translated(0, 2)
                for width in (10, 6, 3):
                    painter.setPen(QtGui.QPen(shadow_color, width))
                    painter.drawRoundedRect(rect, radius, radius)

    def move_card(self, key: str, side: str, row: int, swap: bool = False) -> None:
        source = next(column for column in self.slots.values() if key in column)
        dest = self.slots[side]
        if swap or (source is not dest and (len(dest) == self.max_per_col or len(source) == 1)):
            index = source.index(key)
            target_row = max(0, min(row, len(dest) - 1))
            source[index], dest[target_row] = dest[target_row], key
        else:
            source.remove(key)
            dest.insert(row, key)
        self._sync_cards()
        self.layoutChanged.emit()

    def move_targets(
        self,
        key: str,
        *,
        include_collapsed_left: bool = False,
    ) -> list[tuple[tuple[str, int, bool], str]]:
        """Return ordered ((side, row, swap), label) moves valid for *key*."""
        source = next(column for column in self.slots.values() if key in column)
        results: list[tuple[tuple[str, int, bool], str]] = []
        for side in ("left", "right"):
            if side == "left" and self.side_collapsed and not include_collapsed_left:
                continue
            keys = self.slots[side]
            rows = [(i, k) for i, k in enumerate(keys) if k not in self._hidden_cards]
            if not rows:
                continue
            insert = (key not in keys and len(set(source) - self._hidden_cards) > 1
                      and len(keys) < self.max_per_col)
            for row, other in rows:
                spec = self.specs[other]
                if insert:
                    results.append(((side, row, False), f"Above {spec.title}"))
                if other != key and spec.draggable:
                    results.append(((side, row, True), f"Swap with {spec.title}"))
            if insert:
                last, other = rows[-1]
                results.append(((side, last + 1, False), f"Below {self.specs[other].title}"))
        return results

    def begin_drag(self, key: str) -> None:
        overlay = self.overlay
        overlay.setGeometry(self.rect())
        overlay.targets.clear()
        targets = self.move_targets(key)
        for side, rect in self.columns.items():
            zones = [(move, label) for move, label in targets if move[0] == side]
            inserting = any(not move[2] for move, _ in zones)
            for i, (move, label) in enumerate(zones):
                if inserting:
                    # Alternate insertion and swap zones in a column with room.
                    target = QRect(rect)
                    target.setTop(i * rect.height() // len(zones))
                    target.setBottom((i + 1) * rect.height() // len(zones) - 1)
                else:
                    target = self.cards[self.slots[side][move[1]]].geometry()
                overlay.targets[move] = target.adjusted(4, 4, -4, -4), label
        overlay.show()
        overlay.raise_()
