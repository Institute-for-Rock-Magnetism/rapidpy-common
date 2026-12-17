from __future__ import annotations

import inspect
import sys
from pathlib import Path
from typing import Callable
from weakref import WeakSet, ref

from PySide6 import QtCore, QtGui, QtWidgets

from .layout_store import clamp_window_to_screen, keep_frame_inside
from .palette import GOLD, MAROON
from .tokens import TOKENS


MIN_WINDOW_WIDTH = 300
MIN_WINDOW_HEIGHT = 240


def clamp_window_geometry(available: QtCore.QRect, requested: tuple[int, int]) -> tuple[int, int]:
    """Return a geometry size that fits within the configured working area."""
    requested_width, requested_height = requested
    area_width = max(1, available.width())
    area_height = max(1, available.height())

    # Constrain wide windows to keep a compact working footprint on modern
    # mixed-resolution desktop layouts while still keeping enough room for
    # data-dense workflows.
    # Cap width growth on very large monitors so full-width startup windows never
    # occur on high-resolution rigs.
    max_w = min(int(area_width * 0.35), area_width, 960)
    max_h = min(int(area_height * 0.80), area_height)
    min_max_w = min(MIN_WINDOW_WIDTH, area_width)
    min_max_h = min(MIN_WINDOW_HEIGHT, area_height)
    max_w = max(max_w, min_max_w)
    max_h = max(max_h, min_max_h)

    min_w = min(int(area_width * 0.26), max_w)
    min_h = min(int(area_height * 0.24), max_h)
    min_w = max(MIN_WINDOW_WIDTH, min_w)
    min_h = max(MIN_WINDOW_HEIGHT, min_h)
    # Guard tiny or oddly shaped viewports where "compact" minimums can exceed
    # the usable area when the monitor is very narrow.
    min_w = min(min_w, area_width)
    min_h = min(min_h, area_height)

    width = max(min_w, min(max(1, int(requested_width)), max_w))
    height = max(min_h, min(max(1, int(requested_height)), max_h))
    width = min(width, area_width)
    height = min(height, area_height)
    return width, height


def _screen_area_for_widget(window: QtWidgets.QWidget) -> QtCore.QRect | None:
    """Return the widget's current available screen working area."""
    handle = window.windowHandle()
    if handle is not None and handle.screen() is not None:
        return handle.screen().availableGeometry()

    app = QtWidgets.QApplication.instance()
    if app is None:
        return None

    widget_rect = window.frameGeometry()
    candidate_screens = []
    for screen in app.screens():
        screen_geo = screen.geometry()
        intersection = screen_geo.intersected(widget_rect)
        overlap = intersection.width() * intersection.height()
        if overlap > 0:
            candidate_screens.append((overlap, screen))

    if candidate_screens:
        _, screen = max(candidate_screens, key=lambda entry: entry[0])
        return screen.availableGeometry()

    # If the widget has not been placed yet, fall back to the screen at (0, 0),
    # then finally choose nearest screen geometry before using primary/first screen.
    for screen in app.screens():
        if screen.geometry().contains(widget_rect.topLeft()):
            return screen.availableGeometry()

    # Widgets can start at synthetic off-screen coordinates before the window system
    # assigns a native handle. In that case, choose the nearest screen center to
    # avoid snapping to an unexpectedly unrelated primary display.
    if widget_rect.isValid():
        candidate_center = widget_rect.center()
        nearest: QtGui.QScreen | None = None
        nearest_distance = None
        for screen in app.screens():
            screen_center = screen.geometry().center()
            dx = screen_center.x() - candidate_center.x()
            dy = screen_center.y() - candidate_center.y()
            distance = (dx * dx) + (dy * dy)
            if nearest_distance is None or distance < nearest_distance:
                nearest_distance = distance
                nearest = screen
        if nearest is not None:
            return nearest.availableGeometry()

    if app.primaryScreen() is not None:
        return app.primaryScreen().availableGeometry()

    if not app.screens():
        return None
    return app.screens()[0].availableGeometry()


#: Largest share of the work area a window takes when it is (re)fitted.
WORKSPACE_FRACTION = 0.94


def workspace_window_size(
    available: QtCore.QRect,
    requested: tuple[int, int],
    minimum_hint: tuple[int, int] = (0, 0),
    *,
    fraction: float = WORKSPACE_FRACTION,
) -> tuple[int, int]:
    """Size for a top-level window on ``available``.

    Honour the requested size up to ``fraction`` of the work area, never go
    below what the content layout needs (so controls are not clipped), and
    never exceed the work area itself.
    """

    area_w = max(1, available.width())
    area_h = max(1, available.height())
    cap_w = max(1, int(area_w * fraction))
    cap_h = max(1, int(area_h * fraction))
    width = min(max(1, int(requested[0])), cap_w)
    height = min(max(1, int(requested[1])), cap_h)
    width = min(area_w, max(width, int(minimum_hint[0]), min(MIN_WINDOW_WIDTH, area_w)))
    height = min(area_h, max(height, int(minimum_hint[1]), min(MIN_WINDOW_HEIGHT, area_h)))
    return width, height


