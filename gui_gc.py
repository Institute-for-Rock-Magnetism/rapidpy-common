"""Run Python's cyclic garbage collector only on the Qt GUI thread.

CPython runs automatic cyclic collection in whichever thread happens to cross
the allocation threshold.  In a Qt application that thread is often a worker
(a queue command, a measurement run, a ``ThreadPoolExecutor``).  If the cycle
being freed holds Python-owned Qt objects - a closed pyqtgraph plot, a dialog,
a widget whose slot references itself - Shiboken destroys the C++ object on
that worker thread.  Qt widgets and graphics items must only be destroyed on
the GUI thread, so the process dies with an access violation or abort while
the worker is in unrelated code (the stack shows "Garbage-collecting").

``install`` turns automatic collection off and replaces it with a GUI-thread
timer that collects the same generations the interpreter would have collected,
so cyclic Qt garbage is always destroyed where it was created.  ``collect_due``
is the same check without Qt, for callers (such as the test runner) that own
the main thread between units of work.
"""
from __future__ import annotations

import gc
import threading

DEFAULT_INTERVAL_MS = 250

_collector = None


def collect_due() -> int:
    """Collect each generation whose allocation count passed its threshold.

    Must run on the GUI (main) thread.  Returns the number of unreachable
    objects found, like ``gc.collect``.
    """
    if threading.current_thread() is not threading.main_thread():
        raise RuntimeError('GUI-thread garbage collection was called from a worker thread.')
    counts, thresholds = gc.get_count(), gc.get_threshold()
    found = 0
    if thresholds[0] and counts[0] > thresholds[0]:
        found += gc.collect(0)
        if counts[1] > thresholds[1]:
            found += gc.collect(1)
            if counts[2] > thresholds[2]:
                found += gc.collect(2)
    return found


def disable_automatic_collection() -> None:
    """Stop the interpreter collecting on whichever thread allocates next."""
    gc.disable()


def install(app=None, *, interval_ms: int = DEFAULT_INTERVAL_MS):
    """Collect garbage only on the GUI thread of ``app`` (idempotent).

    Call once after the ``QApplication`` exists and before worker threads
    start.  Automatic collection stays off for the rest of the process: worker
    threads can outlive the event loop, and interpreter shutdown still runs its
    own final collection on the main thread.
    """
    global _collector
    from PySide6 import QtCore

    app = app or QtCore.QCoreApplication.instance()
    if app is None:
        raise RuntimeError('Create the QApplication before installing GUI-thread garbage collection.')
    if threading.current_thread() is not threading.main_thread():
        raise RuntimeError('GUI-thread garbage collection must be installed from the GUI thread.')
    if _collector is not None and _collector.app is app:
        return _collector
    _collector = _GuiThreadCollector(app, interval_ms)
    return _collector


def installed() -> bool:
    return _collector is not None and _collector.timer.isActive() and not gc.isenabled()


class _GuiThreadCollector:
    def __init__(self, app, interval_ms):
        from PySide6 import QtCore

        self.app = app
        self.timer = QtCore.QTimer(app)
        self.timer.setInterval(int(interval_ms))
        self.timer.timeout.connect(collect_due)
        app.aboutToQuit.connect(self.stop)
        disable_automatic_collection()
        self.timer.start()

    def stop(self):
        """Stop the timer at quit; collect what the GUI thread left behind."""
        global _collector
        self.timer.stop()
        gc.collect()
        if _collector is self:
            _collector = None
