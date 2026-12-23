"""Pixel-bounded waveform drawing with a reusable NumPy min/max pyramid."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor

import numpy as np
from .plots import pg
from PySide6 import QtCore, QtWidgets


WAVEFORM_HINT = (
    "Wheel: zoom time · Ctrl+wheel or wheel on the V axis: zoom voltage · "
    "Drag: pan · Right-drag/Shift-drag: box zoom · Double-click/Home: reset"
)

_BLOCK = 4
_MIN_Y_SPAN = 0.001
_PREPARE = ThreadPoolExecutor(max_workers=1, thread_name_prefix="dense-plot")


def nearest_sample(times, time: float) -> int | None:
    """Find the closest sample in a sorted array, breaking ties toward the left."""
    right = int(np.searchsorted(times, time))
    if right == 0:
        return 0 if len(times) else None
    if right == len(times) or time - times[right - 1] <= times[right] - time:
        return right - 1
    return right


class DenseSeries:
    """Precompute the sample indices of both extrema in each aligned block.

    Keep the original sample times, including for the envelope vertices. The
    time array must be nondecreasing. Callers replace the arrays for new data.
    """

    def __init__(self, times, values):
        self.times = np.asarray(times, dtype=float)
        self.values = np.asarray(values, dtype=float)
        if self.times.ndim != 1 or self.times.shape != self.values.shape:
            raise ValueError("Waveform time and values must be equal-length vectors")
        self.finite = bool(np.isfinite(self.values).all())
        self._levels = []
        lower = upper = self.values
        if not self.finite:
            invalid = ~np.isfinite(self.values)
            lower = np.where(invalid, np.inf, self.values)
            upper = np.where(invalid, -np.inf, self.values)
        lower_indices = upper_indices = None
        blocks = len(self.values) // _BLOCK
        while blocks:
            end = blocks * _BLOCK
            offsets = np.arange(0, end, _BLOCK, dtype=np.intp)
            low = offsets + lower[:end].reshape(-1, _BLOCK).argmin(axis=1)
            high = offsets + upper[:end].reshape(-1, _BLOCK).argmax(axis=1)
            lower, upper = lower[low], upper[high]
            if lower_indices is not None:
                low, high = lower_indices[low], upper_indices[high]
            level = np.stack((low, high))
            self._levels.append(level)
            lower_indices, upper_indices = level
            blocks //= _BLOCK

    @property
    def bounds(self) -> tuple[float, float]:
        return float(self.times[0]), float(self.times[-1])

    def extrema(self, start: int, stop: int) -> np.ndarray:
        """Return exact min/max indices for a nonempty interval in log time."""
        candidates = []
        level = 0
        while start < stop:
            first = (start + _BLOCK - 1) // _BLOCK
            last = stop // _BLOCK
            left_end = min(stop, first * _BLOCK)
            right_start = max(left_end, last * _BLOCK)
            for lo, hi in ((start, left_end), (right_start, stop)):
                if lo < hi:
                    if level:
                        candidates.append(self._levels[level - 1][:, lo:hi].ravel())
                    else:
                        candidates.append(np.arange(lo, hi, dtype=np.intp))
            start, stop = first, last
            level += 1
        indices = np.concatenate(candidates)
        values = self.values[indices]
        if not self.finite:
            valid = np.isfinite(values)
            if not valid.any():
                return indices[:1].repeat(2)
            indices, values = indices[valid], values[valid]
        # Preserve the first sample when multiple samples share an extreme.
        return np.array((indices[values == values.min()].min(),
                         indices[values == values.max()].min()), dtype=np.intp)

    def visible(self, low: float, high: float, budget: int) -> tuple[np.ndarray, np.ndarray]:
        """Return at most budget vertices covering the requested time interval."""
        budget = max(8, budget)
        start = int(self.times.searchsorted(low, side="left"))
        stop = int(self.times.searchsorted(high, side="right"))
        if stop - start <= budget - 2:
            section = slice(max(0, start - 1), min(len(self.times), stop + 1))
            return self.times[section], self.values[section]

        stride = _BLOCK
        level = 0
        # Allow two vertices per partial edge block and two endpoint samples.
        while 2 * ((stop - start) // stride) + 6 > budget:
            level += 1
            stride *= _BLOCK
        first = (start + stride - 1) // stride
        last = stop // stride
        if first >= last:
            indices = np.sort(np.r_[start, self.extrema(start, stop), stop - 1])
        else:
            blocks = self._levels[level][:, first:last]
            empty = np.empty(0, dtype=np.intp)
            left = np.sort(self.extrema(start, first * stride)) if start < first * stride else empty
            right = np.sort(self.extrema(last * stride, stop)) if last * stride < stop else empty
            interior = np.column_stack((blocks.min(axis=0), blocks.max(axis=0))).ravel()
            indices = np.concatenate(([start], left, interior, right, [stop - 1]))
        return self.times[indices], self.values[indices]


def waveform_curve(plot: pg.PlotWidget, **options) -> pg.PlotDataItem:
    """Create a curve for bounded peak data. The pyramid owns the decimation."""
    curve = plot.plot(antialias=False, connect="all", skipFiniteCheck=True, **options)
    curve.setClipToView(True)
    curve.setDownsampling(auto=False, method="peak")
    curve.setDynamicRangeLimit(None)
    return curve


def _prepare_capture(times, values, time_scale):
    times = np.asarray(times, dtype=float)
    if time_scale != 1:
        times = times * time_scale
    return tuple(DenseSeries(times, trace) for trace in values)


class DensePlot(QtCore.QObject):
    """Update waveform curves on the GUI thread, once per batch of view changes."""

    loaded = QtCore.Signal()
    failed = QtCore.Signal(str)

    def __init__(self, plot: pg.PlotWidget, *, auto_y: bool = True, reset=None):
        super().__init__(plot)
        self._plot = plot
        self.view = plot.getViewBox()
        self.auto_y = auto_y
        self._reset = reset if reset is not None else self.fit
        self._drag = None
        self._sampled_view = None
        self._visible_y_bounds = None
        self._x_limits = None
        self._x_zoom_limits = None
        self.series: dict[pg.PlotDataItem, DenseSeries] = {}
        self._pending = None
        self._load_timer = QtCore.QTimer(self, interval=8)
        self._load_timer.timeout.connect(self._finish_load)
        self._redraw_timer = QtCore.QTimer(self, singleShot=True)
        self._redraw_timer.timeout.connect(self.redraw)
        self.view.sigXRangeChanged.connect(self._schedule)
        self.view.disableAutoRange()
        self.view.setLimits(minYRange=_MIN_Y_SPAN)
        plot.getPlotItem().setMenuEnabled(False)
        plot.getPlotItem().hideButtons()
        plot.setFocusPolicy(QtCore.Qt.FocusPolicy.StrongFocus)
        plot.installEventFilter(self)
        plot.viewport().installEventFilter(self)

    def load_capture(self, times, traces, *, time_scale=1.0):
        """Prepare a shared time axis and (curve, values) pairs in the background."""
        self.clear()
        if len(times):
            curves, values = zip(*traces)
            self._pending = (_PREPARE.submit(_prepare_capture, times, values, time_scale), curves)
            self._load_timer.start()

    def _finish_load(self):
        future, curves = self._pending
        if future.done():
            self._load_timer.stop()
            self._pending = None
            try:
                series = future.result()
            except Exception as exc:
                self.failed.emit(str(exc))
                return
            self.set_series(zip(curves, series))
            self.loaded.emit()

    def clear(self):
        if self._pending is not None:
            self._pending[0].cancel()
            self._pending = None
        self._load_timer.stop()
        self._redraw_timer.stop()
        for curve in self.series:
            curve.setData([], [])
        self.series.clear()
        self._sampled_view = None
        self._visible_y_bounds = None
        self._x_limits = None
        self._x_zoom_limits = None
        self.view.setLimits(xMin=None, xMax=None, minXRange=None, maxXRange=None)
        self._cancel_drag()

    def set_series(self, series):
        self.clear()
        self.series = {curve: data for curve, data in series if len(data.times)}
        bounds = self.x_bounds()
        if bounds is not None:
            low, high = bounds
            span = high - low
            sample_spans = [4 * (data.times[-1] - data.times[0]) / (len(data.times) - 1)
                            for data in self.series.values()
                            if len(data.times) > 1 and data.times[-1] > data.times[0]]
            minimum = min(span, min(sample_spans, default=span))
            self._x_limits = (low - 0.025 * span, high + 0.025 * span)
            self._x_zoom_limits = (minimum, 1.05 * span)
            self.view.setLimits(xMin=self._x_limits[0], xMax=self._x_limits[1],
                                minXRange=self._x_zoom_limits[0], maxXRange=self._x_zoom_limits[1])
        self._schedule()

    def _schedule(self, *_):
        if self.series and not self._redraw_timer.isActive():
            self._redraw_timer.start(0)

    def x_bounds(self) -> tuple[float, float] | None:
        if not self.series:
            return None
        bounds = [data.bounds for data in self.series.values()]
        low = min(pair[0] for pair in bounds)
        high = max(pair[1] for pair in bounds)
        return low, max(high, low + 1e-9)

    def x_limits(self) -> tuple[float, float] | None:
        return self._x_limits

    def fit(self, *, fit_y: bool = True, padding: float = 0.0):
        self._cancel_drag()
        if fit_y:
            self.auto_y = True
        bounds = self.x_bounds()
        if bounds is not None:
            self.view.setXRange(*bounds, padding=padding)
            self.redraw(fit_y=fit_y)

    def set_visible(self, curve, visible: bool):
        """Show or hide one curve. The automatic voltage range follows the curves still shown."""
        curve.setVisible(visible)
        self._sampled_view = None
        self.redraw()

    def redraw(self, *, fit_y: bool = False):
        self._redraw_timer.stop()
        low, high = self.view.viewRange()[0]
        sampled_view = (low, high, self._plot.viewport().width())
        if self.series and sampled_view != self._sampled_view:
            self._resample(low, high)
            self._sampled_view = sampled_view
            fit_y = fit_y or self.auto_y
        if fit_y and self._visible_y_bounds is not None:
            minimum, maximum = self._visible_y_bounds
            margin = (maximum - minimum) * 0.06 or max(0.02, abs(maximum) * 0.06)
            self.view.setYRange(minimum - margin, maximum + margin, padding=0)

    def _resample(self, low, high):
        budget = max(256, 2 * int(self.view.width()))
        minimum, maximum = np.inf, -np.inf
        for curve, data in self.series.items():
            times, values = data.visible(low, high, budget)
            curve.setData(times, values, connect="all" if data.finite else "finite",
                          skipFiniteCheck=data.finite)
            if len(values) and curve.isVisible():
                start = times.searchsorted(low, side="left")
                stop = times.searchsorted(high, side="right")
                visible = values[start:stop] if start < stop else values
                if not data.finite:
                    visible = visible[np.isfinite(visible)]
                if len(visible):
                    minimum = min(minimum, float(visible.min()))
                    maximum = max(maximum, float(visible.max()))
        self._visible_y_bounds = (minimum, maximum) if minimum <= maximum else None

    def eventFilter(self, watched, event):
        kind = event.type()
        if kind == QtCore.QEvent.Type.ContextMenu:
            event.accept()
            return True
        if kind == QtCore.QEvent.Type.KeyPress and self._key_press(event.key()):
            event.accept()
            return True
        if watched is self._plot and kind == QtCore.QEvent.Type.FocusOut:
            self._cancel_drag()
        if watched is not self._plot:
            if kind == QtCore.QEvent.Type.Resize:
                self._schedule()
            elif self._mouse_event(event, kind):
                event.accept()
                return True
        return False

    def _mouse_event(self, event, kind):
        event_type = QtCore.QEvent.Type
        if kind in (event_type.MouseMove, event_type.MouseButtonRelease) and self._drag:
            return self._move_drag(event, kind == event_type.MouseButtonRelease)
        if kind not in (event_type.Wheel, event_type.MouseButtonPress, event_type.MouseButtonDblClick):
            return False
        pos = event.position().toPoint()
        scene = self._plot.mapToScene(pos)
        if self.view.sceneBoundingRect().contains(scene):
            axis = None
        elif self._plot.getAxis("bottom").sceneBoundingRect().contains(scene):
            axis = 0
        elif self._plot.getAxis("left").sceneBoundingRect().contains(scene):
            axis = 1
        else:
            return False
        ctrl = QtCore.Qt.KeyboardModifier.ControlModifier
        shift = QtCore.Qt.KeyboardModifier.ShiftModifier
        if kind == event_type.Wheel:
            if self.series and (delta := event.angleDelta().y() or event.pixelDelta().y()):
                if axis is None:
                    axis = int(bool(event.modifiers() & ctrl))
                self._zoom(axis, 1.2 ** (-delta / 120), self.view.mapSceneToView(scene))
        elif kind == event_type.MouseButtonDblClick:
            if axis is None:
                self._plot.setFocus(QtCore.Qt.FocusReason.MouseFocusReason)
                self._reset()
        else:
            button = event.button()
            left, middle, right = (QtCore.Qt.MouseButton.LeftButton, QtCore.Qt.MouseButton.MiddleButton,
                                   QtCore.Qt.MouseButton.RightButton)
            if button not in (left, middle, right):
                return False
            self._plot.setFocus(QtCore.Qt.FocusReason.MouseFocusReason)
            box = axis is None and (button == right or (button == left and event.modifiers() & shift))
            if self.series and self._drag is None:
                self._drag = (button, axis, box, pos)
        return True

    def _cancel_drag(self):
        if self._drag and self._drag[2]:
            self.view.rbScaleBox.hide()
        self._drag = None

    def _move_drag(self, event, finished):
        button, axis, box, previous = self._drag
        if finished and event.button() != button:
            return False
        pos = event.position().toPoint()
        start = self.view.mapFromScene(self._plot.mapToScene(previous))
        end = self.view.mapFromScene(self._plot.mapToScene(pos))
        if finished:
            self._cancel_drag()
        if box:
            if not finished:
                self.view.updateScaleBox(start, end)
            elif abs(pos.x() - previous.x()) >= 4 and abs(pos.y() - previous.y()) >= 4:
                first, last = self.view.mapToView(start), self.view.mapToView(end)
                self.auto_y = False
                self.view.setRange(rect=QtCore.QRectF(first, last).normalized(), padding=0)
        elif start != end:
            delta = self.view.mapToView(start) - self.view.mapToView(end)
            if axis == 1:
                self.auto_y = False
            self.view.translateBy(x=delta.x() if axis != 1 else None,
                                  y=delta.y() if axis == 1 or (axis is None and not self.auto_y) else None)
            if not finished:
                self._drag = (button, axis, box, pos)
        # Keep the scene's hover signal flowing for the sample readouts.
        return finished

    def _zoom(self, axis, factor, center=None):
        low, high = self.view.viewRange()[axis]
        span = high - low
        if axis == 1:
            self.auto_y = False
            factor = max(factor, _MIN_Y_SPAN / span)
        else:
            minimum, maximum = self._x_zoom_limits
            factor = max(minimum / span, min(factor, maximum / span))
        self.view.scaleBy(x=factor if axis == 0 else None, y=factor if axis == 1 else None, center=center)

    def _key_press(self, key):
        keys = QtCore.Qt.Key
        if key in (keys.Key_Home, keys.Key_F):
            self._reset()
        elif key == keys.Key_Escape and self._drag and self._drag[2]:
            self._cancel_drag()
        elif not self.series:
            return False
        elif key in (keys.Key_Plus, keys.Key_Equal, keys.Key_Minus):
            self._zoom(0, 1.2 if key == keys.Key_Minus else 1 / 1.2)
        elif key in (keys.Key_Left, keys.Key_Right):
            low, high = self.view.viewRange()[0]
            self.view.translateBy(x=(high - low) * (-0.1 if key == keys.Key_Left else 0.1))
        elif key in (keys.Key_Up, keys.Key_Down):
            low, high = self.view.viewRange()[1]
            self.auto_y = False
            self.view.translateBy(y=(high - low) * (0.1 if key == keys.Key_Up else -0.1))
        else:
            return False
        return True