def _fit_window_to_screen(window: QtWidgets.QWidget) -> None:
    """Fit a top-level window to its current work area without clipping it.

    The window may always grow to the full work area (maximise, drag, tile);
    its minimum never exceeds the work area; and when it is larger than the
    work-area share it is brought back inside and re-centred.
    """
    available = _screen_area_for_widget(window)
    if available is None:
        return

    if _uses_native_window_state(window):
        return

    # Sizes and minimums are client sizes. Leave room for the title bar and borders.
    outer, client = window.frameGeometry(), window.geometry()
    left, top = client.left() - outer.left(), client.top() - outer.top()
    border_w, border_h = outer.width() - client.width(), outer.height() - client.height()
    usable = QtCore.QRect(available.left() + left, available.top() + top,
                          max(1, available.width() - border_w), max(1, available.height() - border_h))

    hint = window.minimumSizeHint()
    hint_size = (hint.width(), hint.height()) if hint.isValid() else (0, 0)
    target_w, target_h = workspace_window_size(usable, (window.width(), window.height()), hint_size)

    min_size = window.minimumSize()
    if min_size.isValid() and not min_size.isNull():
        window.setMinimumSize(min(min_size.width(), target_w), min(min_size.height(), target_h))
    window.setMaximumSize(available.width(), available.height())

    # The target never exceeds the usable area, so both ranges are valid.
    x = max(usable.left(), min(client.left(), usable.right() - target_w + 1))
    y = max(usable.top(), min(client.top(), usable.bottom() - target_h + 1))
    window.setGeometry(x, y, target_w, target_h)


def _fit_window_with_widget_handler(window: QtWidgets.QWidget, screen: QtGui.QScreen | None = None) -> bool:
    """Allow window-specific fit handlers to opt into geometry enforcement."""
    method_names = (
        "_fit_to_screen",
        "_fit_window_to_current_screen",
        "fit_to_screen",
    )
    for method_name in method_names:
        method = getattr(window, method_name, None)
        if not callable(method):
            continue

        sig = None
        try:
            sig = inspect.signature(method)
        except (TypeError, ValueError):
            sig = None

        try:
            if sig is not None:
                params = [
                    p
                    for p in sig.parameters.values()
                    if p.kind in (
                        inspect.Parameter.POSITIONAL_ONLY,
                        inspect.Parameter.POSITIONAL_OR_KEYWORD,
                    )
                ]
                if len(params) == 0:
                    method()
                    return True
                if len(params) == 1:
                    method(screen)
                    return True
            method()
            return True
        except TypeError:
            # Fall back to best-effort invocation for optional, screen-aware handlers.
            if screen is not None:
                method(screen)
                return True
            raise
    return False


def _uses_native_window_state(window: QtWidgets.QWidget) -> bool:
    return window.isMinimized() or window.isMaximized() or window.isFullScreen()


def _refit_top_level_windows(app: QtWidgets.QApplication,
                            include: Callable[[QtWidgets.QWidget], bool] | None = None) -> None:
    """Reapply bounds protection after a screen topology or DPI change."""

    for window in app.topLevelWidgets():
        try:
            if (not window.isWindow() or _uses_native_window_state(window)
                    or window.windowType() in (QtCore.Qt.WindowType.Popup, QtCore.Qt.WindowType.ToolTip,
                                               QtCore.Qt.WindowType.SplashScreen)
                    or (include is not None and not include(window))):
                continue
            if not _fit_window_with_widget_handler(window):
                if window.property("_rapidpy_layout_managed"):
                    clamp_window_to_screen(window)
                    continue
                _fit_window_to_screen(window)
            # Whatever placed the window, its title bar must be within reach.
            area = _screen_area_for_widget(window)
            if area is not None and not _uses_native_window_state(window):
                keep_frame_inside(window, area)
        except RuntimeError:
            # A window can be destroyed while Qt dispatches a topology change.
            continue


