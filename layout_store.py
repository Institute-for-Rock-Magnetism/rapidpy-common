"""Atomic JSON layout persistence, strict validation, and screen clamping."""

from __future__ import annotations

from collections.abc import Callable, Sequence
import json
import math
from pathlib import Path

from PySide6 import QtCore, QtGui, QtWidgets

LAYOUT_VERSION = 2
TABBED_VERSION = 4

_REQUIRED_SLOTS = frozenset(("left", "right"))
_REQUIRED_SPLITS = frozenset(("columns", "left", "right"))


def _valid_geometry_rect(rect: object) -> bool:
    return (
        isinstance(rect, list)
        and len(rect) == 4
        and all(type(value) is int and abs(value) < 1_000_000 for value in rect)
        and 0 < rect[2] <= 65535
        and 0 < rect[3] <= 65535
    )


def validate_layout_record(
    record: object,
    *,
    card_keys: Sequence[str],
    tab_specs: dict[str, Sequence[str] | range] | None = None,
    max_per_col: int = 2,
) -> bool:
    """Return True iff *record* is a complete, valid v2 layout record."""
    if not isinstance(record, dict):
        return False
    if type(record.get("version")) is not int or record["version"] != LAYOUT_VERSION:
        return False

    expected_keys = list(card_keys)
    expected_set = set(expected_keys)
    if len(expected_set) != len(expected_keys) or not expected_keys:
        return False

    slots = record.get("slots")
    if not isinstance(slots, dict) or set(slots.keys()) != _REQUIRED_SLOTS:
        return False
    if not all(isinstance(column, list) and 1 <= len(column) <= max_per_col for column in slots.values()):
        return False
    if not all(isinstance(key, str) for column in slots.values() for key in column):
        return False
    if sorted(slots["left"] + slots["right"]) != sorted(expected_keys):
        return False

    splits = record.get("splits")
    if not isinstance(splits, dict) or set(splits.keys()) != _REQUIRED_SPLITS:
        return False
    if not all(
        type(value) in (float, int) and math.isfinite(value) and 0 < value < 1
        for value in splits.values()
    ):
        return False

    collapsed = record.get("collapsed")
    if not isinstance(collapsed, dict) or set(collapsed.keys()) != expected_set:
        return False
    if not all(type(value) is bool for value in collapsed.values()):
        return False
    if type(record.get("side_collapsed")) is not bool:
        return False

    if not _valid_geometry_rect(record.get("geometry")):
        return False
    if type(record.get("maximized")) is not bool:
        return False

    if tab_specs is not None:
        tabs = record.get("tabs")
        if not isinstance(tabs, dict) or set(tabs.keys()) != set(tab_specs.keys()):
            return False
        for name, allowed in tab_specs.items():
            value = tabs[name]
            if isinstance(allowed, range):
                if type(value) is not int or value not in allowed:
                    return False
            else:
                if type(value) is not str or value not in allowed:
                    return False

    return True


def load_layout(
    path: Path,
    *,
    card_keys: Sequence[str],
    tab_specs: dict[str, Sequence[str] | range] | None = None,
) -> dict | None:
    """Load and validate the ``layout`` record from *path*; return None on any error."""
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict):
        return None
    record = raw.get("layout")
    if not validate_layout_record(record, card_keys=card_keys, tab_specs=tab_specs):
        return None
    return record


def load_tabbed_layout(path: Path, workspaces: dict, *, upgrade: Callable[[dict], None] | None = None) -> dict | None:
    """Validate the entire set before restoring even one tab or the geometry."""
    data = _read_existing_json_dict(Path(path))
    record = data.get("layout") if data else None
    if (not isinstance(record, dict) or type(record.get("version")) is not int
            or record["version"] != TABBED_VERSION
            or not _valid_geometry_rect(record.get("geometry"))
            or type(record.get("maximized")) is not bool
            or not isinstance(record.get("selected"), str) or record["selected"] not in workspaces):
        return None
    states = record.get("workspaces")
    if not isinstance(states, dict) or states.keys() != workspaces.keys():
        return None
    if upgrade is not None:
        upgrade(states)
    if not all(space.valid_state(states[key]) for key, space in workspaces.items()):
        return None
    return record


