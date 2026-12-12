"""Qt widgets and asynchronous window closeout for the shared safety lifecycle."""

import logging
import threading

from PySide6 import QtCore, QtWidgets

from .startup_closeout import CloseoutResult, PendingStatus, SafeStateResult


class SafetyBanner(QtWidgets.QFrame):
    recover_requested = QtCore.Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("safetyBanner")
        self.setStyleSheet("""
            QFrame#safetyBanner {
                background-color: #ffedd5;
                border: 1px solid #b45309;
                border-radius: 6px;
            }
            QFrame#safetyBanner QLabel { color: #7c2d12; }
        """)
        self.label = QtWidgets.QLabel()
        self.label.setTextFormat(QtCore.Qt.TextFormat.PlainText)
        self.recover_button = QtWidgets.QPushButton("Recover now")
        self.recover_button.clicked.connect(self.recover_requested)
        layout = QtWidgets.QHBoxLayout(self)
        layout.addWidget(self.label, 1)
        layout.addWidget(self.recover_button)
        self.recover_button.hide()
        self.hide()

    def show_status(self, result_or_status):
        status = result_or_status
        if isinstance(status, PendingStatus):
            visible = status.kind != "none"
            can_recover = status.kind == "own"
        elif isinstance(status, SafeStateResult):
            visible = not status.ok and status.kind != "none"
            can_recover = status.kind in ("own", "held") or (status.kind == "busy" and status.can_recover)
        else:
            visible = not status.can_close
            can_recover = status.can_recover

        self.label.setText(status.message)
        self.recover_button.setVisible(visible and can_recover)
        self.setVisible(visible)


class LifecycleRunner(QtCore.QObject):
    """Run one callable off the GUI thread and deliver its result or exception there."""

    finished = QtCore.Signal(object)
    _completed = QtCore.Signal(object)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._active = False
        self._completed.connect(self._deliver, QtCore.Qt.ConnectionType.QueuedConnection)

    def start(self, method):
        if self._active:
            return False
        self._active = True

        def run():
            try:
                result = method()
            except Exception as exc:
                result = exc
            try:
                self._completed.emit(result)
            except RuntimeError:
                pass  # The window was destroyed while the check ran.

        # A dedicated daemon thread: work queued on the shared Qt pool cannot
        # delay a safety check, and the thread never outlives the app.
        threading.Thread(target=run, name="rapidpy-safety-lifecycle", daemon=True).start()
        return True

    @QtCore.Slot(object)
    def _deliver(self, result):
        self._active = False
        self.finished.emit(result)


def ask_close_unverified(parent, message):
    """Prompt for an explicit close decision, with Cancel as the default."""
    box = QtWidgets.QMessageBox(parent)
    box.setWindowTitle("Outputs NOT verified off")
    box.setIcon(QtWidgets.QMessageBox.Icon.Warning)
    box.setTextFormat(QtCore.Qt.TextFormat.PlainText)
    box.setText(message)
    box.setInformativeText(
        "Outputs are not verified off. Select Retry to check again, or Cancel to keep this "
        "window open. If you close anyway, have the station operator verify the outputs before using the instrument."
    )
    retry = box.addButton("Retry", QtWidgets.QMessageBox.ButtonRole.AcceptRole)
    close_anyway = box.addButton("Close anyway (outputs NOT verified)", QtWidgets.QMessageBox.ButtonRole.DestructiveRole)
    cancel = box.addButton("Cancel", QtWidgets.QMessageBox.ButtonRole.RejectRole)
    box.setDefaultButton(cancel)
    box.setEscapeButton(cancel)
    box.exec()
    clicked = box.clickedButton()
    if clicked is retry:
        return "retry"
    if clicked is close_anyway:
        return "close_anyway"
    return "cancel"


class CloseoutGuard(QtCore.QObject):
    """Delegate the window's closeEvent to handle_close."""

    def __init__(self, window, lifecycle, *, banner=None, log=None):
        super().__init__(window)
        self._window = window
        self._lifecycle = lifecycle
        self._banner = banner
        self._log = log if log is not None else logging.getLogger(__name__).warning
        self._closing = False
        self._confirmed = False
        self._runner = LifecycleRunner(self)
        self._runner.finished.connect(self._closeout_finished)
        self._retry = QtCore.QTimer(self)
        self._retry.setSingleShot(True)
        self._retry.setInterval(200)
        self._retry.timeout.connect(self._run_closeout)

    def handle_close(self, event):
        if self._confirmed:
            event.accept()
            return
        event.ignore()
        if not self._closing:
            self._closing = True
            self._run_closeout()

    @QtCore.Slot()
    def _run_closeout(self):
        # Worker stop requests touch Qt objects, so they run here on the GUI
        # thread; only the output release/verification runs in the background.
        waiting = self._lifecycle.stop_workers()
        if waiting is not None:
            self._closeout_finished(waiting)
            return
        self._runner.start(lambda: self._lifecycle.closeout(workers_stopped=True))

    @QtCore.Slot(object)
    def _closeout_finished(self, result):
        if isinstance(result, Exception):
            result = CloseoutResult(False, False, f"Outputs NOT verified off. {result}")
        if result.waiting:
            if self._banner is not None:
                self._banner.show_status(result)
            self._retry.start()
            return
        if not result.can_close:
            choice = ask_close_unverified(self._window, result.message)
            if choice == "retry":
                self._run_closeout()
                return
            if choice != "close_anyway":
                self._closing = False
                if self._banner is not None:
                    self._banner.show_status(result)
                return
            self._log(f"Closing anyway. {result.message}")
        self._confirmed = True
        self._window.close()