class _WindowBoundsGuard(QtCore.QObject):
    """Fit visible windows after coalesced work-area and screen changes."""

    def __init__(self, app: QtWidgets.QApplication) -> None:
        super().__init__(app)
        self._app = app
        self._connections: dict[QtGui.QScreen, list[QtCore.QMetaObject.Connection]] = {}
        self._pending_screens: set[QtGui.QScreen] = set()
        self._pending_windows: WeakSet[QtWidgets.QWidget] = WeakSet()
        self._topology_changed = False
        self._timer = QtCore.QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self._flush)
        app.installEventFilter(self)
        app.screenAdded.connect(self._screen_added)
        app.screenRemoved.connect(self._screen_removed)
        for screen in app.screens():
            self._watch_screen(screen)
        self._schedule_topology()

    def eventFilter(self, obj: QtCore.QObject, event: QtCore.QEvent) -> bool:  # type: ignore[override]
        if (event.type() in (QtCore.QEvent.Type.Show, QtCore.QEvent.Type.WinIdChange,
                             QtCore.QEvent.Type.WindowStateChange)
                and isinstance(obj, QtWidgets.QWidget) and obj.isWindow()):
            self._queue_window(obj)
        return False

    def _schedule_topology(self) -> None:
        self._topology_changed = True
        self._timer.start(0)

    def _screen_added(self, screen: QtGui.QScreen) -> None:
        self._watch_screen(screen)
        self._schedule_topology()

    def _screen_removed(self, screen: QtGui.QScreen) -> None:
        for connection in self._connections.pop(screen, ()):
            self.disconnect(connection)
        self._pending_screens.discard(screen)
        self._schedule_topology()

    def _watch_screen(self, screen: QtGui.QScreen) -> None:
        if screen not in self._connections:
            self._connections[screen] = [signal.connect(lambda *_args: self._queue_screen(screen)) for signal in (
                screen.availableGeometryChanged, screen.geometryChanged, screen.logicalDotsPerInchChanged,
            )]

    def _queue_screen(self, screen: QtGui.QScreen) -> None:
        self._pending_screens.add(screen)
        self._timer.start(0)

    def _queue_window(self, window: QtWidgets.QWidget | None) -> None:
        if window is not None:
            self._pending_windows.add(window)
            self._timer.start(0)

    def _flush(self) -> None:
        topology, self._topology_changed = self._topology_changed, False
        screens, self._pending_screens = self._pending_screens, set()
        windows = set(self._pending_windows)
        self._pending_windows.clear()

        def include(window):
            if not window.isVisible():
                return False
            handle = window.windowHandle()
            if handle is not None and not handle.property("_rapidpy_bounds_bound"):
                handle.setProperty("_rapidpy_bounds_bound", True)
                owner = ref(window)
                handle.screenChanged.connect(lambda _screen: self._queue_window(owner()))
            return topology or window in windows or window.screen() in screens

        _refit_top_level_windows(self._app, include=include)


def _apply_window_bounds_guard(app: QtWidgets.QApplication) -> None:
    """Install a QApplication-level guard so windows stay within visible screens."""
    if getattr(app, "_rapidpy_window_guard", None) is None:
        app._rapidpy_window_guard = _WindowBoundsGuard(app)  # type: ignore[attr-defined]


def apply_window_bounds_guard(app: QtWidgets.QApplication) -> None:
    """Public shim for installing the shared window/bounds guard."""
    _apply_window_bounds_guard(app)


