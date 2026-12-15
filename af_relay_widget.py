"""Read-only station wiring and the shared offline role editor."""

from PySide6 import QtCore, QtWidgets

from .af_relay_settings import relay_mask_bits
from .hardware_safety import HardwareSafetyError, HardwareSafetyStore, default_safety_path
from .relay_wiring import ROLE_LABELS, RelayWiring, load_relay_wiring, relay_wiring_path, save_relay_wiring
from .widgets import ContentComboBox


def wiring_words(wiring):
    return "\n".join(
        f"{label} = bits {relay_mask_bits(mask)} ({mask}), output {wiring.physical_word(mask)}" if mask else f"{label}: none"
        for label, mask in (("Axial", wiring.axial_mask), ("Transverse", wiring.transverse_mask),
                            ("IRM", wiring.irm_mask))
    ) + f"\nAll off = output {wiring.safe_off_word}. Active-low bits: {relay_mask_bits(wiring.safe_off_word)}"


class RelayRoleTable(QtWidgets.QTableWidget):
    def __init__(self, roles, parent=None, *, active_low=()):
        super().__init__(6, 3, parent)
        self.setHorizontalHeaderLabels(["Output", "Role", "Polarity"])
        self.horizontalHeader().setStretchLastSection(True)
        self.verticalHeader().hide()
        self.setEditTriggers(QtWidgets.QAbstractItemView.EditTrigger.NoEditTriggers)
        for bit, role in enumerate(roles):
            self.setItem(bit, 0, QtWidgets.QTableWidgetItem(f"Bit {bit}"))
            combo = ContentComboBox()
            combo.setAccessibleName(f"Relay bit {bit} role")
            for key, label in ROLE_LABELS.items():
                combo.addItem(label, key)
            combo.setCurrentIndex(combo.findData(role))
            self.setCellWidget(bit, 1, combo)
            polarity = ContentComboBox()
            polarity.setAccessibleName(f"Relay bit {bit} polarity")
            polarity.addItem("Engaged when output is HIGH", False)
            polarity.addItem("Engaged when output is LOW", True)
            polarity.setCurrentIndex(int(bit in active_low))
            self.setCellWidget(bit, 2, polarity)
            combo.currentIndexChanged.connect(lambda _, row=bit: self._enable_polarity(row))
            self._enable_polarity(bit)
        self.resizeColumnsToContents()
        self.setMinimumWidth(self.horizontalHeader().length() + 8)
        self.setMinimumHeight(self.horizontalHeader().sizeHint().height() + 6 * self.rowHeight(0) + 4)

    def _enable_polarity(self, bit):
        self.cellWidget(bit, 2).setEnabled(self.cellWidget(bit, 1).currentData() not in {"unused", "unknown"})

    def active_low(self):
        return tuple(bit for bit, role in enumerate(self.roles())
                     if role not in {"unused", "unknown"} and self.cellWidget(bit, 2).currentData())

    def roles(self):
        return tuple(self.cellWidget(bit, 1).currentData() for bit in range(6))


class RelayWiringSummary(QtWidgets.QWidget):
    wiring_changed = QtCore.Signal()

    def __init__(self, parent=None, *, legacy=None):
        super().__init__(parent)
        self.setObjectName("relayWiringSummary")
        self.setAttribute(QtCore.Qt.WidgetAttribute.WA_StyledBackground, True)
        self.legacy = legacy or {}
        layout = QtWidgets.QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self.summary = QtWidgets.QLabel()
        self.summary.setTextFormat(QtCore.Qt.TextFormat.PlainText)
        self.summary.setWordWrap(True)
        layout.addWidget(self.summary)
        button = QtWidgets.QPushButton("Edit wiring...")
        button.clicked.connect(self.edit)
        layout.addWidget(button, alignment=QtCore.Qt.AlignmentFlag.AlignLeft)
        self._watcher = QtCore.QFileSystemWatcher(self)
        try:
            self._watcher.addPath(str(relay_wiring_path().parent))
        except OSError:
            pass
        self._watcher.directoryChanged.connect(self.refresh)
        self.refresh()

    def showEvent(self, event):
        self.refresh()
        super().showEvent(event)

    def refresh(self):
        try:
            wiring = load_relay_wiring(self.legacy)
        except ValueError as exc:
            self.summary.setText(f"Relay wiring needs confirmation. {exc}")
            return
        roles = ", ".join(f"{bit} {ROLE_LABELS[role]}" for bit, role in enumerate(wiring.roles))
        status = (f"Confirmed by {wiring.confirmed_by or 'operator'} at {wiring.confirmed_utc}"
                  if wiring.confirmed else "Needs confirmation in the ADwin tester")
        self.summary.setText(f"{status}\n{roles}\n{wiring_words(wiring)}")

    def edit(self):
        try:
            original = load_relay_wiring(self.legacy)
        except ValueError:
            original = None
        dialog = QtWidgets.QDialog(self)
        dialog.setWindowTitle("Edit station relay wiring")
        layout = QtWidgets.QVBoxLayout(dialog)
        layout.addWidget(QtWidgets.QLabel("Save the proposed roles, then confirm them on the board in ADwin tester."))
        initial = original or RelayWiring()
        table = RelayRoleTable(initial.roles, dialog, active_low=initial.active_low)
        layout.addWidget(table)
        error = QtWidgets.QLabel()
        error.setWordWrap(True)
        layout.addWidget(error)
        buttons = QtWidgets.QDialogButtonBox(QtWidgets.QDialogButtonBox.StandardButton.Save
                                             | QtWidgets.QDialogButtonBox.StandardButton.Cancel)
        layout.addWidget(buttons)

        def save():
            try:
                proposal = RelayWiring(table.roles(), source="offline", active_low=table.active_low())
                store = HardwareSafetyStore(default_safety_path())
                with store.operation_lease():
                    if store.pending() is not None:
                        raise HardwareSafetyError("Recover the pending hardware operation before editing relay wiring.")
                    try:
                        current = load_relay_wiring(self.legacy)
                    except ValueError:
                        current = None
                    if current != original:
                        raise ValueError("Station wiring changed. Reopen Edit wiring to use the current roles.")
                    save_relay_wiring(proposal)
            except (ValueError, OSError, HardwareSafetyError) as exc:
                error.setText(str(exc))
                return
            dialog.accept()

        buttons.accepted.connect(save)
        buttons.rejected.connect(dialog.reject)
        if dialog.exec():
            self.refresh()
            self.wiring_changed.emit()
