"""Instrument updater settings, install guard, and the version button every app shows."""
from collections.abc import Callable
from pathlib import Path
import sys

from PySide6 import QtCore, QtGui, QtWidgets

from . import __version__
from .labupdate import UpdateConfig
from .labupdate.qt import CheckUpdatesButton, Updater
from .labupdate.state import button_view

ORGANIZATION = "Institute-for-Rock-Magnetism"
REPO = f"{ORGANIZATION}/RAPID"
# Paste the minisign/Tauri public key here before the first signed release.
# Without it every build only checks: it reports a release and links to it.
PUBLIC_KEY = ""


def update_config(app: str = "rapid_main", app_name: str = "RAPID") -> UpdateConfig:
    """RAPID Main reads the suite's releases; a module reads its own repository's."""
    repo = REPO if app == "rapid_main" else f"{ORGANIZATION}/rapidpy-{app.replace('_', '-')}"
    return UpdateConfig(app_name, repo, PUBLIC_KEY, settings_org="RAPID", settings_app=f"RapidPy-{app}")


def _is_onefile() -> bool:
    if not getattr(sys, "frozen", False):
        return False
    runtime = getattr(sys, "_MEIPASS", None)
    if runtime is None:
        return True
    executable = Path(sys.executable).resolve()
    bundle_root = executable.parent
    if sys.platform == "darwin":
        bundle_root = next((p for p in executable.parents if p.suffix == ".app"), bundle_root)
    return not Path(runtime).resolve().is_relative_to(bundle_root)


class _InstallProgress(QtWidgets.QProgressDialog):
    def __init__(self, parent):
        super().__init__("Installing update…", "", 0, 0, parent)
        self.setCancelButton(None)
        self.setWindowFlag(QtCore.Qt.WindowType.WindowCloseButtonHint, False)
        self.setWindowModality(QtCore.Qt.WindowModality.ApplicationModal)

    def reject(self):
        pass

    def closeEvent(self, event):
        event.ignore()


class InstrumentUpdater(Updater):
    def __init__(
        self, config, version, parent=None, *, busy_reason: Callable[[], str | None],
        confirm=None, notify=None, allow_install: bool = True, show_progress: bool = True, **kwargs,
    ):
        # Only the station installer can switch a versioned installation.
        root = Path(sys.executable).resolve().parent
        managed = (getattr(sys, "frozen", False) and root.parent.name == "versions"
                   and (root / "build_manifest.json").is_file())
        check_only = not allow_install or managed or _is_onefile() or not config.pubkey.strip()
        self.check_only = check_only
        if check_only:
            kwargs["root"] = None
        super().__init__(config, version, parent, **kwargs)
        if check_only:
            # The vendored constructor treats None as a request to auto-detect.
            self.root = None
        if not self.prefs.contains("updates/auto_download"):
            self.prefs.setValue("updates/auto_download", False)

        self._busy_reason = busy_reason
        self._confirm = confirm if confirm is not None else self._confirm_install
        self._notify = notify if notify is not None else self._notify_postponed
        self._dialog_parent = parent if isinstance(parent, QtWidgets.QWidget) else None
        self._progress_dialog = None
        if show_progress:
            self.stateChanged.connect(self._show_install_progress)

    @property
    def auto_download(self):
        return not self.check_only and super().auto_download

    def _support_reason(self):
        # A check-only copy never replaces itself, so nothing about the
        # installation can stop it from reporting what has been released.
        return ("", "") if self.check_only else super()._support_reason()

    def _start_scheduler(self):
        if self.check_only and not getattr(sys, "frozen", False):
            self._started = True  # source checkouts check only when asked
            return
        super()._start_scheduler()

    @QtCore.Slot()
    def download(self):
        """A check-only copy opens the release page instead of downloading."""
        if not self.check_only:
            super().download()
        elif self.state.status == "available":
            QtGui.QDesktopServices.openUrl(QtCore.QUrl(self.config.download_page))

    @QtCore.Slot()
    def install(self):
        if self.state.status != "ready":
            return super().install()
        reason = self._busy_reason()
        if reason:
            self._notify(reason)
            return
        if not self._confirm(self.state.info.version):
            return
        reason = self._busy_reason()
        if reason:
            self._notify(reason)
            return
        super().install()

    def _confirm_install(self, version: str) -> bool:
        yes = QtWidgets.QMessageBox.StandardButton.Yes
        no = QtWidgets.QMessageBox.StandardButton.No
        return QtWidgets.QMessageBox.question(
            self._dialog_parent, "Install update",
            f"Install v{version.removeprefix('v')}? {self.config.app_name} will close and restart.",
            yes | no, no,
        ) == yes

    def _notify_postponed(self, reason: str):
        QtWidgets.QMessageBox.information(self._dialog_parent, "Update postponed", reason)

    def _show_install_progress(self, state):
        if state.status == "installing":
            if self._progress_dialog is None:
                self._progress_dialog = _InstallProgress(self._dialog_parent)
            self._progress_dialog.show()
        elif self._progress_dialog is not None:
            self._progress_dialog.hide()

    @QtCore.Slot(object)
    def _result(self, event):
        if event[0] == "installed" and self._progress_dialog is not None:
            # Release modality as Qt starts closing the application's windows.
            self._progress_dialog.hide()
        super()._result(event)
        if self.check_only and event[0] == "found" and self.state.status == "available":
            # Shown once as "What's new" after the station installer switches versions.
            self.prefs.setValue("updates/pending_version", self.state.info.version)
            self.prefs.setValue("updates/pending_notes", self.state.info.notes)