def apply_liquid_glass_theme(app: QtWidgets.QApplication) -> None:
    """Apply the shared Apple-inspired liquid glass styling."""
    assets_dir = Path(__file__).resolve().parent / "assets"
    arrow_down = (assets_dir / "arrow_down.svg").as_posix()
    arrow_up = (assets_dir / "arrow_up.svg").as_posix()

    app.setStyle("Fusion")
    # Some Windows Qt platforms expose no system fonts. Without a real face
    # Qt measures every character as a full em, inflating layout minimums.
    if sys.platform == "win32" and not QtGui.QFontDatabase.families():
        segoe = QtCore.QStandardPaths.locate(QtCore.QStandardPaths.FontsLocation, "segoeui.ttf")
        if segoe:
            QtGui.QFontDatabase.addApplicationFont(segoe)
    font = QtGui.QFont(TOKENS.font_sans[0], TOKENS.font_base_pt)
    for family in TOKENS.font_sans[1:]:
        if not QtGui.QFontInfo(font).exactMatch():
            font = QtGui.QFont(family, TOKENS.font_base_pt)
    app.setFont(font)

    t = TOKENS
    app.setStyleSheet(
        f"""
        QWidget {{
            background: transparent;
            color: {t.text};
        }}
        QMainWindow {{
            background: {t.bg};
        }}
        QDialog,
        QMessageBox,
        QInputDialog,
        QProgressDialog,
        QFileDialog,
        QWizard {{
            background: {t.panel_opaque};
        }}
        QMenuBar {{
            background: {t.glass_strong};
            border-bottom: 1px solid {t.hairline};
            padding: 2px 6px;
        }}
        QMenuBar::item {{
            background: transparent;
            padding: 4px 10px;
            border-radius: {t.radius_sm}px;
            color: {t.text};
        }}
        QMenuBar::item:selected {{
            background: {t.accent_soft};
            color: {t.accent};
        }}
        QMenu {{
            background: {t.panel_opaque};
            border: 1px solid {t.hairline};
            border-radius: {t.radius_md}px;
            padding: 5px;
            color: {t.text};
        }}
        QMenu::item {{
            background: transparent;
            padding: 6px 22px 6px 14px;
            border-radius: {t.radius_sm}px;
        }}
        QMenu::item:selected {{
            background: {t.accent};
            color: {t.accent_contrast};
        }}
        QMenu::separator {{
            height: 1px;
            background: {t.hairline};
            margin: 4px 8px;
        }}
        QStatusBar {{
            background: {t.glass_strong};
            border-top: 1px solid {t.hairline};
            color: {t.text_muted};
        }}
        QToolTip {{
            background: {t.panel_opaque};
            color: {t.text};
            border: 1px solid {t.hairline};
            border-radius: {t.radius_sm}px;
            padding: 5px 8px;
        }}
        QFrame#safetyBanner {{
            background: {t.banner_warning.bg};
            border: 1px solid {t.banner_warning.border};
            border-left: 4px solid {t.banner_warning.fg};
            border-radius: {t.radius_md}px;
            min-height: 36px;
        }}
        QFrame#safetyBanner QLabel {{
            color: {t.banner_warning.fg};
            font-weight: 700;
        }}
        QFrame#safetyBanner QPushButton,
        QFrame#glassBanner[level="warning"] QPushButton {{
            background: rgba(255, 253, 250, 0.94);
            border: 1px solid {t.banner_warning.border};
            color: {t.banner_warning.fg};
            font-weight: 600;
        }}
        QFrame#safetyBanner QPushButton:hover:enabled,
        QFrame#glassBanner[level="warning"] QPushButton:hover:enabled {{
            background: #FFFFFF;
            border-color: {t.banner_warning.fg};
        }}
        QFrame#safetyBanner QPushButton:disabled,
        QFrame#glassBanner[level="warning"] QPushButton:disabled {{
            color: rgba(92, 59, 0, 0.45);
            background: rgba(255, 253, 250, 0.42);
            border: 1px dashed rgba(183, 121, 10, 0.48);
        }}
        QFrame#glassBanner[level="info"] {{
            background: {t.status_info.bg};
            border: 1px solid {t.status_info.border};
            border-left: 4px solid {t.status_info.fg};
            border-radius: {t.radius_md}px;
        }}
        QFrame#glassBanner[level="info"] QLabel {{
            color: {t.status_info.fg};
            font-weight: 600;
        }}
        QFrame#glassBanner[level="warning"] {{
            background: {t.banner_warning.bg};
            border: 1px solid {t.banner_warning.border};
            border-left: 4px solid {t.banner_warning.fg};
            border-radius: {t.radius_md}px;
        }}
        QFrame#glassBanner[level="warning"] QLabel {{
            color: {t.banner_warning.fg};
            font-weight: 700;
        }}
        QFrame#glassBanner[level="danger"] {{
            background: {t.banner_danger.bg};
            border: 1px solid {t.banner_danger.border};
            border-left: 4px solid {t.banner_danger.fg};
            border-radius: {t.radius_md}px;
        }}
        QFrame#glassBanner[level="danger"] QLabel {{
            color: {t.banner_danger.fg};
            font-weight: 700;
        }}
        QFrame#glassBanner[level="danger"] QPushButton {{
            background: rgba(255, 253, 250, 0.94);
            border: 1px solid {t.banner_danger.border};
            color: {t.banner_danger.fg};
            font-weight: 600;
        }}
        QFrame#glassBanner[level="danger"] QPushButton:hover:enabled {{
            background: #FFFFFF;
            border-color: {t.banner_danger.fg};
        }}
        QFrame#glassBanner[level="danger"] QPushButton:disabled {{
            color: rgba(92, 0, 18, 0.45);
            background: rgba(255, 253, 250, 0.42);
            border: 1px dashed rgba(143, 29, 44, 0.48);
        }}
        QGroupBox {{
            background: {t.glass_strong};
            border: 1px solid {t.hairline};
            border-radius: {t.radius_lg}px;
            margin-top: 4px;
            padding: 24px 12px 10px 12px;
            font-weight: 700;
        }}
        QGroupBox::title {{
            subcontrol-origin: border;
            subcontrol-position: top left;
            top: 8px;
            left: 14px;
            padding: 0 2px;
            background: transparent;
            color: {t.accent};
            font-weight: 700;
        }}
        QFrame#card {{
            background: {t.glass_strong};
            border: 1px solid {t.hairline};
            border-radius: {t.radius_lg}px;
        }}
        QFrame#card QWidget {{
            background: transparent;
        }}
        QFrame#card QPushButton {{
            background: {t.panel_opaque};
            border: 1px solid {t.hairline};
            border-bottom-color: {t.glass_edge};
            border-radius: {t.radius_md}px;
            padding: 5px 12px;
            color: {t.text};
            font-weight: 600;
        }}
        QFrame#card QPushButton:hover {{
            background: #FFFFFF;
            border-color: rgba(122, 2, 25, 0.38);
        }}
        QFrame#card QPushButton:pressed {{
            background: {t.press};
        }}
        QFrame#card QPushButton:focus {{
            border: 2px solid {t.focus_ring};
            padding: 4px 11px;
        }}
        QFrame#card QPushButton:disabled {{
            color: {t.disabled_text};
            background: {t.disabled_bg};
            border: 1px dashed {t.disabled_border};
        }}
        QFrame#card QPushButton#accent {{
            background: {t.accent};
            color: {t.accent_contrast};
            border: 1px solid {t.accent_pressed};
            font-weight: 700;
        }}
        QFrame#card QPushButton#accent:hover {{
            background: {t.accent_hover};
        }}
        QFrame#card QPushButton#accent:pressed {{
            background: {t.accent_pressed};
        }}
        QFrame#card QPushButton#accent:focus:enabled {{
            border: 2px solid {t.focus_ring_on_solid};
            padding: 4px 11px;
        }}
        QFrame#card QPushButton#accent:disabled {{
            background: {t.disabled_accent_bg};
            color: {t.disabled_accent_text};
            border: 1px dashed {t.disabled_accent_border};
        }}
        QFrame#card QPushButton#danger:disabled {{
            color: {t.disabled_danger_text};
            background: {t.disabled_danger_bg};
            border: 1px dashed {t.disabled_danger_border};
        }}
        QFrame#livePanel {{
            background: {t.glass};
            border: 1px solid {t.hairline};
            border-radius: {t.radius_lg}px;
        }}
        QLabel#title {{
            font-size: 20px;
            font-weight: 700;
            color: {t.accent};
        }}
        QLabel#subtitle {{
            color: {t.text_muted};
            margin-bottom: 4px;
        }}
        QLabel#valuePill {{
            background: rgba(255, 253, 250, 0.78);
            border: 1px solid {t.hairline};
            border-radius: {t.radius_md}px;
            padding: 6px 10px;
            font-weight: 600;
        }}
        QPlainTextEdit, QTextEdit, QTextBrowser {{
            background: {t.panel_opaque};
            border: 1px solid {t.hairline};
            border-radius: {t.radius_md}px;
            padding: 6px;
            color: {t.text};
            selection-background-color: {t.accent};
            selection-color: {t.accent_contrast};
        }}
        QPlainTextEdit#statusPill {{
            background: rgba(255, 253, 250, 0.82);
            border: 1px solid {t.hairline};
            border-radius: {t.radius_md}px;
            padding: 6px 10px;
            font-weight: 600;
            color: {t.text};
            selection-background-color: {t.accent_soft};
        }}
        QLabel#readingDisplay {{
            background: {t.panel_opaque};
            border: 1px solid {t.hairline};
            border-radius: {t.radius_lg}px;
            padding: 14px 16px;
            color: {t.accent};
        }}
        QPlainTextEdit#console {{
            background: {t.console_bg};
            color: {t.console_fg};
            border-radius: {t.radius_md}px;
            border: 1px solid rgba(255, 255, 255, 0.14);
            padding: 6px 8px;
            font-family: {t.font_mono};
            selection-background-color: {t.accent};
        }}
        QScrollArea {{
            background: transparent;
            border: none;
        }}
        QScrollArea > QWidget > QWidget {{
            background: transparent;
        }}
        QScrollArea#panelScroll {{
            background: transparent;
            border: none;
        }}
        QScrollArea#panelScroll > QWidget > QWidget {{
            background: transparent;
        }}
        QSplitter::handle {{
            background: transparent;
        }}
        QSplitter::handle:hover {{
            background: {t.accent_soft};
            border-radius: 3px;
        }}
        QScrollBar:vertical {{
            background: transparent;
            width: 12px;
            margin: 4px 3px 4px 3px;
            border: none;
        }}
        QScrollBar:horizontal {{
            background: transparent;
            height: 12px;
            margin: 3px 4px 3px 4px;
            border: none;
        }}
        QScrollBar::handle:vertical,
        QScrollBar::handle:horizontal {{
            background: rgba(86, 72, 69, 0.36);
            border: 1px solid rgba(255, 255, 255, 0.46);
            border-radius: {t.radius_sm}px;
        }}
        QScrollBar::handle:vertical {{
            min-height: 34px;
        }}
        QScrollBar::handle:horizontal {{
            min-width: 34px;
        }}
        QScrollBar::handle:vertical:hover,
        QScrollBar::handle:horizontal:hover {{
            background: rgba(86, 72, 69, 0.52);
        }}
        QScrollBar::handle:vertical:pressed,
        QScrollBar::handle:horizontal:pressed {{
            background: rgba(122, 2, 25, 0.54);
        }}
        QScrollBar::add-line:vertical,
        QScrollBar::sub-line:vertical,
        QScrollBar::add-line:horizontal,
        QScrollBar::sub-line:horizontal {{
            border: none;
            background: transparent;
            width: 0px;
            height: 0px;
        }}
        QScrollBar::add-page:vertical,
        QScrollBar::sub-page:vertical,
        QScrollBar::add-page:horizontal,
        QScrollBar::sub-page:horizontal {{
            background: transparent;
        }}
        QToolButton {{
            background: {t.glass_strong};
            border: 1px solid {t.hairline};
            border-bottom-color: {t.glass_edge};
            border-radius: {t.radius_sm}px;
            padding: 4px 8px;
            color: {t.text};
            font-weight: 600;
        }}
        QToolButton:hover {{
            background: rgba(255, 253, 250, 0.96);
            border-color: rgba(122, 2, 25, 0.38);
        }}
        QToolButton:pressed {{
            background: {t.press};
        }}
        QToolButton:focus {{
            border: 2px solid {t.focus_ring};
            padding: 3px 7px;
        }}
        QToolButton:disabled {{
            color: {t.disabled_text};
            background: {t.disabled_bg};
            border: 1px dashed {t.disabled_border};
        }}
        QPushButton {{
            background: {t.glass_strong};
            border: 1px solid {t.hairline};
            border-bottom-color: {t.glass_edge};
            border-radius: {t.radius_md}px;
            padding: 5px 12px;
            color: {t.text};
            font-weight: 600;
        }}
        QPushButton:hover {{
            background: rgba(255, 253, 250, 0.96);
            border-color: rgba(122, 2, 25, 0.38);
        }}
        QPushButton:pressed {{
            background: {t.press};
        }}
        QPushButton:focus {{
            border: 2px solid {t.focus_ring};
            padding: 4px 11px;
        }}
        QPushButton:disabled {{
            color: {t.disabled_text};
            background: {t.disabled_bg};
            border: 1px dashed {t.disabled_border};
        }}
        QPushButton#accent {{
            background: {t.accent};
            color: {t.accent_contrast};
            border: 1px solid {t.accent_pressed};
            font-weight: 700;
        }}
        QPushButton#accent:hover {{
            background: {t.accent_hover};
        }}
        QPushButton#accent:pressed {{
            background: {t.accent_pressed};
        }}
        QPushButton#accent:focus:enabled {{
            border: 2px solid {t.focus_ring_on_solid};
            padding: 4px 11px;
        }}
        QPushButton#accent:disabled {{
            background: {t.disabled_accent_bg};
            color: {t.disabled_accent_text};
            border: 1px dashed {t.disabled_accent_border};
        }}
        QPushButton#danger {{
            color: {t.status_error.fg};
            background: {t.status_error.bg};
            border: 1px solid {t.status_error.border};
            font-weight: 700;
        }}
        QPushButton#danger:hover:enabled {{
            background: #FECACA;
        }}
        QPushButton#danger:disabled {{
            color: {t.disabled_danger_text};
            background: {t.disabled_danger_bg};
            border: 1px dashed {t.disabled_danger_border};
        }}
        QPushButton#safetyStop:disabled {{
            color: rgba(73, 59, 62, 0.48);
            background: {t.disabled_bg};
            border: 1px dashed rgba(122, 2, 25, 0.28);
            font-weight: 600;
        }}
        QPushButton#safetyRecover:disabled,
        QPushButton[variant="danger-solid"]:disabled {{
            color: {t.disabled_danger_text};
            background: {t.disabled_danger_bg};
            border: 1px dashed {t.disabled_danger_border};
            font-weight: 600;
        }}
        QLineEdit, QComboBox, QDoubleSpinBox, QSpinBox {{
            border: 1px solid {t.hairline};
            background: rgba(255, 253, 250, 0.92);
            border-radius: {t.radius_md}px;
            padding: 4px 8px;
            color: {t.text};
            selection-background-color: {t.accent};
            selection-color: {t.accent_contrast};
        }}
        QLineEdit:focus, QComboBox:focus, QDoubleSpinBox:focus, QSpinBox:focus {{
            border: 2px solid {t.focus_ring};
            background: #FFFFFF;
            padding: 3px 7px;
        }}
        QLineEdit:disabled, QComboBox:disabled, QDoubleSpinBox:disabled, QSpinBox:disabled {{
            background: {t.disabled_bg};
            color: {t.disabled_text};
            border: 1px dashed rgba(46, 27, 32, 0.24);
        }}
        QLineEdit[refused="true"], QComboBox[refused="true"], QDoubleSpinBox[refused="true"], QSpinBox[refused="true"],
        QLineEdit[invalid="true"], QComboBox[invalid="true"], QDoubleSpinBox[invalid="true"], QSpinBox[invalid="true"] {{
            border: 2px solid {t.status_error.border};
            background: {t.status_error.bg};
            color: {t.status_error.fg};
            padding: 3px 7px;
        }}
        QComboBox {{
            padding-right: 32px;
            min-width: 80px;
        }}
        QComboBox:focus {{
            padding-right: 31px;
        }}
        QComboBox QAbstractItemView {{
            background: {t.panel_opaque};
            border: 1px solid {t.hairline};
            border-radius: {t.radius_md}px;
            padding: 3px;
            selection-background-color: {t.accent};
            selection-color: {t.accent_contrast};
        }}
        QComboBox::drop-down {{
            subcontrol-origin: padding;
            subcontrol-position: top right;
            width: 26px;
            margin: 3px;
            border: none;
            border-radius: {t.radius_sm}px;
            background: rgba(122, 2, 25, 0.10);
        }}
        QComboBox::drop-down:hover {{
            background: rgba(122, 2, 25, 0.18);
        }}
        QComboBox::drop-down:pressed {{
            background: rgba(122, 2, 25, 0.26);
        }}
        QComboBox::drop-down:disabled {{
            background: rgba(46, 27, 32, 0.04);
        }}
        QComboBox::down-arrow {{
            image: url({arrow_down});
            width: 14px;
            height: 14px;
        }}
        QAbstractSpinBox {{
            padding-right: 28px;
            min-width: 64px;
        }}
        QAbstractSpinBox:focus {{
            padding-right: 27px;
        }}
        QAbstractSpinBox::up-button,
        QAbstractSpinBox::down-button {{
            width: 22px;
            border: none;
            border-radius: 5px;
            background: rgba(122, 2, 25, 0.10);
        }}
        QAbstractSpinBox::up-button {{
            subcontrol-origin: border;
            subcontrol-position: top right;
            margin: 4px 4px 1px 0px;
        }}
        QAbstractSpinBox::down-button {{
            subcontrol-origin: border;
            subcontrol-position: bottom right;
            margin: 1px 4px 4px 0px;
        }}
        QAbstractSpinBox::up-button:hover,
        QAbstractSpinBox::down-button:hover {{
            background: rgba(122, 2, 25, 0.18);
        }}
        QAbstractSpinBox::up-button:pressed,
        QAbstractSpinBox::down-button:pressed {{
            background: rgba(122, 2, 25, 0.26);
        }}
        QAbstractSpinBox::up-button:disabled,
        QAbstractSpinBox::down-button:disabled {{
            background: rgba(46, 27, 32, 0.04);
        }}
        QAbstractSpinBox::up-arrow {{
            image: url({arrow_up});
            width: 12px;
            height: 12px;
        }}
        QAbstractSpinBox::down-arrow {{
            image: url({arrow_down});
            width: 12px;
            height: 12px;
        }}
        QFrame#card QLineEdit,
        QFrame#card QComboBox,
        QFrame#card QDoubleSpinBox,
        QFrame#card QSpinBox {{
            background: rgba(255, 253, 250, 0.94);
        }}
        QFrame#card QLineEdit:disabled,
        QFrame#card QComboBox:disabled,
        QFrame#card QDoubleSpinBox:disabled,
        QFrame#card QSpinBox:disabled {{
            background: {t.disabled_bg};
            color: {t.disabled_text};
            border: 1px dashed rgba(46, 27, 32, 0.24);
        }}
        QHeaderView::section {{
            background: {t.glass_strong};
            border: none;
            border-bottom: 1px solid {t.hairline};
            padding: 5px 8px;
            color: {t.text_muted};
            font-size: 12px;
            font-weight: 600;
        }}
        QAbstractItemView,
        QListWidget,
        QTreeWidget,
        QTableView,
        QTableWidget {{
            background: {t.panel_opaque};
            alternate-background-color: rgba(122, 2, 25, 0.025);
            border: 1px solid {t.hairline};
            border-radius: {t.radius_md}px;
            gridline-color: {t.hairline};
        }}
        QTableWidget::item:selected,
        QTableView::item:selected,
        QListWidget::item:selected,
        QTreeWidget::item:selected {{
            background: {t.accent_soft};
            color: {t.text};
        }}
        QTabWidget::pane {{
            background: {t.glass};
            border: 1px solid {t.hairline};
            border-radius: {t.radius_lg}px;
            top: -1px;
        }}
        QTabBar::tab {{
            background: rgba(255, 253, 250, 0.56);
            border: 1px solid {t.hairline};
            border-radius: {t.radius_md}px;
            padding: 5px 12px;
            margin: 2px 4px 4px 0px;
            color: {t.text_muted};
            font-weight: 600;
        }}
        QTabBar::tab:selected {{
            background: {t.glass_strong};
            color: {t.accent};
            border-bottom: 2px solid {t.accent};
        }}
        QTabBar::tab:disabled {{
            background: rgba(255, 253, 250, 0.30);
            color: {t.disabled_text};
            border: 1px dashed rgba(46, 27, 32, 0.20);
        }}
        QTabBar::tab:selected:disabled {{
            background: rgba(255, 253, 250, 0.46);
            color: rgba(122, 2, 25, 0.44);
            border: 1px dashed rgba(122, 2, 25, 0.30);
            border-bottom: 2px dashed rgba(122, 2, 25, 0.38);
        }}
        QProgressBar {{
            background: {t.hairline};
            border: none;
            border-radius: 3px;
            text-align: center;
            min-height: 6px;
        }}
        QProgressBar::chunk {{
            background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 {t.accent}, stop:1 {t.highlight});
            border-radius: 3px;
        }}
        QCheckBox, QRadioButton {{
            background: transparent;
            spacing: 7px;
        }}
        QCheckBox:disabled, QRadioButton:disabled {{
            color: {t.disabled_text};
        }}
        QCheckBox::indicator, QRadioButton::indicator {{
            width: 15px;
            height: 15px;
            background: {t.panel_opaque};
            border: 1px solid rgba(122, 2, 25, 0.45);
        }}
        QCheckBox::indicator {{
            border-radius: {t.radius_xs}px;
        }}
        QRadioButton::indicator {{
            border-radius: {t.radius_md}px;
        }}
        QCheckBox::indicator:checked, QRadioButton::indicator:checked {{
            background-color: {t.accent};
            border: 1px solid {t.accent_pressed};
        }}
        QCheckBox::indicator:disabled, QRadioButton::indicator:disabled {{
            background: {t.disabled_bg};
            border: 1px dashed rgba(46, 27, 32, 0.36);
        }}
        QCheckBox::indicator:checked:disabled, QRadioButton::indicator:checked:disabled {{
            background-color: rgba(122, 2, 25, 0.30);
            border: 1px dashed rgba(122, 2, 25, 0.42);
        }}
        """
    )
    _apply_window_bounds_guard(app)


