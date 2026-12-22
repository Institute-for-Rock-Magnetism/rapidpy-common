"""Checked MCC Universal Library calls used by the legacy ARM bias circuit.

Signatures/constants are from VB6/CBW.BAS and frmMCC.frm. Loading/probing
never configures a port or writes an output. Drivers must be installed by the lab.
"""
import ctypes
from ctypes.util import find_library
import math
import os
import struct
import threading
import time


class MccError(RuntimeError):
    pass


BADBOARD = 1
WRONGDIGCONFIG = 42
BIP10VOLTS = 1
DIGITALINFO, DICURVAL = 3, 7  # cbGetConfig: "Current value of outputs"
AUXPORT = 1
# The USB-230 series has one analog range, +/-10 V (UL User's Guide, USB-230 Series).
# The VB6 INI still names the old PCI board's 0-10 V range for these channels.
BIPOLAR_ONLY = ("USB-231", "USB-234")

# USB-234 wiring: channel number, screw-terminal pin, and VB6 role.
USB234_DIGITAL_OUTPUTS = (
    (0, 17, "ARM coil relay (ARMSet)"),
    (1, 18, "IRM fire trigger (IRMFire)"),
    (2, 19, "Degausser cooling air (DegausserToggle)"),
    (3, 20, "IRM trim control (IRMTrim)"),
    (4, 21, "Unassigned in VB6"),
    (5, 22, "Vacuum pump (MotorToggle)"),
    (6, 23, "Rod vacuum valve (VacuumToggleA)"),
    (7, 24, "VacuumToggleB (declared, unused)"),
)
USB234_ANALOG_OUTPUTS = (
    (0, 14, "ARM DC bias setpoint (ARMVoltageOut)"),
    (1, 15, "IRM charge setpoint (IRMVoltageOut)"),
)

def slept_seconds() -> float:
    """How long this PC has slept since it started. A USB board loses its setup during sleep."""
    if os.name != "nt":
        return 0.
    kernel = ctypes.windll.kernel32
    kernel.GetTickCount64.restype = ctypes.c_ulonglong
    awake = ctypes.c_ulonglong()  # 100 ns units, excluding sleep
    if not kernel.QueryUnbiasedInterruptTime(ctypes.byref(awake)):
        return 0.
    return kernel.GetTickCount64() / 1e3 - awake.value / 1e7


_registrations = {}
_registration_lock = threading.Lock()


def list_usb234(*, ul=None, interface=None) -> list[tuple[str, int]]:
    """Return (serial number, InstaCal board number or -1) of each connected USB-234.

    This only reads the USB device list. It never registers a board, because that
    can return outputs another app is driving to input mode.
    """
    if ul is None:
        try:
            from mcculw import ul
            from mcculw.enums import InterfaceType
        except (ImportError, OSError) as exc:
            raise MccError("The MCC driver is not installed. Install MCC InstaCal.") from exc
        interface = InterfaceType.USB
    try:
        return [(str(device.unique_id), int(ul.get_board_number(device)))
                for device in ul.get_daq_device_inventory(interface)
                if device.product_name == "USB-234"]
    except ul.ULError as exc:
        raise MccError(f"Could not list MCC boards: {exc}") from exc


def register_usb234(board: int, *, ul=None, interface=None) -> bool:
    """Give the one connected USB-234 the configured board number.

    InstaCal normally does this. Without an InstaCal entry the Universal Library
    knows no board at all. The registration stays until the process ends, because
    registering again can return driven outputs to input mode, which pulses them.
    Returns False when no single unregistered USB-234 is available.
    """
    with _registration_lock:
        if board in _registrations:
            return False  # Already registered here, so a probe failure has another cause.
        if ul is None:
            try:
                from mcculw import ul
                from mcculw.enums import InterfaceType
            except (ImportError, OSError):
                return False
            interface = InterfaceType.USB
        try:
            devices = [device for device in ul.get_daq_device_inventory(interface)
                       if device.product_name == "USB-234"]
            if len(devices) != 1 or ul.get_board_number(devices[0]) >= 0:
                return False
            ul.create_daq_device(board, devices[0])
        except ul.ULError as exc:
            raise MccError(f"Could not register the USB-234 as MCC board {board}: {exc}") from exc
        _registrations[board] = devices[0].unique_id
        return True


