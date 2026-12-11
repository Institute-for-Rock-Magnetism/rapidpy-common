"""Pixel-bounded waveform drawing with a reusable NumPy min/max pyramid."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor

import numpy as np
import pyqtgraph as pg
from PySide6 import QtCore


_BLOCK = 4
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

    def __init__(self, plot: pg.PlotWidget, *, auto_y: bool = False):
        super().__init__(plot)
        self.view = plot.getViewBox()
        self.auto_y = auto_y
        self.series: dict[pg.PlotDataItem, DenseSeries] = {}
        self._pending = None
        self._load_timer = QtCore.QTimer(self, interval=8)
        self._load_timer.timeout.connect(self._finish_load)
        self._redraw_timer = QtCore.QTimer(self, singleShot=True)
        self._redraw_timer.timeout.connect(self.redraw)
        self.view.sigXRangeChanged.connect(self._schedule)
        self.view.sigResized.connect(self._schedule)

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

    def set_series(self, series):
        self.clear()
        self.series = {curve: data for curve, data in series if len(data.times)}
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

    def fit(self, *, fit_y: bool = True, padding: float = 0.0):
        bounds = self.x_bounds()
        if bounds is not None:
            self.view.setXRange(*bounds, padding=padding)
            self.redraw(fit_y=fit_y)

    def redraw(self, *, fit_y: bool = False):
        self._redraw_timer.stop()
        low, high = self.view.viewRange()[0]
        budget = max(256, 2 * int(self.view.width()))
        minimum, maximum = np.inf, -np.inf
        for curve, data in self.series.items():
            times, values = data.visible(low, high, budget)
            curve.setData(times, values, connect="all" if data.finite else "finite",
                          skipFiniteCheck=data.finite)
            if (self.auto_y or fit_y) and len(values):
                start = times.searchsorted(low, side="left")
                stop = times.searchsorted(high, side="right")
                visible = values[start:stop] if start < stop else values
                if not data.finite:
                    visible = visible[np.isfinite(visible)]
                if len(visible):
                    minimum = min(minimum, float(visible.min()))
                    maximum = max(maximum, float(visible.max()))
        if minimum <= maximum:
            margin = (maximum - minimum) * 0.06 or max(0.02, abs(maximum) * 0.06)
            self.view.setYRange(minimum - margin, maximum + margin, padding=0)


class TimeViewBox(pg.ViewBox):
    """Scroll to zoom, left-drag to pan, and right-drag to select a time span."""

    def __init__(self):
        super().__init__(enableMenu=False)
        self.setMouseEnabled(x=True, y=False)
        self.setMouseMode(pg.ViewBox.PanMode)

    def mouseDragEvent(self, event, axis=None):
        if axis is not None or event.button() != QtCore.Qt.MouseButton.RightButton:
            super().mouseDragEvent(event, axis)
            return
        event.accept()
        start, end = event.buttonDownPos(), event.pos()
        if event.isFinish():
            self.rbScaleBox.hide()
            left = self.mapToView(start).x()
            right = self.mapToView(end).x()
            if abs(start.x() - end.x()) >= 2:
                self.setXRange(*sorted((left, right)), padding=0)
        else:
            self.updateScaleBox(QtCore.QPointF(start.x(), 0), QtCore.QPointF(end.x(), self.height()))