def _read_existing_json_dict(path: Path) -> dict | None:
    """Read an existing JSON dict from *path*; return {} if missing/corrupt, None on OSError."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return {}
    except OSError:
        return None
    return raw if isinstance(raw, dict) else {}


def _atomic_write_json(path: Path, payload: dict) -> bool:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
    except OSError:
        return False
    output = QtCore.QSaveFile(str(path))
    if not output.open(QtCore.QIODevice.OpenModeFlag.WriteOnly):
        return False
    data = json.dumps(payload, indent=2).encode("utf-8")
    if output.write(data) != len(data):
        output.cancelWriting()
        return False
    return bool(output.commit())


def save_layout(path: Path, record: dict, *, legacy_keys: Sequence[str] = ()) -> bool:
    """Atomically merge *record* under ``layout`` in *path*, preserving sibling keys."""
    target = Path(path)
    payload = _read_existing_json_dict(target)
    if payload is None:
        return False
    for key in (*legacy_keys, "layout"):
        payload.pop(key, None)
    if record:
        payload["layout"] = record
    return _atomic_write_json(target, payload)


def clear_layout(path: Path, *, legacy_keys: Sequence[str] = ()) -> bool:
    """Atomically remove ``layout`` and *legacy_keys* from *path*, preserving sibling keys."""
    target = Path(path)
    if not target.exists():
        return True
    payload = _read_existing_json_dict(target)
    if payload is None:
        return False
    for key in (*legacy_keys, "layout"):
        payload.pop(key, None)
    return _atomic_write_json(target, payload)


NO_MAXIMUM = 16777215  # Qt's QWIDGETSIZE_MAX


def allow_maximize(window: QtWidgets.QWidget) -> None:
    """Give *window* no maximum size, so it can be maximized.

    On Windows, a window that has any maximum size when it opens, even the
    whole work area, loses its Maximize button and title-bar double-click.
    Keep windows compact with ``resize`` instead.
    """
    window.setMaximumSize(NO_MAXIMUM, NO_MAXIMUM)


def keep_frame_inside(window: QtWidgets.QWidget, area: QtCore.QRect) -> None:
    """Keep the whole window, title bar included, inside *area*.

    Qt's ``resize`` and ``setGeometry`` take the size and place of the inside
    of a window. Only ``move`` includes the title bar.
    """
    frame = window.frameGeometry()
    max_width = max(1, area.width() - (frame.width() - window.width()))
    max_height = max(1, area.height() - (frame.height() - window.height()))
    if window.minimumWidth() > max_width or window.minimumHeight() > max_height:
        window.setMinimumSize(min(window.minimumWidth(), max_width), min(window.minimumHeight(), max_height))
    window.resize(
        min(window.width(), max_width),
        min(window.height(), max_height),
    )
    frame = window.frameGeometry()
    # The top and left edges win when a window can't shrink enough, so its buttons stay in reach.
    target = QtCore.QPoint(
        max(area.left(), min(frame.left(), area.right() - frame.width() + 1)),
        max(area.top(), min(frame.top(), area.bottom() - frame.height() + 1)),
    )
    if target != frame.topLeft():
        window.move(window.pos() + target - frame.topLeft())


def clamp_window_to_screen(
    window: QtWidgets.QWidget,
    fallback_screen: QtGui.QScreen | None = None,
    *,
    screen: QtGui.QScreen | None = None,
) -> None:
    """Keep *window* inside a visible screen without shrinking a valid restored size."""
    frame = window.frameGeometry()

    def overlap(candidate: QtGui.QScreen) -> int:
        intersection = frame.intersected(candidate.availableGeometry())
        return intersection.width() * intersection.height()

    if screen is None:
        screen = max(QtGui.QGuiApplication.screens(), key=overlap, default=None)
        if screen is None or not overlap(screen):
            screen = fallback_screen or window.screen() or QtGui.QGuiApplication.primaryScreen()
    if screen is None or window.isMaximized() or window.isFullScreen():
        return

    keep_frame_inside(window, screen.availableGeometry())


def restore_window_geometry(
    window: QtWidgets.QWidget,
    record: dict | None,
    preferred: tuple[int, int],
    *,
    min_size: tuple[int, int] = (680, 560),
) -> bool:
    """Apply saved geometry from *record* (or preferred size), clamped to screen.

    Marks ``window`` with ``_rapidpy_layout_managed = True`` so the shared
    window bounds guard clamps instead of overriding restored geometry.
    """
    window.setProperty("_rapidpy_layout_managed", True)
    # An explicit minimum overrides the layout hint, including pinned safety actions.
    window.ensurePolished()
    min_size = (max(min_size[0], window.minimumSizeHint().width()), min_size[1])
    screen = window.screen() or QtGui.QGuiApplication.primaryScreen()
    if screen is not None:
        area = screen.availableGeometry()
        window.setMinimumSize(min(min_size[0], area.width()), min(min_size[1], area.height()))
        window.resize(
            min(int(preferred[0]), round(area.width() * 0.92)),
            min(int(preferred[1]), round(area.height() * 0.90)),
        )
    else:
        window.setMinimumSize(int(min_size[0]), int(min_size[1]))
        window.resize(int(preferred[0]), int(preferred[1]))

    if (
        isinstance(record, dict)
        and _valid_geometry_rect(record.get("geometry"))
        and type(record.get("maximized")) is bool
    ):
        x, y, w, h = record["geometry"]
        window.setGeometry(x, y, w, h)
        clamp_window_to_screen(window, window.screen())
        if record["maximized"]:
            window.setWindowState(QtCore.Qt.WindowState.WindowMaximized)
        return True

    clamp_window_to_screen(window, window.screen())
    return False