class MccDaq:
    simulated = False

    def __init__(self, board: int, *, dll=None):
        if not isinstance(board, int) or board < 0:
            raise ValueError("An explicit MCC board number is required.")
        self.board = board
        native = dll is None
        if native:
            if os.name != "nt":
                raise MccError("MCC Universal Library requires Windows.")
            name = "cbw64.dll" if struct.calcsize("P") == 8 else "cbw32.dll"
            try:
                dll = ctypes.WinDLL(find_library(name) or name)
            except OSError as exc:
                raise MccError(f"Cannot load {name}; install the matching MCC Universal Library driver.") from exc
            signatures = {
                "cbGetBoardName": [ctypes.c_int, ctypes.c_char_p],
                "cbFromEngUnits": [ctypes.c_int, ctypes.c_int, ctypes.c_float, ctypes.POINTER(ctypes.c_ushort)],
                "cbAOut": [ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_ushort],
                "cbAIn": [ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.POINTER(ctypes.c_ushort)],
                "cbToEngUnits": [ctypes.c_int, ctypes.c_int, ctypes.c_ushort, ctypes.POINTER(ctypes.c_float)],
                "cbDConfigBit": [ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int],
                "cbDBitOut": [ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_ushort],
                "cbDBitIn": [ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.POINTER(ctypes.c_ushort)],
                "cbGetConfig": [ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.POINTER(ctypes.c_int)],
            }
            for function, args in signatures.items():
                getattr(dll, function).argtypes = args
                getattr(dll, function).restype = ctypes.c_int
        self.dll = dll
        self._configured_bits = set()
        self._slept = slept_seconds()
        self._scan_buffer = None
        try:
            self.board_name = self.probe()
        except MccError:
            if not native or not register_usb234(board):
                raise
            self.board_name = self.probe()

    def _range(self, voltage_range: int) -> int:
        return BIP10VOLTS if self.board_name.startswith(BIPOLAR_ONLY) else voltage_range

    @staticmethod
    def _checked(operation, result):
        if int(result) != 0:
            raise MccError(f"{operation} failed with MCC status {int(result)}.")

    def probe(self):
        name = ctypes.create_string_buffer(256)
        self._checked("cbGetBoardName", self.dll.cbGetBoardName(self.board, name))
        value = name.value.decode("ascii", errors="replace").strip()
        if not value:
            raise MccError("MCC board probe returned an empty board name.")
        return value

    def analog_output(self, channel: int, voltage: float, voltage_range: int):
        if channel < 0 or not math.isfinite(float(voltage)) or not 0 <= voltage <= 10:
            raise ValueError("MCC DAC channel and voltage must be configured within 0..10 V.")
        voltage_range = self._range(voltage_range)
        raw = ctypes.c_ushort()
        self._checked("cbFromEngUnits", self.dll.cbFromEngUnits(self.board, voltage_range, float(voltage), ctypes.byref(raw)))
        self._checked("cbAOut", self.dll.cbAOut(self.board, channel, voltage_range, raw.value))
        return raw.value

    def digital_output(self, port: int, bit: int, high: bool):
        if port < 0 or bit < 0:
            raise ValueError("MCC digital port and bit must be configured.")
        slept = slept_seconds()
        if slept - self._slept > 1:  # The board woke with every line back in input mode.
            self._configured_bits.clear()
            self._slept = slept
        if (port, bit) not in self._configured_bits:
            self._checked("cbDConfigBit", self.dll.cbDConfigBit(self.board, port, bit, 1))
            self._configured_bits.add((port, bit))
        self._checked("cbDBitOut", self.dll.cbDBitOut(self.board, port, bit, int(bool(high))))

    def analog_input(self, channel: int, voltage_range: int):
        if channel < 0:
            raise ValueError("MCC ADC channel must be configured.")
        voltage_range = self._range(voltage_range)
        raw = ctypes.c_ushort()
        voltage = ctypes.c_float()
        self._checked("cbAIn", self.dll.cbAIn(self.board, channel, voltage_range, ctypes.byref(raw)))
        self._checked("cbToEngUnits", self.dll.cbToEngUnits(self.board, voltage_range, raw.value, ctypes.byref(voltage)))
        if not math.isfinite(voltage.value):
            raise MccError("MCC ADC conversion returned a non-finite voltage.")
        return float(voltage.value)

    def digital_input(self, port: int, bit: int):
        """Read an existing bit without configuring it or changing its direction.

        Some boards refuse cbDBitIn on a bit set to output. For a bit this
        controller drives, the driver's record of the current outputs is read
        instead. It shows what the board was last told, not the pin voltage.
        """
        if type(port) is not int or type(bit) is not int or port < 0 or bit < 0:
            raise ValueError('MCC digital port and bit must be explicit nonnegative integers.')
        value = ctypes.c_ushort()
        result = int(self.dll.cbDBitIn(self.board, port, bit, ctypes.byref(value)))
        if result == WRONGDIGCONFIG and port == AUXPORT and (port, bit) in self._configured_bits:
            outputs = ctypes.c_int()
            self._checked('cbGetConfig', self.dll.cbGetConfig(
                DIGITALINFO, self.board, 0, DICURVAL, ctypes.byref(outputs)))
            return (outputs.value >> bit) & 1
        self._checked('cbDBitIn', result)
        if value.value not in (0, 1):
            raise MccError('MCC bit readback is not binary.')
        return int(value.value)

    def release_digital_output(self, port: int, bit: int):
        """Return a driven bit to input mode."""
        self._checked("cbDConfigBit", self.dll.cbDConfigBit(self.board, port, bit, 2))
        self._configured_bits.discard((port, bit))

    def _scan_api(self):
        if not isinstance(self.dll, ctypes.WinDLL if os.name == "nt" else ctypes.CDLL):
            return  # Injected test libraries use the same signatures.
        pointer = ctypes.POINTER
        signatures = {
            "cbWinBufAlloc": ([ctypes.c_long], ctypes.c_void_p),
            "cbAInScan": ([ctypes.c_int] * 3 + [ctypes.c_long, pointer(ctypes.c_long),
                          ctypes.c_int, ctypes.c_void_p, ctypes.c_int], ctypes.c_int),
            "cbGetIOStatus": ([ctypes.c_int, pointer(ctypes.c_short), pointer(ctypes.c_long),
                               pointer(ctypes.c_long), ctypes.c_int], ctypes.c_int),
            "cbStopIOBackground": ([ctypes.c_int, ctypes.c_int], ctypes.c_int),
            "cbWinBufToArray": ([ctypes.c_void_p, pointer(ctypes.c_ushort),
                                 ctypes.c_long, ctypes.c_long], ctypes.c_int),
            "cbWinBufFree": ([ctypes.c_void_p], ctypes.c_int),
        }
        for name, (args, result) in signatures.items():
            function = getattr(self.dll, name)
            function.argtypes, function.restype = args, result

    def _scan_status(self):
        status, count, index = ctypes.c_short(), ctypes.c_long(), ctypes.c_long()
        self._checked("cbGetIOStatus", self.dll.cbGetIOStatus(
            self.board, ctypes.byref(status), ctypes.byref(count), ctypes.byref(index), 1))
        if status.value not in (0, 1):
            raise MccError(f"Unexpected MCC analog input status {status.value}.")
        return status.value, count.value

    def release_analog_scan(self):
        if self._scan_buffer is not None:
            self._checked("cbStopIOBackground", self.dll.cbStopIOBackground(self.board, 1))
            if self._scan_status()[0] != 0:
                raise MccError("MCC background input stop is unverified. Original buffer retained.")
            self._checked("cbWinBufFree", self.dll.cbWinBufFree(self._scan_buffer))
            self._scan_buffer = None

    def scan_analog_input(self, channel, voltage_range, samples, rate_hz, *, cancelled, timeout_s):
        """Capture a bounded, single-channel VB6 BACKGROUND acquisition."""
        if (any(type(value) is not int for value in (channel, voltage_range, samples, rate_hz))
                or channel < 0 or voltage_range < 0 or not 1 <= samples <= 1_000_000 or rate_hz <= 0
                or not math.isfinite(timeout_s) or timeout_s <= 0):
            raise ValueError("Configure the MCC input channel, range, finite scan length, rate, and timeout.")
        voltage_range = self._range(voltage_range)
        if self._scan_buffer is not None:
            raise MccError("Recover the previous MCC background acquisition first.")
        if cancelled():
            raise InterruptedError("MCC acquisition cancelled before start.")
        self._scan_api()
        if self._scan_status()[0] != 0:
            raise MccError("The MCC analog input board is already scanning.")
        buffer = self.dll.cbWinBufAlloc(samples)
        if not buffer:
            raise MccError("MCC analog input buffer allocation failed.")
        self._scan_buffer = buffer
        rate = ctypes.c_long(rate_hz)
        words = (ctypes.c_ushort * samples)()
        try:
            self._checked("cbAInScan", self.dll.cbAInScan(
                self.board, channel, channel, samples, ctypes.byref(rate), voltage_range, buffer, 1))
            deadline = time.monotonic() + timeout_s
            while True:
                if cancelled():
                    raise InterruptedError("MCC acquisition cancelled.")
                running, count = self._scan_status()
                if not running:
                    break
                if time.monotonic() >= deadline:
                    raise MccError("MCC background input timed out.")
                time.sleep(0.02)
            if count != samples or rate.value <= 0:
                raise MccError("MCC background input returned incomplete acquisition metadata.")
            self._checked("cbWinBufToArray", self.dll.cbWinBufToArray(buffer, words, 0, samples))
        finally:
            self.release_analog_scan()
        return rate.value, tuple(words)