def _icon_candidates(icon_name: str, dev_assets_dir: Path) -> list[Path]:
    """Where an icon may live: the caller's asset folder first, then the frozen root."""
    name = Path(icon_name)
    folders = [Path(dev_assets_dir)]
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        folders.append(Path(sys._MEIPASS) / "assets")  # type: ignore[attr-defined]
    out: list[Path] = []
    for folder in folders:
        out.append(folder / name.name)
        for suffix in (".ico", ".png"):
            out.append(folder / name.with_suffix(suffix).name)
    return out


def load_app_icon(icon_name: str, dev_assets_dir: Path) -> QtGui.QIcon:
    """Build a crisp multi-size icon: every .ico frame plus the large .png if present."""
    icon = QtGui.QIcon()
    seen: set[Path] = set()
    for candidate in _icon_candidates(icon_name, dev_assets_dir):
        if candidate in seen or not candidate.is_file():
            continue
        seen.add(candidate)
        if candidate.suffix.lower() == ".ico":
            for size in QtGui.QIcon(str(candidate)).availableSizes() or [QtCore.QSize(256, 256)]:
                pixmap = QtGui.QIcon(str(candidate)).pixmap(size)
                if not pixmap.isNull():
                    icon.addPixmap(pixmap)
        else:
            icon.addFile(str(candidate))
    return icon


