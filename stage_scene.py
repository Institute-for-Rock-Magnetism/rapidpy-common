"""Shared engraved changer deck and cup selection signals."""
from __future__ import annotations

from PySide6 import QtCore, QtGui, QtWidgets

from rapidpy_common.glass import GLASS
from rapidpy_common.sample_tray import TRAY_CENTER_DROP_HOLE, TRAY_CUP_PITCH_IN, tray_logical_position

TRAY_CUP_DIAMETER_IN = 1.0
TRAY_CENTER_DROP_DIAMETER_IN = 1.12


def tray_logical_hole_positions(slot_min: int, slot_max: int) -> dict[int, QtCore.QPointF]:
    return {hole: QtCore.QPointF(*tray_logical_position(hole)) for hole in range(slot_min, slot_max + 1)}


def tray_logical_bounds(slot_min: int, slot_max: int) -> tuple[float, float, float, float]:
    positions = tray_logical_hole_positions(slot_min, slot_max)
    xs = [point.x() for point in positions.values()]
    ys = [point.y() for point in positions.values()]
    return min(xs), max(xs), min(ys), max(ys)


class StageScene(QtWidgets.QWidget):
    holeSelected = QtCore.Signal(int)
    holeActivated = QtCore.Signal(int)
    specialTargetSelected = QtCore.Signal(str)
    specialTargetActivated = QtCore.Signal(str)
    CENTER_DROP_HOLE = TRAY_CENTER_DROP_HOLE
    LOAD_TARGET = "load"
    CENTER_TARGET = "center"

    def __init__(self, slot_min: int, slot_max: int, parent: QtWidgets.QWidget | None = None) -> None:
        super().__init__(parent)
        self._slot_min = slot_min
        self._slot_max = slot_max
        self._target_hole = slot_min
        self._current_hole: int | None = None
        self._current_xy: tuple[int | None, int | None] = (None, None)
        self._calibrations: dict[int, tuple[int, int]] = {}
        self._hole_points: dict[int, QtCore.QPointF] = {}
        self._loading_position_active = False
        self._special_target: str | None = None
        self._logical_positions = tray_logical_hole_positions(slot_min, slot_max)
        self._min_x, self._max_x, self._min_y, self._max_y = tray_logical_bounds(slot_min, slot_max)
        self.setMinimumSize(360, 360)
        self.setMouseTracking(True)
        self.setAccessibleName("Sample changer 100-cup XY stage map")
        self.setSizePolicy(QtWidgets.QSizePolicy.Expanding, QtWidgets.QSizePolicy.Expanding)

    def hasHeightForWidth(self) -> bool:
        return True

    def heightForWidth(self, width: int) -> int:
        return width

    def sizeHint(self) -> QtCore.QSize:
        return QtCore.QSize(760, 760)

    def set_target_hole(self, hole: int | None) -> None:
        self._target_hole = hole
        self._special_target = None
        self.update()

    def set_current_hole(self, hole: int | None) -> None:
        self._current_hole = hole
        self.update()

    def set_calibrations(self, calibrations: dict[int, tuple[int, int]]) -> None:
        self._calibrations = dict(calibrations)
        self.update()

    def set_current_xy(self, x_pos: int | None, y_pos: int | None) -> None:
        self._current_xy = (x_pos, y_pos)
        self.update()

    def set_loading_position_active(self, active: bool) -> None:
        self._loading_position_active = active
        self.update()

    def set_special_target(self, target: str | None) -> None:
        self._special_target = target
        self.update()

    def _stage_rect(self) -> QtCore.QRectF:
        margin = 8.0
        side = max(120.0, min(self.width(), self.height()) - 2 * margin)
        return QtCore.QRectF((self.width() - side) * 0.5, (self.height() - side) * 0.5, side, side)

    def _layout_rect(self) -> tuple[QtCore.QRectF, float]:
        stage = self._stage_rect()
        usable = QtCore.QRectF(
            stage.left() + stage.width() * 0.06,
            stage.top() + stage.height() * 0.10,
            stage.width() * 0.88,
            stage.height() * 0.80,
        )
        width_units = self._max_x - self._min_x
        height_units = self._max_y - self._min_y
        scale = min(usable.width() / width_units, usable.height() / height_units)
        actual = QtCore.QRectF(0, 0, width_units * scale, height_units * scale)
        actual.moveCenter(usable.center())
        return actual, scale

    def _deck_rect(self) -> QtCore.QRectF:
        rect, scale = self._layout_rect()
        return rect.adjusted(-0.92 * scale, -0.92 * scale, 0.92 * scale, 0.92 * scale)

    def _cup_radius(self) -> float:
        _, scale = self._layout_rect()
        return scale * (TRAY_CUP_DIAMETER_IN / TRAY_CUP_PITCH_IN) * 0.5

    def _drop_radius(self) -> float:
        _, scale = self._layout_rect()
        return scale * (TRAY_CENTER_DROP_DIAMETER_IN / TRAY_CUP_PITCH_IN) * 0.5

    def _logical_to_scene(self, point: QtCore.QPointF) -> QtCore.QPointF:
        rect, scale = self._layout_rect()
        x = rect.left() + (point.x() - self._min_x) * scale
        y = rect.top() + (point.y() - self._min_y) * scale
        return QtCore.QPointF(x, y)

    def _hole_centers(self) -> dict[int, QtCore.QPointF]:
        if self._hole_points:
            return self._hole_points
        self._hole_points = {hole: self._logical_to_scene(point) for hole, point in self._logical_positions.items()}
        return self._hole_points

    def _drop_center(self) -> QtCore.QPointF:
        return self._hole_centers()[self.CENTER_DROP_HOLE]

    def _loading_cup_center(self) -> QtCore.QPointF:
        deck = self._deck_rect()
        stage = self._stage_rect()
        cup_radius = self._cup_radius()
        target = QtCore.QPointF(deck.left() - cup_radius * 1.35, deck.bottom() + cup_radius * 1.05)
        padding = cup_radius * 1.7
        clamped_x = min(max(target.x(), stage.left() + padding), stage.right() - padding)
        clamped_y = min(max(target.y(), stage.top() + padding), stage.bottom() - padding)
        return QtCore.QPointF(clamped_x, clamped_y)

    def _crosshair_color(self) -> QtGui.QColor:
        return QtGui.QColor(GLASS.maroon)

    def _cup_label_rect(self, point: QtCore.QPointF, radius: float) -> QtCore.QRectF:
        return QtCore.QRectF(point.x() - radius, point.y() - radius * 0.72, radius * 2, radius * 1.44)

    def resizeEvent(self, event: QtGui.QResizeEvent) -> None:
        self._hole_points.clear()
        super().resizeEvent(event)

    def _nearest_hole(self, pos: QtCore.QPointF) -> int:
        centers = self._hole_centers()
        best_hole = self._slot_min
        best_dist = float("inf")
        for hole, point in centers.items():
            dist = (point.x() - pos.x()) ** 2 + (point.y() - pos.y()) ** 2
            if dist < best_dist:
                best_dist = dist
                best_hole = hole
        return best_hole

    def _special_target_at(self, pos: QtCore.QPointF) -> str | None:
        cup_radius = self._cup_radius()
        load_center = self._loading_cup_center()
        if (load_center.x() - pos.x()) ** 2 + (load_center.y() - pos.y()) ** 2 <= (cup_radius * 1.2) ** 2:
            return self.LOAD_TARGET
        drop_center = self._drop_center()
        if (drop_center.x() - pos.x()) ** 2 + (drop_center.y() - pos.y()) ** 2 <= (self._drop_radius() * 1.24) ** 2:
            return self.CENTER_TARGET
        return None

    def _current_marker_point(self) -> QtCore.QPointF | None:
        x_pos, y_pos = self._current_xy
        if x_pos is None or y_pos is None:
            return None
        if self._current_hole is not None and self._current_hole in self._hole_centers():
            return self._hole_centers()[self._current_hole]
        if len(self._calibrations) < 2:
            return None
        points = self._hole_centers()
        calibrated_points = [(points[hole], xy) for hole, xy in self._calibrations.items() if hole in points]
        if len(calibrated_points) < 2:
            return None
        scene_xs = [point.x() for point, _ in calibrated_points]
        scene_ys = [point.y() for point, _ in calibrated_points]
        motor_xs = [xy[0] for _, xy in calibrated_points]
        motor_ys = [xy[1] for _, xy in calibrated_points]
        if max(motor_xs) == min(motor_xs) or max(motor_ys) == min(motor_ys):
            return None
        x_ratio = (x_pos - min(motor_xs)) / float(max(motor_xs) - min(motor_xs))
        y_ratio = (y_pos - min(motor_ys)) / float(max(motor_ys) - min(motor_ys))
        x_ratio = max(0.0, min(1.0, x_ratio))
        y_ratio = max(0.0, min(1.0, y_ratio))
        return QtCore.QPointF(
            min(scene_xs) + x_ratio * (max(scene_xs) - min(scene_xs)),
            min(scene_ys) + y_ratio * (max(scene_ys) - min(scene_ys)),
        )

    def mousePressEvent(self, event: QtGui.QMouseEvent) -> None:
        if event.button() != QtCore.Qt.LeftButton:
            return
        special_target = self._special_target_at(event.position())
        if special_target is not None:
            self.specialTargetSelected.emit(special_target)
            event.accept()
            return
        self.holeSelected.emit(self._nearest_hole(event.position()))

    def mouseDoubleClickEvent(self, event: QtGui.QMouseEvent) -> None:
        if event.button() != QtCore.Qt.LeftButton:
            return
        special_target = self._special_target_at(event.position())
        if special_target is not None:
            self.specialTargetSelected.emit(special_target)
            self.specialTargetActivated.emit(special_target)
            event.accept()
            return
        hole = self._nearest_hole(event.position())
        self.holeSelected.emit(hole)
        self.holeActivated.emit(hole)
        event.accept()

    def paintEvent(self, event: QtGui.QPaintEvent) -> None:
        del event
        with QtGui.QPainter(self) as painter:
            self._paint_scene(painter)

    def _paint_cup_label(self, painter, hole, point, radius, color) -> None:
        painter.setPen(color)
        label_radius = radius * (0.88 if hole == self.CENTER_DROP_HOLE else 0.84)
        painter.drawText(self._cup_label_rect(point, label_radius), QtCore.Qt.AlignCenter, str(hole))

    def _paint_scene(self, painter: QtGui.QPainter, scale: float = 1.0) -> None:
        """Scale the engraving, rings and marker together on small displays."""
        painter.setRenderHint(QtGui.QPainter.Antialiasing)
        centers = self._hole_centers()
        if scale != 1.0:
            painter.scale(scale, scale)
            centers = {hole: point / scale for hole, point in centers.items()}
        cup_radius = self._cup_radius() / scale
        drop_center = self._drop_center() / scale
        drop_radius = self._drop_radius() / scale
        # Draw subtle frosted acrylic tray silhouette framing the 100-cup array cleanly above LOAD.
        xs = [pt.x() for pt in centers.values()]
        ys = [pt.y() for pt in centers.values()]
        plate_rect = QtCore.QRectF(
            min(xs) - cup_radius * 1.42,
            min(ys) - cup_radius * 1.85,
            (max(xs) - min(xs)) + cup_radius * 2.84,
            (max(ys) - min(ys)) + cup_radius * 2.94,
        )
        deck_fill = QtGui.QLinearGradient(plate_rect.topLeft(), plate_rect.bottomRight())
        deck_fill.setColorAt(0.0, QtGui.QColor(255, 252, 248, 178))
        deck_fill.setColorAt(1.0, QtGui.QColor(239, 229, 221, 148))
        painter.setPen(QtGui.QPen(QtGui.QColor(122, 2, 25, 44), 1.25))
        painter.setBrush(deck_fill)
        painter.drawRoundedRect(plate_rect, 16.0, 16.0)
        painter.setPen(QtGui.QPen(QtGui.QColor(255, 255, 255, 165), 1.0))
        painter.setBrush(QtCore.Qt.NoBrush)
        painter.drawRoundedRect(plate_rect.adjusted(1.5, 1.5, -1.5, -1.5), 14.5, 14.5)

        font = painter.font()
        font.setPointSizeF(max(7.8, min(10.8, cup_radius * 0.56)))
        font.setWeight(QtGui.QFont.Weight.DemiBold)
        painter.setFont(font)
        for hole, point in centers.items():
            tick_rect = QtCore.QRectF(point.x() - cup_radius * 0.10, point.y() - cup_radius * 1.54, cup_radius * 0.20, cup_radius * 0.30)
            painter.setPen(QtCore.Qt.NoPen)
            painter.setBrush(QtGui.QColor("#3c2d31"))
            painter.drawRoundedRect(tick_rect, 1.5, 1.5)

            if hole == self.CENTER_DROP_HOLE:
                continue
            engraved = QtGui.QRadialGradient(point, cup_radius * 1.15)
            engraved.setColorAt(0.0, QtGui.QColor(252, 248, 244, 210))
            engraved.setColorAt(0.76, QtGui.QColor(225, 213, 204, 185))
            engraved.setColorAt(1.0, QtGui.QColor(178, 162, 152, 165))
            painter.setPen(QtGui.QPen(QtGui.QColor(255, 252, 249, 210), 1.05))
            painter.setBrush(engraved)
            painter.drawEllipse(point, cup_radius, cup_radius)

            inner = QtGui.QRadialGradient(point, cup_radius * 0.80)
            inner.setColorAt(0.0, QtGui.QColor(255, 255, 255, 65))
            inner.setColorAt(1.0, QtGui.QColor(120, 102, 94, 40))
            painter.setPen(QtGui.QPen(QtGui.QColor(255, 252, 248, 120), 0.75))
            painter.setBrush(inner)
            painter.drawEllipse(point, cup_radius * 0.80, cup_radius * 0.80)

            if hole in self._calibrations:
                painter.setPen(QtGui.QPen(QtGui.QColor(GLASS.teal), 1.9))
                painter.setBrush(QtCore.Qt.NoBrush)
                painter.drawEllipse(point, cup_radius + 2.6, cup_radius + 2.6)
            if self._special_target is None and hole == self._target_hole:
                painter.setPen(QtGui.QPen(QtGui.QColor(GLASS.gold), 4.2))
                painter.setBrush(QtCore.Qt.NoBrush)
                painter.drawEllipse(point, cup_radius + 5.8, cup_radius + 5.8)
                painter.setPen(QtGui.QPen(QtGui.QColor(GLASS.maroon), 2.1))
                painter.drawEllipse(point, cup_radius + 5.8, cup_radius + 5.8)
            if hole == self._current_hole:
                painter.setPen(QtGui.QPen(QtGui.QColor(GLASS.maroon), 2.5))
                painter.setBrush(QtCore.Qt.NoBrush)
                painter.drawEllipse(point, cup_radius + 9.2, cup_radius + 9.2)

            label_color = QtGui.QColor(GLASS.maroon_dark) if (self._special_target is None and hole == self._target_hole) else QtGui.QColor("#36282b")
            self._paint_cup_label(painter, hole, point, cup_radius, label_color)

        load_center = self._loading_cup_center() / scale
        load_font = QtGui.QFont(font)
        load_font.setPointSizeF(max(7.2, font.pointSizeF() - 0.8))
        load_font.setWeight(QtGui.QFont.Weight.Bold)
        # Enlarge the painted circle only. Keep the existing target and cup hit regions.
        metrics = QtGui.QFontMetricsF(load_font)
        load_radius = max(cup_radius * 1.12, metrics.horizontalAdvance("LOAD") / 2 + 4)
        load_outer = QtGui.QColor(GLASS.teal) if self._loading_position_active else QtGui.QColor(122, 2, 25, 115)
        load_fill = QtGui.QColor("#c6f6e6") if self._loading_position_active else QtGui.QColor(246, 239, 234, 235)
        painter.setPen(QtGui.QPen(load_outer, 2.1))
        painter.setBrush(load_fill)
        painter.drawEllipse(load_center, load_radius, load_radius)
        if self._special_target == self.LOAD_TARGET:
            painter.setPen(QtGui.QPen(QtGui.QColor(GLASS.gold), 4.0))
            painter.setBrush(QtCore.Qt.NoBrush)
            painter.drawEllipse(load_center, load_radius + 4, load_radius + 4)
            painter.setPen(QtGui.QPen(QtGui.QColor(GLASS.maroon), 2.0))
            painter.drawEllipse(load_center, load_radius + 4, load_radius + 4)
        elif self._loading_position_active:
            painter.setPen(QtGui.QPen(QtGui.QColor(GLASS.maroon), 2.2))
            painter.setBrush(QtCore.Qt.NoBrush)
            painter.drawEllipse(load_center, load_radius + 4, load_radius + 4)
        painter.setFont(load_font)
        painter.setPen(QtGui.QColor(GLASS.maroon_dark if not self._loading_position_active else "#115e59"))
        painter.drawText(self._cup_label_rect(load_center, load_radius), QtCore.Qt.AlignCenter, "LOAD")
        painter.setFont(font)

        drop_shadow = QtGui.QRadialGradient(drop_center, drop_radius * 1.26)
        drop_shadow.setColorAt(0.0, QtGui.QColor(76, 0, 16, 110))
        drop_shadow.setColorAt(0.65, QtGui.QColor(92, 48, 38, 65))
        drop_shadow.setColorAt(1.0, QtGui.QColor(92, 48, 38, 0))
        painter.setPen(QtCore.Qt.NoPen)
        painter.setBrush(drop_shadow)
        painter.drawEllipse(drop_center, drop_radius * 1.26, drop_radius * 1.26)

        drop_fill = QtGui.QRadialGradient(drop_center, drop_radius)
        drop_fill.setColorAt(0.0, QtGui.QColor("#69392c"))
        drop_fill.setColorAt(1.0, QtGui.QColor("#432119"))
        painter.setPen(QtGui.QPen(QtGui.QColor("#fff3dd"), 1.9))
        painter.setBrush(drop_fill)
        painter.drawEllipse(drop_center, drop_radius, drop_radius)
        painter.setPen(QtGui.QPen(QtGui.QColor(GLASS.gold), 1.35))
        painter.setBrush(QtCore.Qt.NoBrush)
        painter.drawEllipse(drop_center, drop_radius + 3.4, drop_radius + 3.4)
        drop_font = QtGui.QFont(font)
        drop_font.setWeight(QtGui.QFont.Weight.Bold)
        painter.setFont(drop_font)
        self._paint_cup_label(painter, self.CENTER_DROP_HOLE, drop_center, cup_radius, QtGui.QColor("#fff8e8"))
        painter.setFont(font)

        if (
            self._target_hole == self.CENTER_DROP_HOLE
            or self._current_hole == self.CENTER_DROP_HOLE
            or self._special_target == self.CENTER_TARGET
        ):
            is_target = self._special_target == self.CENTER_TARGET or self._target_hole == self.CENTER_DROP_HOLE
            if is_target:
                painter.setPen(QtGui.QPen(QtGui.QColor(GLASS.gold), 4.4))
                painter.drawEllipse(drop_center, drop_radius + 7.5, drop_radius + 7.5)
                painter.setPen(QtGui.QPen(QtGui.QColor(GLASS.maroon), 2.2))
                painter.drawEllipse(drop_center, drop_radius + 7.5, drop_radius + 7.5)
            else:
                painter.setPen(QtGui.QPen(self._crosshair_color(), 2.8))
                painter.drawEllipse(drop_center, drop_radius + 10.5, drop_radius + 10.5)

        marker = self._current_marker_point()
        if marker is not None:
            marker = marker / scale
            painter.setPen(QtGui.QPen(QtGui.QColor(GLASS.gold), 4.2))
            painter.drawLine(marker.x() - 16, marker.y(), marker.x() + 16, marker.y())
            painter.drawLine(marker.x(), marker.y() - 16, marker.x(), marker.y() + 16)
            painter.setPen(QtGui.QPen(self._crosshair_color(), 2.0))
            painter.setBrush(QtGui.QColor(GLASS.gold))
            painter.drawLine(marker.x() - 15, marker.y(), marker.x() + 15, marker.y())
            painter.drawLine(marker.x(), marker.y() - 15, marker.x(), marker.y() + 15)
            painter.drawEllipse(marker, 5.5, 5.5)