class VersionButton(CheckUpdatesButton):
    """The running version and the update arrows in one button, as in the U-Pb apps."""

    def __init__(self, updater, parent=None):
        super().__init__(updater, parent=parent)
        self.setStyleSheet("""
            QToolButton#CheckUpdatesButton { background-color: palette(button); color: palette(button-text);
                border: 1px solid palette(mid); border-radius: 6px; padding: 0px; margin: 0px; }
            QToolButton#CheckUpdatesButton:hover { background-color: palette(midlight); }
            QToolButton#CheckUpdatesButton:focus { border: 1px solid palette(highlight); }
        """)
        self.popover.auto.setVisible(not updater.check_only)
        self._paint_popups_opaque()

    def _paint_popups_opaque(self):
        """The glass themes make every widget transparent, which these popups would paint black."""
        label = self.popover.status
        label.ensurePolished()
        text = label.palette().color(QtGui.QPalette.ColorRole.WindowText)
        surface = "#fffaf5" if text.lightness() < 128 else "#2b2326"
        for popup in (self.popover, self.whats_new_card):
            name = type(popup).__name__
            popup.setObjectName(name)
            base = popup.styleSheet().split("/* surface */")[0]
            popup.setStyleSheet(f"{base}/* surface */ QFrame#{name} {{ background-color: {surface}; "
                                f"border: 1px solid #cdb9b4; border-radius: 0px; }}")

    def _changed(self, state):
        super()._changed(state)
        self.setText(f"v{self.updater.version.removeprefix('v')}")
        self.setFixedSize(self.fontMetrics().horizontalAdvance(self.text()) + 38,
                          max(22, self.fontMetrics().height() + 6))
        view = button_view(state, self.updater.version, self.updater.auto_download)
        self.setToolTip(f"Check for updates\n{self.updater.config.app_name} {self.text()}"
                        + ("" if state.status == "idle" else f"\n{view.text}"))
        if self.updater.check_only and view.action == "download":
            self.popover.action.setText("Open download page")

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() == QtCore.QEvent.Type.FontChange:
            self._changed(self.updater.state)
        elif event.type() == QtCore.QEvent.Type.PaletteChange and hasattr(self, "popover"):
            self._paint_popups_opaque()

    def paintEvent(self, event):
        option = QtWidgets.QStyleOptionToolButton()
        self.initStyleOption(option)
        option.text = ""
        painter = QtWidgets.QStylePainter(self)
        painter.drawComplexControl(QtWidgets.QStyle.ComplexControl.CC_ToolButton, option)
        color = self.palette().color(QtGui.QPalette.ColorRole.ButtonText)
        painter.setPen(color)
        painter.drawText(QtCore.QRect(8, 0, self.width() - 33, self.height()),
                         QtCore.Qt.AlignmentFlag.AlignVCenter | QtCore.Qt.AlignmentFlag.AlignLeft, self.text())
        painter.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing)
        painter.save()
        painter.translate(self.width() - 15, self.height() / 2)
        painter.rotate(self._angle)
        painter.setPen(QtGui.QPen(color, 1.6, QtCore.Qt.PenStyle.SolidLine, QtCore.Qt.PenCapStyle.RoundCap))
        for rotation in (0, 180):
            painter.save()
            painter.rotate(rotation)
            painter.drawArc(QtCore.QRectF(-6, -6, 12, 12), 20 * 16, 140 * 16)
            painter.drawPolyline(QtGui.QPolygonF([QtCore.QPointF(-7, -5), QtCore.QPointF(-5.6, -2),
                                                  QtCore.QPointF(-2.5, -3.5)]))
            painter.restore()
        painter.restore()
        if self.property("badge"):
            painter.setPen(QtGui.QPen(self.palette().color(QtGui.QPalette.ColorRole.Window), 1.2))
            painter.setBrush(self.palette().brush(QtGui.QPalette.ColorRole.Highlight))
            painter.drawEllipse(QtCore.QPointF(self.width() - 6, 6), 3.5, 3.5)


def add_update_button(window, config, *, busy_reason=lambda: None, allow_install: bool = False,
                      version: str | None = None, layout: QtWidgets.QBoxLayout | None = None) -> InstrumentUpdater:
    """Add the button to the status bar, or to `layout` in a window without one.

    `version` is the app's own release version; the suite version is the default.
    """
    updater = InstrumentUpdater(
        config, version or __version__, window, busy_reason=busy_reason, allow_install=allow_install,
    )
    if layout is None:
        status_bar = window.statusBar()
        status_bar.addPermanentWidget(VersionButton(updater, status_bar))
        if not status_bar.isSizeGripEnabled():
            status_bar.setContentsMargins(0, 0, 8, 0)
    else:
        layout.addWidget(VersionButton(updater, window), 0, QtCore.Qt.AlignmentFlag.AlignTop)
    return updater


def start_module_updates(window, app: str, app_name: str, version: str, *, busy_reason=lambda: None,
                         layout=None) -> InstrumentUpdater:
    """Give a module app its version button and start its checks. Call after show().

    Check only: on the station the installer switches versions.
    """
    from . import gui_gc

    # The check runs Python on a worker thread, which must never free Qt objects.
    gui_gc.install()
    updater = add_update_button(window, update_config(app, app_name), busy_reason=busy_reason,
                                version=version, layout=layout)
    updater.start()
    return updater
