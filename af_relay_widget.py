"""Six-bit relay mask editor shared by the station settings and AF tools."""

from PySide6 import QtCore, QtWidgets

from .af_relay_settings import relay_mask_bits


class RelayMaskControl(QtWidgets.QWidget):
    valueChanged = QtCore.Signal(int)

    def __init__(self, coil: str, default: int, *, stacked: bool = False):
        super().__init__()
        self._coil = coil
        layout = QtWidgets.QVBoxLayout(self) if stacked else QtWidgets.QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(4)
        bit_row = QtWidgets.QHBoxLayout()
        bit_row.setSpacing(4)
        layout.addLayout(bit_row)
        self._bits = []
        for bit in range(6):
            box = QtWidgets.QCheckBox(str(bit))
            box.setAccessibleName(f"{coil} AF relay bit {bit}")
            box.toggled.connect(self._update)
            self._bits.append(box)
            bit_row.addWidget(box)
        if stacked:
            bit_row.addStretch()
        self._readout = QtWidgets.QLabel()
        layout.addWidget(self._readout)
        if not stacked:
            layout.addStretch()
        self.setValue(default)

    def value(self) -> int:
        return sum(1 << bit for bit, box in enumerate(self._bits) if box.isChecked())

    def setValue(self, mask: int) -> None:
        mask = mask if type(mask) is int and 0 <= mask <= 63 else 0
        for bit, box in enumerate(self._bits):
            with QtCore.QSignalBlocker(box):
                box.setChecked(bool(mask & (1 << bit)))
        self._update()

    def _update(self) -> None:
        mask = self.value()
        self._readout.setText(f"{self._coil}: bits {relay_mask_bits(mask)} (word {mask})")
        self.valueChanged.emit(mask)