def set_app_icon(
    target: "QtWidgets.QApplication | QtWidgets.QWidget",
    icon_name: str,
    dev_assets_dir: Path,
    *,
    app_id: str | None = None,
) -> bool:
    """Set the window/application icon for source and frozen (PyInstaller) runs.

    The caller's asset folder is tried first -- packaged asset modules such as
    ``rapid_main_assets`` live there in a frozen build too -- then the legacy
    ``_MEIPASS/assets`` folder used by the single-file standalone builds.
    Returns whether an icon was found.
    """
    icon = load_app_icon(icon_name, dev_assets_dir)
    if icon.isNull():
        return False
    target.setWindowIcon(icon)

    if sys.platform != "win32" or not isinstance(target, QtWidgets.QApplication):
        return True

    # A stable AppUserModelID makes Windows group the taskbar button under
    # this app (with this icon) instead of the generic Python host.
    try:
        import ctypes

        identity = app_id or f"RapidPy.{Path(icon_name).stem}"
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(str(identity))  # type: ignore[attr-defined]
    except Exception:
        pass
    return True


def apply_card_shadow(widget: QtWidgets.QWidget) -> None:
    """Attach a drop shadow to a non-plot panel.

    NEVER apply to a live plot (``pg.PlotWidget``, ``GraphicsLayoutWidget``,
    ``StageScene``, ``VerticalProfileWidget``, ``WebcamWidget``) or any
    ancestor container of a live plot.
    """
    shadow = QtWidgets.QGraphicsDropShadowEffect(widget)
    shadow.setBlurRadius(34)
    shadow.setOffset(0, 10)
    shadow.setColor(QtGui.QColor(35, 25, 25, 48))
    widget.setGraphicsEffect(shadow)
