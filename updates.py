"""Instrument updater settings, install guard, and status bar integration."""
from collections.abc import Callable
from pathlib import Path
import sys

from PySide6 import QtCore, QtWidgets

from . import __version__
from .labupdate import UpdateConfig
from .labupdate.qt import CheckUpdatesButton, Updater

REPO = "Institute-for-Rock-Magnetism/RAPID"
# Paste the minisign/Tauri public key here before the first signed release.
PUBLIC_KEY = ""


def update_config(*, vrm: bool = False, app: str | None = None, app_name: str | None = None,
                  repo: str = REPO) -> UpdateConfig:
    """`app`/`app_name` give a module its own update identity and `repo` its release feed."""
    if app is None:
        app = "vrm_logger" if vrm else "rapid_main"
    if app_name is None:
        app_name = "RapidPy VRM Logger" if vrm else "RAPID"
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
        check_only = not allow_install or managed or _is_onefile()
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


def add_update_button(window, config, *, busy_reason, allow_install: bool = False,
                      version: str | None = None) -> InstrumentUpdater:
    """`version` is the app's own release version; the suite version is the default."""
    updater = InstrumentUpdater(
        config, version or __version__, window, busy_reason=busy_reason, allow_install=allow_install,
    )
    status_bar = window.statusBar()
    status_bar.addPermanentWidget(CheckUpdatesButton(updater, parent=status_bar))
    return updater
