from __future__ import annotations

import ctypes
from array import array
import logging
import math
import operator
import os
import platform
import shutil
import struct
import time
from contextlib import nullcontext
from dataclasses import asdict, dataclass, replace
from datetime import datetime
from pathlib import Path
from queue import SimpleQueue
from threading import RLock, Thread
from typing import Callable, Optional

from .af_history import (firing_observation_active, firing_waveform_requested, mark_firing_start, record_firing_details,
                         retain_firing_adc, retain_firing_dac)
from .af_readback_guard import AfCommissioningGuard, AfReadbackAbort, AfReadbackGuard
from .af_relay_settings import AXIAL_RELAY_MASK, TRANSVERSE_RELAY_MASK, valid_relay_masks
from .hardware_safety import HardwareSafetyError, HardwareSafetyStore, default_safety_path
from .relay_wiring import RelayWiring, load_relay_wiring, relay_wiring_path, require_confirmed_wiring


def default_sineout_process_file() -> str:
    """Locate the compiled ADwin sine process (sineout.T91) at a stable path.

    Order: RAPID_ADWIN_PROCESS_FILE, then (packaged apps) the bundled copy
    installed to %LOCALAPPDATA%\\RAPID\\adwin\\sineout.T91, then the
    repository's VB6/ADwin folder. A PyInstaller app unpacks to a new temporary
    folder on every launch; that path must never reach the hardware safety
    profile, or an unfinished operation could not be recovered after a
    restart. Returns "" when none exists.
    """
    import sys
    override = os.environ.get("RAPID_ADWIN_PROCESS_FILE", "").strip()
    if override and Path(override).is_file():
        return str(Path(override))
    bundle = getattr(sys, "_MEIPASS", None)
    bundled = Path(bundle) / "VB6" / "ADwin" / "sineout.T91" if bundle else None
    if bundled is not None and bundled.is_file():
        from .paths import station_data_directory
        installed = station_data_directory("adwin") / "sineout.T91"
        data = bundled.read_bytes()
        try:
            current = installed.read_bytes() if installed.is_file() else None
        except OSError:
            current = None
        if current != data:
            temporary = installed.with_name(installed.name + ".tmp")
            temporary.write_bytes(data)
            os.replace(temporary, installed)
        return str(installed)
    source = Path(__file__).resolve().parents[2] / "VB6" / "ADwin" / "sineout.T91"
    return str(source) if source.is_file() else ""


logger = logging.getLogger(__name__)


def _find_adwin_btl_folder() -> str:
    """Try to locate the ADwin BTL folder from the Windows registry.

    Returns the folder path string, or "" if not found or not on Windows.
    """
    if platform.system() != "Windows":
        return ""
    try:
        import winreg
        # Jäger's installer writes the install directory here (32- and 64-bit paths)
        for hive_flag in (winreg.KEY_READ | winreg.KEY_WOW64_32KEY,
                          winreg.KEY_READ | winreg.KEY_WOW64_64KEY,
                          winreg.KEY_READ):
            for subkey in (
                r"SOFTWARE\Jäger Meßtechnik GmbH\ADwin\Directory",
                r"SOFTWARE\ADwin\Directory",
            ):
                try:
                    with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, subkey,
                                       access=hive_flag) as key:
                        btl_dir, _ = winreg.QueryValueEx(key, "BTL")
                        if btl_dir and Path(btl_dir).is_dir():
                            return str(btl_dir)
                        # Try the install root directly
                        install_dir, _ = winreg.QueryValueEx(key, "")
                        candidate = Path(install_dir) / "BTL"
                        if candidate.is_dir():
                            return str(candidate)
                except (FileNotFoundError, OSError, ValueError):
                    continue
    except Exception:  # pragma: no cover
        pass
    # Last-resort hard-coded paths used by the default installer
    for guess in (r"C:\ADwin\BTL", r"C:\ADwin9\BTL", r"C:\ADwin"):
        if Path(guess).is_dir():
            return guess
    return ""


def _find_adwin_dll() -> str:
    """Return the full path to the correct ADwin DLL for this Python bitness.

    Searches (in order):
      1. C:\\Windows\\               — standard installer location
      2. C:\\Windows\\System32\\     — some installer variants
      3. C:\\Windows\\SysWOW64\\     — 32-bit variant on 64-bit Windows
      4. ADwin install root          — from registry
      5. System PATH                 — via shutil.which

    Returns the first path that exists, or "" if none found.
    """
    dll_name = "adwin32.dll" if struct.calcsize("P") == 4 else "adwin64.dll"
    candidates: list[Path] = [
        Path(r"C:\Windows") / dll_name,
        Path(r"C:\Windows\System32") / dll_name,
        Path(r"C:\Windows\SysWOW64") / dll_name,
    ]
    # Also look relative to the BTL folder (install root / parent)
    btl = _find_adwin_btl_folder()
    if btl:
        for rel in ("", "Bin", ".."):
            candidates.append(Path(btl) / rel / dll_name)
    # PATH
    in_path = shutil.which(dll_name)
    if in_path:
        candidates.append(Path(in_path))
    for c in candidates:
        try:
            if c.resolve().is_file():
                return str(c.resolve())
        except Exception:
            continue
    return ""


def find_btl_files(extra_folder: str = "") -> list[str]:
    """Return all .btl firmware files found in known ADwin directories.

    Searches the registry-detected BTL folder, common hard-coded paths,
    and *extra_folder* if given.  Returns a list of absolute path strings
    sorted so the most-common models come first:
      ADwin9.btl, ADwin11.btl, ADwin12.btl, then rest alphabetically.
    """
    # Gather candidate directories
    dirs: list[Path] = []
    auto = _find_adwin_btl_folder()
    if auto:
        dirs.append(Path(auto))
    for hc in (r"C:\ADwin\BTL", r"C:\ADwin9\BTL", r"C:\ADwin", r"C:\ADwin9"):
        p = Path(hc)
        if p.is_dir() and p not in dirs:
            dirs.append(p)
    if extra_folder:
        p = Path(extra_folder)
        if p.is_dir() and p not in dirs:
            dirs.append(p)

    seen: set[str] = set()
    results: list[str] = []
    for d in dirs:
        try:
            for f in sorted(d.glob("*.btl"), key=lambda x: x.name.lower()):
                key = f.name.lower()
                if key not in seen:
                    seen.add(key)
                    results.append(str(f))
        except OSError:
            continue

    # Sort: priority models first, then alphabetical
    _priority = ["adwin9.btl", "adwin11.btl", "adwin12.btl", "adwin10.btl"]

    def _sort_key(path: str) -> tuple[int, str]:
        name = Path(path).name.lower()
        try:
            return (_priority.index(name), name)
        except ValueError:
            return (len(_priority), name)

    results.sort(key=_sort_key)
    return results


class AdwinError(RuntimeError):
    """Raised when ADWIN board operations fail."""


class AdwinRelayInterlockError(AdwinError):
    """A relay request was refused before changing any output."""


WIRING_CHANGED = "Relay wiring changed in Relay Wiring Setup; reconnect to use it"


class AdwinRampCancelled(AdwinError):
    """The AF ramp stopped cooperatively."""


class AdwinDenseCaptureStopped(AdwinError):
    """The running dense capture acknowledged a user stop. DAC cleanup is still required."""


class _AfReadbackRecoveryError(AdwinError):
    """The verified stop and zero sequence failed after a guard trip."""


@dataclass(slots=True)
class AdwinBoardConfig:
    board_num: int = 1
    bin_folder: str = ""
    boot_file: str = "ADwin9.btl"
    process_file: str = "sineout.T91"
    ramp_dac_chan: int = 1
    monitor_adc_chan: int = 1
    process_num: int = 1
    axial_relay_mask: int = AXIAL_RELAY_MASK
    trans_relay_mask: int = TRANSVERSE_RELAY_MASK
    wiring: RelayWiring | dict | None = None
    station_bound: bool = False
    wiring_error: str = ""

    def __post_init__(self) -> None:
        if isinstance(self.wiring, dict):
            self.wiring = RelayWiring(**self.wiring)
        if self.wiring is not None:
            self.axial_relay_mask = self.wiring.axial_mask
            self.trans_relay_mask = self.wiring.transverse_mask
        self.validate_relay_masks()

    @classmethod
    def for_station(cls, *, legacy=None, **settings):
        try:
            wiring = load_relay_wiring(legacy)
        except ValueError as exc:
            return cls(station_bound=True, wiring_error=str(exc), **settings)
        return cls(wiring=wiring, station_bound=True, **settings)

    def profile(self):
        snapshot = asdict(self)
        if self.wiring is not None:
            snapshot["wiring"] = self.wiring.to_dict()
        return snapshot

    def current_relay_wiring(self):
        if not self.station_bound:
            if self.wiring_error:
                raise ValueError(self.wiring_error)
            return self.wiring
        legacy = {"axial_relay_mask": self.axial_relay_mask, "trans_relay_mask": self.trans_relay_mask}
        try:
            return load_relay_wiring(legacy)
        except ValueError as exc:
            raise ValueError(f"Invalid station relay wiring ({relay_wiring_path()}): {exc}") from exc

    def relay_wiring(self):
        current = self.current_relay_wiring()
        if current != self.wiring:
            try:
                require_confirmed_wiring(current)
            except ValueError as exc:
                raise ValueError(f"{WIRING_CHANGED}. {exc}") from exc
            raise ValueError(WIRING_CHANGED)
        return current

    @property
    def output_wiring(self) -> RelayWiring:
        """Use the original board snapshot for cutoff, even during recovery."""
        if self.wiring_error or (self.station_bound and self.wiring is None):
            raise AdwinError(f"Cannot determine relay polarity: {self.wiring_error or 'missing wiring'}")
        return self.wiring or RelayWiring()  # Unbound legacy boards are active-high.

    def checked_output_wiring(self, *, cutoff=False):
        """Never use an idle controller's obsolete off word after a station edit."""
        wiring = self.output_wiring
        if self.station_bound:
            try:
                current = self.current_relay_wiring()
            except ValueError:
                # Retain the original snapshot for cutoff. The journal still
                # refuses settlement against a damaged station file.
                return wiring
            if current.active_low != wiring.active_low:
                raise AdwinError(f"{WIRING_CHANGED}. Relay polarity changed.")
            if current != wiring and not cutoff:
                raise AdwinRelayInterlockError(WIRING_CHANGED)
        return wiring

    def require_confirmed_wiring(self):
        try:
            require_confirmed_wiring(self.relay_wiring())
        except ValueError as exc:
            raise AdwinError(str(exc)) from exc

    def validate_relay_masks(self) -> None:
        if not valid_relay_masks(self.axial_relay_mask, self.trans_relay_mask):
            raise AdwinError("AF relay masks must be distinct integer output words in 1..63.")


@dataclass(slots=True)
class AdwinCoilLimits:
    axial_ramp_max: float = 10.0
    axial_monitor_max: float = 10.0
    trans_ramp_max: float = 10.0
    trans_monitor_max: float = 10.0


@dataclass(frozen=True)
class AdwinAfPauseConstants:
    after_clear_s: float = 0.3
    boot_to_init_s: float = 0.3
    init_to_run_s: float = 0.3
    end_to_outputs_s: float = 0.3
    relay_settle_s: float = 1.0


@dataclass(slots=True)
class AdwinRampRequest:
    slope_up: float
    slope_down: float
    peak_monitor_voltage: float
    sine_freq_hz: float
    ramp_peak_voltage: float
    active_coil: str  # "axial" | "transverse"
    ramp_mode: int = 3
    hold_ms: int = 0
    ramp_down_mode: int = 1
    io_rate_hz: float = 1000.0
    noise_level: int = 5


@dataclass(slots=True)
class AdwinRampResult:
    out_count: int
    in_count: int
    up_count: int
    down_start: int
    monitor_peak_v: float
    ramp_peak_v: float
    down_slope_vps: float
    timestep_s: float
    points_per_period: float
    adc_peak_v: float | None = None  # from the captured samples; FPar_4 resets each half-period


AdwinRampObserver = Callable[[str, AdwinRampRequest, AdwinRampResult | None, bool], None]


@dataclass(slots=True)
class AdwinDenseCaptureRequest:
    sine_freq_hz: float
    amplitude_v: float
    io_rate_hz: float
    duration_s: float
    dac_chan: int = 1
    adc_chan: int = 1
    noise_level: int = 5
    ramp_mode: int = 3  # CLIPTEST in the legacy ADbasic process
    ramp_up_slope_vps: float = 200.0
    ramp_down_slope_vps: float = 200.0
    ramp_down_periods: int = 2
    active_coil: str = "off"  # Loopback default; coil diagnostics must be explicit.
    diagnostic_ceiling_v: float | None = None  # Explicit clipping trial range, separate from accepted treatment limits.


@dataclass(slots=True)
class AdwinDenseCaptureResult:
    time_s: list[float]
    dac_v: list[float]
    adc_v: list[float]
    out_count: int
    in_count: int
    up_count: int
    down_start: int
    timestep_s: float
    points_per_period: float
    steady_start_idx: int
    steady_stop_idx: int


def validate_dense_capture_request(request: AdwinDenseCaptureRequest) -> float:
    """Validate against the shipped sineout process before any hardware I/O.

    sineout.bas clamps processdelay to 800 ticks at 25 ns (50 kHz), and
    globals.inc allocates 1,000,000 points. Reject unsupported requests rather
    than silently changing their amplitude, rate or duration.
    """
    if request.diagnostic_ceiling_v is not None:
        ceiling = request.diagnostic_ceiling_v
        if isinstance(ceiling, bool) or not math.isfinite(float(ceiling)) or not 0 < ceiling <= 10:
            raise AdwinError("Diagnostic ceiling must be finite and within 0..10 V.")
        if request.amplitude_v > ceiling:
            raise AdwinError("Capture amplitude exceeds the explicit diagnostic ceiling.")
    for name in ("sine_freq_hz", "amplitude_v", "io_rate_hz", "duration_s", "ramp_up_slope_vps", "ramp_down_slope_vps"):
        value = getattr(request, name)
        baseline = name == "amplitude_v" and request.diagnostic_ceiling_v is not None and value == 0
        if isinstance(value, bool) or not math.isfinite(float(value)) or (float(value) <= 0 and not baseline):
            raise AdwinError(f"Dense capture {name} must be finite and positive.")
    if request.amplitude_v > 10 or not 1 <= request.io_rate_hz <= 50000:
        raise AdwinError("Dense capture exceeds the 10 V output or 50 kHz legacy process limit.")
    if request.io_rate_hz / request.sine_freq_hz < 4:
        raise AdwinError("Dense capture requires at least four samples per sine period.")
    for name, low, high in (("dac_chan", 1, 2), ("adc_chan", 1, 16), ("ramp_down_periods", 1, 20), ("noise_level", 0, 65535)):
        value = getattr(request, name)
        if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
            raise AdwinError(f"Dense capture {name} is outside {low}..{high}.")
    if request.ramp_mode != 3 or request.active_coil.strip().lower() not in {"off", "axial", "transverse"}:
        raise AdwinError("Dense capture requires CLIPTEST mode and an explicit supported coil or off.")
    # Include up-ramp, rounded hold periods, requested down periods and two
    # period margins in the acquisition/timeout and memory estimate.
    hold_periods = max(1, int(round(request.duration_s * request.sine_freq_hz)))
    total_s = (request.amplitude_v / request.ramp_up_slope_vps
               + (hold_periods + request.ramp_down_periods + 2) / request.sine_freq_hz)
    if math.ceil(total_s * request.io_rate_hz) + 10 > 1000000:
        raise AdwinError("Dense capture would exceed the legacy process's 1,000,000-point buffer.")
    return total_s


class _AdwinDll:
    def __init__(self) -> None:
        if platform.system() != "Windows":
            raise AdwinError("ADWIN backend requires Windows (adwin32.dll / adwin64.dll).")
        dll_name = "adwin32.dll" if struct.calcsize("P") == 4 else "adwin64.dll"
        dll_path_str = _find_adwin_dll()
        if not dll_path_str:
            raise AdwinError(
                f"{dll_name} not found.\n"
                f"Searched: C:\\Windows\\, C:\\Windows\\System32\\, ADwin install dir, PATH.\n"
                "Install the ADwin runtime from https://www.adwin.de "
                "or copy the DLL to C:\\Windows\\."
            )
        try:
            self._dll = ctypes.WinDLL(dll_path_str)
            self._dll_path = dll_path_str
        except OSError as exc:
            raise AdwinError(
                f"Unable to load {dll_path_str}.\n"
                f"OS error: {exc}\n"
                "Try running this application as Administrator, "
                "or reinstall ADwin."
            ) from exc
        self._bind()

    def _bind(self) -> None:
        self.ADboot = self._dll.ADboot
        self.ADboot.argtypes = [ctypes.c_char_p, ctypes.c_int, ctypes.c_long, ctypes.c_int]
        self.ADboot.restype = ctypes.c_long

        self.ADBload = self._dll.ADBload
        self.ADBload.argtypes = [ctypes.c_char_p, ctypes.c_int, ctypes.c_int]
        self.ADBload.restype = ctypes.c_int

        self.ADTest_Version = self._dll.ADTest_Version
        self.ADTest_Version.argtypes = [ctypes.c_int, ctypes.c_int]
        self.ADTest_Version.restype = ctypes.c_int

        self.ADB_Start = self._dll.ADB_Start
        self.ADB_Start.argtypes = [ctypes.c_int, ctypes.c_int]
        self.ADB_Start.restype = ctypes.c_int

        self.ADB_Stop = self._dll.ADB_Stop
        self.ADB_Stop.argtypes = [ctypes.c_int, ctypes.c_int]
        self.ADB_Stop.restype = ctypes.c_int

        self.Clear_Process = self._dll.Clear_Process
        self.Clear_Process.argtypes = [ctypes.c_long, ctypes.c_int]
        self.Clear_Process.restype = ctypes.c_int

        self.Set_ADBPar = self._dll.Set_ADBPar
        self.Set_ADBPar.argtypes = [ctypes.c_int, ctypes.c_long, ctypes.c_int]
        self.Set_ADBPar.restype = ctypes.c_int

        self.Set_ADBFPar = self._dll.Set_ADBFPar
        self.Set_ADBFPar.argtypes = [ctypes.c_int, ctypes.c_float, ctypes.c_int]
        self.Set_ADBFPar.restype = ctypes.c_int

        self.Get_ADBPar = self._dll.Get_ADBPar
        self.Get_ADBPar.argtypes = [ctypes.c_int, ctypes.c_int]
        self.Get_ADBPar.restype = ctypes.c_long

        self.Get_ADBFPar = self._dll.Get_ADBFPar
        self.Get_ADBFPar.argtypes = [ctypes.c_int, ctypes.c_int]
        self.Get_ADBFPar.restype = ctypes.c_float

        self.Set_Digout = self._dll.Set_Digout
        # VB6 source-of-truth declaration in Adwin.bas is:
        #   Set_Digout(value As Long, DeviceNo As Integer)
        self.Set_Digout.argtypes = [ctypes.c_long, ctypes.c_int]
        self.Set_Digout.restype = ctypes.c_int

        self.Get_Digout = self._dll.Get_Digout
        self.Get_Digout.argtypes = [ctypes.c_int]
        self.Get_Digout.restype = ctypes.c_long

        self.Get_ADC = self._dll.Get_ADC
        self.Get_ADC.argtypes = [ctypes.c_int, ctypes.c_int]
        self.Get_ADC.restype = ctypes.c_long

        self.Set_DAC = self._dll.Set_DAC
        self.Set_DAC.argtypes = [ctypes.c_int, ctypes.c_long, ctypes.c_int]
        self.Set_DAC.restype = ctypes.c_int

        self.Get_Data = self._dll.Get_Data
        self.Get_Data.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_long, ctypes.c_long, ctypes.c_int]
        self.Get_Data.restype = ctypes.c_int

        self.ADGetErrorCode = self._dll.ADGetErrorCode
        self.ADGetErrorCode.argtypes = []
        self.ADGetErrorCode.restype = ctypes.c_long

        self.ADGetErrorText = self._dll.ADGetErrorText
        self.ADGetErrorText.argtypes = [ctypes.c_long, ctypes.c_char_p, ctypes.c_long]
        self.ADGetErrorText.restype = ctypes.c_long


class _RelaySequence:
    def __init__(self):
        self.lock = RLock()
        # An explicit off request cancels older selections, including during settling.
        self.off_generation = 0
        # A controller's DAC acknowledgements expire when another controller writes or boots.
        self.dac_revisions = {1: 0, 2: 0}


class AdwinAFController:
    # ±10 V range, 16-bit (0..65535, 32768 = 0 V)
    _COUNTS_PER_VOLT: float = 32768.0 / 10.0
    _output_lock = RLock()
    _relay_sequences = {}

    def __init__(self, board: Optional[AdwinBoardConfig] = None, limits: Optional[AdwinCoilLimits] = None) -> None:
        self.board = board or AdwinBoardConfig.for_station()
        self.limits = limits or AdwinCoilLimits()
        self._dll = _AdwinDll()
        self._dac_values = {}
        self._dac_revisions = {}
        self._process_running = False
        self._relay_confirmation = None

    @property
    def _dev(self) -> int:
        return int(self.board.board_num)

    @property
    def _relay_sequence(self):
        with self._output_lock:
            if self._dev not in self._relay_sequences:
                self._relay_sequences[self._dev] = _RelaySequence()
            return self._relay_sequences[self._dev]

    def reload_confirmed_wiring(self, *, operation_active=False, required=True, safety_path=None):
        """Refresh the controller's station snapshot before taking output ownership."""
        with self._output_lock:
            board = self.board
            try:
                current = board.current_relay_wiring()
                require_confirmed_wiring(current)
            except ValueError as exc:
                if required:
                    raise AdwinError(str(exc)) from exc
                return
            if current == board.wiring and not board.wiring_error:
                return
            busy = (f"{WIRING_CHANGED}. Wiring changed while a hardware operation is pending or active. "
                    "Recover or finish it before reloading wiring.")
            if (operation_active or getattr(self, "_process_running", False)
                    or any(getattr(self, "_dac_values", {}).values())):
                raise AdwinError(busy)
            store = HardwareSafetyStore(safety_path if safety_path is not None else default_safety_path())
            try:
                with store.operation_lease():
                    if store.pending() is not None:
                        raise AdwinError(busy)
                    current = board.current_relay_wiring()
                    require_confirmed_wiring(current)
                    self.board = replace(board, wiring=current, wiring_error="")
            except HardwareSafetyError as exc:
                raise AdwinError(busy if "Another process" in str(exc) else str(exc)) from exc
            except ValueError as exc:
                if required:
                    raise AdwinError(str(exc)) from exc

    def _resolve_file(self, filename: str) -> str:
        """Resolve *filename* relative to bin_folder (or auto-detected ADwin BTL folder)."""
        if self.board.bin_folder:
            root = Path(self.board.bin_folder).expanduser()
        else:
            auto = _find_adwin_btl_folder()
            root = Path(auto) if auto else Path.cwd()
        path = root / filename
        return str(path)

    def _last_error(self) -> tuple[int, str]:
        code = int(self._dll.ADGetErrorCode())
        if code == 0:
            return 0, ""
        buf = ctypes.create_string_buffer(512)
        self._dll.ADGetErrorText(code, buf, len(buf))
        text = buf.value.decode(errors="replace").strip()
        return code, text

    def _raise_if_error(self, action: str, raw_return: object | None = None) -> None:
        code, text = self._last_error()
        if code == 0:
            return
        detail = f" ADwin error {code}: {text}" if text else f" ADwin error {code}."
        if raw_return is not None:
            detail += f" Raw return={raw_return}."
        raise AdwinError(f"{action} failed.{detail}")

    def boot_board(self, *, _setup_wiring=None) -> None:
        """Boot the ADwin board using the configured BTL file."""
        with self._output_lock:
            self._dac_values = {}
            sequence = self._relay_sequence
            sequence.off_generation += 1
            for channel in (1, 2):
                sequence.dac_revisions[channel] += 1
            wiring = _setup_wiring or self.board.checked_output_wiring()
            self._boot_board()
            self._process_running = False
            word = self._verify_af_relays_off(wiring)
            record_firing_details(self, post_boot_relays=wiring.evidence(word))

    def boot_for_relay_selection(self):
        with self._relay_sequence.lock:
            self._require_idle_relays(require_zero=False)
            self.boot_board()
            for channel in (1, 2):
                self.set_dac(channel, 0.0)

    def _boot_board(self) -> None:
        boot_path = self._resolve_file(self.board.boot_file)
        if not Path(boot_path).is_file():
            raise AdwinError(
                f"BTL boot file not found: {boot_path}\n"
                "Set the 'bin folder' to the directory containing your .btl file "
                "(typically C:\\ADwin\\BTL\\)."
            )
        ret = int(self._dll.ADboot(os.fsencode(boot_path), self._dev, 0, 1))
        if ret <= 0:
            raise AdwinError(f"ADWIN boot failed (return code {ret}) using {boot_path}.")
        self._raise_if_error(f"ADboot(dev={self._dev}, file={Path(boot_path).name})", raw_return=ret)

    def recover_safe_field(self, *, clear_relays=True, _setup_wiring=None) -> int:
        """Stop outputs on the existing board without rebooting its relays.

        VB6 Adwin.bas Process_Status uses Get_Par(-100 + ProcessNo):
        1 is running, 0 stopped and -1 absent. Acknowledgements and status
        are both checked before disabling the ramp DAC and coil relays.
        """
        with self._output_lock:
            return self._recover_safe_field(clear_relays, _setup_wiring)

    def _recover_safe_field(self, clear_relays, setup_wiring) -> int:
        if type(clear_relays) is not bool:
            raise ValueError('Relay recovery permission must be explicit.')
        errors, observations = [], []
        self.last_safe_field_recovery = dict(schema='rapidpy.adwin.outputs_off.v1',
            observations=observations, outputs_zero_confirmed=False,
            safe_state_confirmed=False, simulated=False, errors=errors)
        for proc in range(1, 11):
            try:
                status = self.get_par(-100 + proc)
                observations.append(dict(action='process_status_before', process=proc, value=status))
                if status not in {-1, 0, 1}:
                    raise AdwinError(f"Unknown process {proc} status {status} during recovery.")
                if status == 1:
                    result = int(self._dll.ADB_Stop(proc, self._dev))
                    self._raise_if_error(f"Stop_Process({proc})", raw_return=result)
                    if result != 0:
                        raise AdwinError(f"Stop_Process({proc}) failed with code {result}.")
                final_status = self.get_par(-100 + proc)
                observations.append(dict(action='process_status_after', process=proc, value=final_status))
                if final_status not in {-1, 0}:
                    raise AdwinError(f"Process {proc} stop was not verified.")
            except Exception as exc:
                errors.append(str(exc))
        # ADwin-light-16 has two DAC outputs. An interrupted channel-2
        # diagnostic must not leave its output latched while channel 1 is zero.
        for channel in (1, 2):
            try:
                self.set_dac(channel, 0.0)
                observations.append(dict(action='dac_zero_acknowledged', channel=channel, target_v=0.0))
            except Exception as exc:
                errors.append(f"DAC {channel} reset: {exc}")
        if errors:
            raise AdwinError("; ".join(errors))
        self._process_running = False
        self.last_safe_field_recovery['outputs_zero_confirmed'] = True
        if not clear_relays:
            observations.append(dict(action='relay_clear_withheld'))
            return 0
        try:
            wiring = setup_wiring or self.board.output_wiring
            expected = wiring.safe_off_word
            observations.append(dict(action='relay_clear', **wiring.evidence(expected)))
            if setup_wiring is None:
                self.set_digout(expected)
            else:
                # The journaled wizard must use the proposed polarity even
                # before the station file can be confirmed and replaced.
                self._relay_sequence.off_generation += 1
                self._write_digout(expected)
            relay_word = self.get_digout()
            self.last_safe_field_recovery['relay_readback'] = relay_word
            observations.append(dict(action='relay_readback', value=relay_word, **wiring.evidence(relay_word)))
            if relay_word != expected:
                raise AdwinError("AF recovery relay clear was not verified.")
        except Exception as exc:
            errors.append(str(exc))
            raise
        self.last_safe_field_recovery['safe_state_confirmed'] = True
        return relay_word

    def clear_all_processes(self) -> None:
        with self._output_lock:
            for proc in range(1, 11):
                self._dll.ADB_Stop(proc, self._dev)
                self._dll.Clear_Process(proc, self._dev)
            if getattr(self, "_process_running", False):
                if self.get_par(-100 + self.board.process_num) not in {-1, 0}:
                    raise AdwinError("ADwin process stop was not verified.")
                self._process_running = False

    def _start_output_process(self, channel: int, relay_word: int) -> None:
        with self._relay_sequence.lock, self._output_lock:
            self._require_idle_relays()
            actual = self.get_digout()
            if actual != relay_word:
                raise AdwinError("Relay readback changed before starting the ADwin output process.")
            wiring = self.board.checked_output_wiring()
            if wiring.logical_mask(actual):
                self.board.require_confirmed_wiring()
                self.validate_digout(actual)
            record_firing_details(self, relay_selection=wiring.evidence(actual),
                                  safe_off_word=wiring.safe_off_word)
            self._process_running = True
            self._dac_values = dict(getattr(self, "_dac_values", {}))
            self._dac_values[channel] = math.inf
            self._relay_sequence.dac_revisions[channel] += 1
            ret = int(self._dll.ADB_Start(self.board.process_num, self._dev))
            if ret != 0:
                raise AdwinError(f"Start_Process({self.board.process_num}) failed with code {ret}.")

    def load_process(self) -> None:
        process_path = self._resolve_file(self.board.process_file)
        with self._output_lock:
            wiring = self.board.checked_output_wiring()
            original_cwd = os.getcwd()
            try:
                os.chdir(str(Path(process_path).parent))
                ret = int(self._dll.ADBload(os.fsencode(process_path), self._dev, 1))
                if ret != 1:
                    raise AdwinError(f"Failed to load ADWIN process {process_path}; return={ret}.")
                word = self._verify_af_relays_off(wiring)
                record_firing_details(self, post_load_relays=wiring.evidence(word))
            finally:
                os.chdir(original_cwd)

    def set_par(self, index: int, value: int) -> None:
        ret = int(self._dll.Set_ADBPar(int(index), int(value), self._dev))
        if ret != 0:
            raise AdwinError(f"Set_Par({index}, {value}) failed with code {ret}.")

    def set_fpar(self, index: int, value: float) -> None:
        ret = int(self._dll.Set_ADBFPar(int(index), float(value), self._dev))
        if ret != 0:
            raise AdwinError(f"Set_Fpar({index}, {value}) failed with code {ret}.")

    def get_par(self, index: int) -> int:
        value = int(self._dll.Get_ADBPar(int(index), self._dev))
        self._raise_if_error(f"Get_Par({index}, dev={self._dev})", raw_return=value)
        return value

    def get_fpar(self, index: int) -> float:
        value = float(self._dll.Get_ADBFPar(int(index), self._dev))
        self._raise_if_error(f"Get_FPar({index}, dev={self._dev})", raw_return=value)
        return value

    def set_digout(self, value: int) -> None:
        """Write a physical word. Only logical off can bypass hot-switch checks."""
        value = self._relay_word(value)
        sequence = self._relay_sequence
        with self._output_lock:
            if value == self.board.checked_output_wiring(cutoff=True).safe_off_word:
                sequence.off_generation += 1
                self._write_digout(value)
                return
            generation = sequence.off_generation
        with sequence.lock:
            self._write_engaged_relays(value, sequence, generation)

    def _write_engaged_relays(self, value, sequence, generation, confirmation=None):
        self.validate_digout(value, _confirmation=confirmation)
        self._require_idle_relays()
        self._verify_processes_stopped()
        with self._output_lock:
            if sequence.off_generation != generation:
                raise AdwinRelayInterlockError("Relay selection cancelled by an outputs-off request.")
            self._require_idle_relays()
            if confirmation is not None:
                self._relay_confirmation = None
            self._write_digout(value)

    def _write_digout(self, value):
        ret = int(self._dll.Set_Digout(value, self._dev))
        if ret != 0:
            code, detail = self._last_error()
            suffix = f" ADwin error {code}: {detail}" if code else ""
            raise AdwinError(f"Set_Digout({value}, dev={self._dev}) failed with code {ret}.{suffix}")
        self._raise_if_error(f"Set_Digout({value}, dev={self._dev})", raw_return=ret)

    def _require_idle_relays(self, *, require_zero=True):
        values = getattr(self, "_dac_values", {})
        if (getattr(self, "_process_running", False)
                or any(voltage != 0 for voltage in values.values())):
            raise AdwinRelayInterlockError("Refused: stop the ADwin process and zero both DACs before switching relays.")
        if require_zero and (values.keys() != {1, 2}
                             or getattr(self, "_dac_revisions", {}) != self._relay_sequence.dac_revisions):
            raise AdwinRelayInterlockError("DAC state is unknown. Zero the DACs or use Recover Outputs Off first.")

    def _verify_processes_stopped(self):
        for proc in range(1, 11):
            with self._output_lock:
                status = self.get_par(-100 + proc)
            if status not in {-1, 0}:
                raise AdwinRelayInterlockError(
                    f"Refused: stop the ADwin process before switching relays (process {proc}, status {status}).")

    def verify_relay_setup_ready(self, *, require_zero=True):
        self._require_idle_relays(require_zero=require_zero)
        self._verify_processes_stopped()

    @staticmethod
    def _relay_word(value):
        try:
            if isinstance(value, bool):
                raise TypeError
            value = operator.index(value)
        except TypeError as exc:
            raise AdwinRelayInterlockError("Digital output word must be an integer in 0..63.") from exc
        if not 0 <= value <= 0x3F:
            raise AdwinRelayInterlockError("ADwin-light-16 digital output word must be in 0..63.")
        return value

    def validate_digout(self, value: int, *, _confirmation=None) -> int:
        value = self._relay_word(value)
        if _confirmation is not None:
            if (_confirmation is not self._relay_confirmation or value != _confirmation[1]):
                raise AdwinRelayInterlockError("Relay Wiring Setup confirmation is stale or does not match this word.")
            return value
        logical = self.board.checked_output_wiring().logical_mask(value)
        if logical.bit_count() <= 1:
            return value
        try:
            wiring = self.board.relay_wiring()
            require_confirmed_wiring(wiring)
        except ValueError as exc:
            raise AdwinRelayInterlockError(str(exc)) from exc
        axial_specific = wiring.coil_specific("axial")
        trans_specific = wiring.coil_specific("transverse")
        if logical & axial_specific and logical & trans_specific:
            raise AdwinRelayInterlockError(
                "Refused: axial and transverse AF coils would both be connected. One amplifier drives one coil set.")
        if logical & wiring.irm_mask and logical & wiring.af_mask:
            raise AdwinRelayInterlockError("Refused: IRM and AF relays cannot be connected together.")
        if logical & wiring.coil_specific("unused") and logical & (wiring.af_mask | wiring.irm_mask):
            raise AdwinRelayInterlockError("Refused: unused outputs can only be combined with other unused outputs.")
        return value

    def get_digout(self) -> int:
        with self._output_lock:
            value = int(self._dll.Get_Digout(self._dev))
            self._raise_if_error(f"Get_Digout(dev={self._dev})", raw_return=value)
            return value

    def get_digin(self) -> int:
        read = self._dll._dll.Get_Digin
        read.argtypes, read.restype = [ctypes.c_int], ctypes.c_long
        value = int(read(self._dev))
        self._raise_if_error(f"Get_Digin(dev={self._dev})", raw_return=value)
        if not 0 <= value <= 0x3F:
            raise AdwinError("ADwin-light-16 digital input word is invalid.")
        return value

    def test_version(self) -> int:
        """Return ADTest_Version status. Zero means booted and OK on this firmware.

        The DLL error code signals an unreachable board.
        """
        value = int(self._dll.ADTest_Version(self._dev, 0))
        self._raise_if_error(f"ADTest_Version(dev={self._dev})", raw_return=value)
        return value

    def voltage_to_count(self, volts: float) -> int:
        """Convert ±10 V to a 16-bit DAC count (0..65535, 32768 = 0 V)."""
        return max(0, min(65535, int(volts * self._COUNTS_PER_VOLT) + 32768))

    def count_to_voltage(self, count: int) -> float:
        """Convert a 16-bit ADC count to ±10 V."""
        return (int(count) - 32768) / self._COUNTS_PER_VOLT

    def set_dac(self, channel: int, voltage: float) -> None:
        """Write *voltage* (±10 V) to a DAC output channel. Board must be booted."""
        if isinstance(channel, bool) or not isinstance(channel, int) or channel not in {1, 2}:
            raise AdwinError("ADwin-light-16 DAC channel must be 1 or 2.")
        if isinstance(voltage, bool) or not math.isfinite(float(voltage)) or not -10 <= voltage <= 10:
            raise AdwinError("DAC voltage must be finite and within +/-10 V; it cannot be clipped.")
        with (self._relay_sequence.lock if voltage else nullcontext()), self._output_lock:
            if voltage:
                relay_word = self._relay_word(self.get_digout())
                if self.board.checked_output_wiring().logical_mask(relay_word):
                    try:
                        self.board.require_confirmed_wiring()
                    except AdwinError as exc:
                        raise AdwinRelayInterlockError(str(exc)) from exc
                    self.validate_digout(relay_word)
            self._dac_values = dict(getattr(self, "_dac_values", {}))
            self._dac_values[channel] = math.inf
            revisions = self._relay_sequence.dac_revisions
            revisions[channel] += 1
            self._write_dac(channel, voltage)
            self._dac_values[channel] = float(voltage)
            self._dac_revisions = dict(getattr(self, "_dac_revisions", {}))
            self._dac_revisions[channel] = revisions[channel]

    def _write_dac(self, channel: int, voltage: float) -> None:
        count = self.voltage_to_count(voltage)
        ret = int(self._dll.Set_DAC(int(channel), int(count), self._dev))
        if ret != 0:
            raise AdwinError(f"Set_DAC(ch={channel}, v={voltage:.3f}V, count={count}) failed with code {ret}.")
        self._raise_if_error(f"Set_DAC(ch={channel}, dev={self._dev})", raw_return=ret)

    def get_adc(self, channel: int) -> float:
        """Read ADC voltage (±10 V) from *channel*. Board must be booted."""
        count = int(self._dll.Get_ADC(int(channel), self._dev))
        self._raise_if_error(f"Get_ADC(ch={channel}, dev={self._dev})", raw_return=count)
        return self.count_to_voltage(count)

    def get_data_long(self, data_no: int, start_index: int, count: int) -> array:
        if count <= 0:
            return array("H")
        buffer = (ctypes.c_long * count)()
        ret = int(self._dll.Get_Data(buffer, 2, int(data_no), int(start_index), int(count), self._dev))
        self._raise_if_error(
            f"Get_Data(data_no={data_no}, start={start_index}, count={count}, dev={self._dev})",
            raw_return=ret,
        )
        return array("H", buffer)

    def set_af_relays(self, active_coil: str, one_chan_on: bool = True) -> int:
        """Select an exclusive AF relay mask, retaining the old call signature."""
        key = active_coil.strip().lower()
        if key in {"none", "off", ""}:
            return self._verify_af_relays_off(self.board.checked_output_wiring(cutoff=True))
        if key not in {"axial", "transverse"}:
            raise AdwinError(f"Unsupported coil {active_coil!r}; expected axial/transverse.")
        self.board.require_confirmed_wiring()
        wiring = self.board.output_wiring
        word = wiring.axial_word if key == "axial" else wiring.transverse_word
        return self._select_relay_word(word, wiring)

    def _select_relay_word(self, word, wiring, confirmation=None):
        sequence = self._relay_sequence
        generation = sequence.off_generation
        with sequence.lock:
            self.validate_digout(word, _confirmation=confirmation)
            self._require_idle_relays()
            if confirmation is None and self.get_digout() == word:
                return word
            with self._output_lock:
                if sequence.off_generation != generation:
                    raise AdwinRelayInterlockError("Relay selection cancelled by an outputs-off request.")
                self._write_digout(wiring.safe_off_word)
            self._read_relays_off(wiring)
            time.sleep(AdwinAfPauseConstants().relay_settle_s)
            try:
                self._write_engaged_relays(word, sequence, generation, confirmation)
                time.sleep(AdwinAfPauseConstants().relay_settle_s)
                if self.get_digout() != word:
                    raise AdwinError("Selected AF coil relay readback did not match.")
            except Exception as exc:
                try:
                    self._verify_af_relays_off(wiring)
                except Exception as cleanup_error:
                    raise AdwinError(f"{exc} Relay clear failed: {cleanup_error}") from exc
                raise
            return word

    def _verify_af_relays_off(self, wiring):
        with self._output_lock:
            self._relay_sequence.off_generation += 1
            self._write_digout(wiring.safe_off_word)
            self._read_relays_off(wiring)
            return wiring.safe_off_word

    def _read_relays_off(self, wiring):
        if self.get_digout() != wiring.safe_off_word:
            raise AdwinError("AF relay-off readback did not match.")

    def test_relay_setup_bit(self, wiring: RelayWiring, logical: int) -> int:
        """Test only off or one logical bit under the wizard's proposed polarity."""
        return self._test_relay_setup_word(wiring.safe_off_word, wiring.physical_word(self._relay_word(logical)))

    def _test_relay_setup_word(self, off, word, *, previous=None, observe=None):
        """Physical write for the leased setup session, including break-before-make."""
        off, word = self._relay_word(off), self._relay_word(word)
        if (word ^ off).bit_count() > 1:
            raise AdwinRelayInterlockError("Relay Wiring Setup must test one output at a time.")

        def verify(expected):
            actual = self.get_digout()
            if observe is not None:
                observe(expected, actual)
            if actual != expected:
                raise AdwinError(f"Relay mismatch. Commanded {expected}, read back {actual}.")

        sequence = self._relay_sequence
        generation = sequence.off_generation
        with sequence.lock:
            if previous is not None:
                old_off, last = previous
                actual = self.get_digout()
                if actual != last:
                    raise AdwinRelayInterlockError(
                        f"Unexpected relay or IRM activity. Expected {last}, read back {actual}.")
            else:
                old_off = last = off
            # Once polarity has been observed, the earlier "off" level may
            # actually engage that relay. Break only at the current off word.
            if word == off or old_off != off or last not in (off, word):
                self.verify_relay_setup_ready()
                with self._output_lock:
                    if sequence.off_generation != generation:
                        raise AdwinRelayInterlockError("Relay test cancelled by an outputs-off request.")
                    self._require_idle_relays()
                    sequence.off_generation += 1
                    generation = sequence.off_generation
                    self._write_digout(off)
                    verify(off)
                if off != word:
                    time.sleep(AdwinAfPauseConstants().relay_settle_s)
            if word == off:
                return word
            token = (object(), word)
            self._relay_confirmation = token
            try:
                self._write_engaged_relays(word, sequence, generation, token)
                verify(word)
                return word
            finally:
                self._relay_confirmation = None

    def confirm_relay_wiring_selection(self, wiring: RelayWiring, coil: str) -> int:
        """Authorize one proposed coil word during the wizard's confirmation step."""
        wiring.require_known_roles()
        if coil not in {"axial", "transverse"}:
            raise AdwinError("Relay Wiring Setup must select axial or transverse AF.")
        word = wiring.axial_word if coil == "axial" else wiring.transverse_word
        with self._relay_sequence.lock:
            token = (object(), word)
            self._relay_confirmation = token
            try:
                return self._select_relay_word(word, wiring, token)
            finally:
                self._relay_confirmation = None

    def _coil_limits(self, coil: str) -> tuple[float, float]:
        key = coil.strip().lower()
        if key == "axial":
            return self.limits.axial_ramp_max, self.limits.axial_monitor_max
        if key == "transverse":
            return self.limits.trans_ramp_max, self.limits.trans_monitor_max
        raise AdwinError(f"Unsupported coil {coil!r}; expected axial/transverse.")

    def run_ramp(self, request: AdwinRampRequest, timeout_s: float = 90.0,
                 *, should_cancel: Callable[[], bool] | None = None, capture_monitor_peak=False,
                 guard: AfReadbackGuard | AfCommissioningGuard | None = None,
                 observer: AdwinRampObserver | None = None) -> AdwinRampResult:
        """Run the ramp and deliver optional observer snapshots off the polling thread.

        The observer receives the event, request, result if available, and whether
        the result contains a full-ramp monitor peak.
        """
        options = dict(should_cancel=should_cancel, capture_monitor_peak=capture_monitor_peak, guard=guard)
        if observer is None:
            return AdwinAFController._run_ramp(self, request, timeout_s, **options)

        events = SimpleQueue()

        def deliver():
            for event in iter(events.get, None):
                try:
                    observer(*event)
                except Exception:
                    logger.exception("ADwin AF ramp observer failed for %s", event[0])

        def observe(event, result=None):
            events.put((event, replace(request), replace(result) if result is not None else None,
                        result is not None and capture_monitor_peak))

        try:
            Thread(target=deliver, name="ADwin AF ramp observer", daemon=True).start()
        except RuntimeError:
            logger.exception("Could not start the ADwin AF ramp observer")
            return AdwinAFController._run_ramp(self, request, timeout_s, **options)
        try:
            return AdwinAFController._run_ramp(self, request, timeout_s, observe=observe, **options)
        finally:
            events.put(None)

    def _run_ramp(self, request, timeout_s, *, should_cancel, capture_monitor_peak, guard, observe=None):
        self.board.require_confirmed_wiring()
        self.last_ramp_times = None
        for name in ("slope_up", "slope_down", "sine_freq_hz", "io_rate_hz"):
            value = getattr(request, name)
            if isinstance(value, bool) or not math.isfinite(float(value)) or float(value) <= 0:
                raise AdwinError(f"AF ramp {name} must be finite and positive.")
        if request.io_rate_hz > 50000 or request.io_rate_hz / request.sine_freq_hz < 4:
            raise AdwinError("AF ramp exceeds 50 kHz or provides fewer than four samples per period.")
        ramp_limit, monitor_limit = self._coil_limits(request.active_coil)
        for name, limit in (("ramp_peak_voltage", ramp_limit), ("peak_monitor_voltage", monitor_limit)):
            value = getattr(request, name)
            if isinstance(value, bool) or not math.isfinite(float(value)) or not 0 <= value <= min(10., limit):
                raise AdwinError(f"AF ramp {name} exceeds the selected coil's voltage limit.")
        if (request.ramp_mode not in {1, 2, 3} or request.ramp_down_mode not in {0, 1}
                or isinstance(request.hold_ms, bool) or not isinstance(request.hold_ms, int) or request.hold_ms < 0):
            raise AdwinError("AF ramp requires a supported calibrated/clip mode and non-negative integer hold time.")
        if not math.isfinite(float(timeout_s)) or timeout_s <= 0:
            raise AdwinError("AF ramp timeout must be finite and positive.")
        if capture_monitor_peak and request.ramp_mode not in {2, 3}:
            raise AdwinError("Monitor peak capture requires calibrated or fixed-drive clip mode.")
        if self.board.ramp_dac_chan not in (1, 2) or not 1 <= self.board.monitor_adc_chan <= 16:
            raise AdwinError("AF requires a configured DAC in 1..2 and ADC in 1..16.")
        if should_cancel is not None and should_cancel():
            raise AdwinRampCancelled("ADWIN AF ramp cancelled before initialization.")
        drive_limit = request.ramp_peak_voltage
        if guard is not None:
            drive_limit, ramp_limit = guard.register_limits(request, ramp_limit)
        pauses = AdwinAfPauseConstants()
        self.boot_for_relay_selection()
        self.clear_all_processes()
        time.sleep(pauses.boot_to_init_s)
        self.load_process()
        relay_word = self.set_af_relays(request.active_coil, one_chan_on=True)

        self.set_fpar(31, request.slope_up)
        self.set_fpar(32, request.slope_down)
        self.set_fpar(33, request.peak_monitor_voltage)
        self.set_fpar(34, request.sine_freq_hz)
        self.set_fpar(35, drive_limit)
        self.set_fpar(36, ramp_limit)
        self.set_fpar(37, monitor_limit)

        self.set_par(31, request.ramp_mode)
        self.set_par(32, self.board.ramp_dac_chan)
        self.set_par(33, self.board.monitor_adc_chan)
        self.set_par(34, round(1_000_000.0 / request.io_rate_hz * 40.0))
        self.set_par(35, int(request.noise_level))
        self.set_par(36, round(request.hold_ms * request.sine_freq_hz / 1000.0))
        self.set_par(37, round(request.ramp_peak_voltage * request.sine_freq_hz / request.slope_down))
        self.set_par(38, int(request.ramp_down_mode))

        time.sleep(pauses.init_to_run_s)
        started_at = datetime.now()
        if guard is not None:
            record_firing_details(self, guard_mode=guard.mode, guard=guard.evidence(), programmed_drive_v=drive_limit,
                                  programmed_overramp_v=ramp_limit)
        mark_firing_start(self)
        self._start_output_process(self.board.ramp_dac_chan, relay_word)

        start = time.monotonic()
        try:
            if observe is not None:
                observe("start")
            time.sleep(0.1)
            while True:
                if should_cancel is not None and should_cancel():
                    raise AdwinRampCancelled("ADWIN AF ramp cancelled while running.")
                time.sleep(0.2)
                if self.get_par(4) == 7:
                    break
                elapsed = time.monotonic() - start
                self._poll_readback_guard(guard, elapsed)
                if elapsed > timeout_s:
                    raise AdwinError("ADWIN AF ramp timeout while waiting for process completion.")
        except (AfReadbackAbort, _AfReadbackRecoveryError):
            raise
        except Exception as exc:
            stop_result = int(self._dll.ADB_Stop(self.board.process_num, self._dev))
            if stop_result != 0:
                raise AdwinError(f"{exc}; process stop failed with code {stop_result}.") from exc
            raise

        ended_at = datetime.now()
        time.sleep(pauses.end_to_outputs_s)
        time.sleep(0.2)
        out_counter, in_counter = self.get_par(5), self.get_par(6)
        result = AdwinRampResult(
            out_count=max(0, out_counter - 10),
            in_count=max(0, in_counter - 10),
            up_count=self.get_par(7),
            down_start=self.get_par(8),
            monitor_peak_v=self.get_fpar(4),
            ramp_peak_v=self.get_fpar(5),
            down_slope_vps=self.get_fpar(32),
            timestep_s=self.get_fpar(6),
            points_per_period=self.get_fpar(7),
        )
        waveform_requested = request.ramp_mode in (2, 3) and firing_waveform_requested(self)
        if capture_monitor_peak or waveform_requested:
            # Guarded and recorded ramps use the firmware's written sample count.
            # The final zero advances the counter without writing to the array.
            # Retain the count used by direct callers of the monitor-only API.
            adc_available = in_counter - 2 if guard is not None or firing_observation_active(self) else result.in_count
            adc_count = min(1_000_000, adc_available)
            dac_count = min(1_000_000, out_counter - 2)
            if max(in_counter, out_counter) - 2 > 1_000_000:
                record_firing_details(self, capture_truncated=True)
            valid_timing = math.isfinite(result.timestep_s) and result.timestep_s > 0
            try:
                if not valid_timing:
                    raise AdwinError("The AF process returned an invalid sample timestep.")
                if capture_monitor_peak and not 1 <= adc_available <= 1_000_000:
                    raise AdwinError("The AF calibration ADC capture has an invalid sample count.")
                samples = AdwinAFController._read_firing_buffer(self, 31, adc_count)
                retain_firing_adc(self, samples, result.timestep_s, firmware_peak_v=result.monitor_peak_v)
                result.adc_peak_v = max(abs(self.count_to_voltage(value)) for value in (min(samples), max(samples)))
                if capture_monitor_peak:
                    # FPar_4 resets each half-period. Reuse the ADC capture for the peak.
                    result.monitor_peak_v = result.adc_peak_v
            except Exception as exc:
                record_firing_details(self, monitor_capture_warning=f"AF monitor capture unavailable: {exc}")
                if capture_monitor_peak:
                    # Calibration acceptance requires ADC samples as evidence.
                    self.clear_all_processes()
                    time.sleep(pauses.after_clear_s)
                    raise
            if waveform_requested and valid_timing:
                try:
                    retain_firing_dac(self, self._read_firing_buffer(32, dac_count), result.timestep_s)
                except Exception as exc:
                    record_firing_details(self, drive_capture_warning=f"AF drive capture unavailable: {exc}")
        self._complete_readback_guard(guard, result.monitor_peak_v, result.ramp_peak_v)

        self.clear_all_processes()
        self.set_dac(self.board.ramp_dac_chan, 0.0)
        time.sleep(pauses.after_clear_s)
        self.last_ramp_times = started_at, ended_at
        if observe is not None:
            observe("result", result)
        return result

    def _poll_readback_guard(self, guard, elapsed):
        if guard is not None and guard.enabled and elapsed >= guard.settle_s:
            try:
                before = self.get_fpar(5)
                monitor = self.get_fpar(4)
                after = self.get_fpar(5)
            except Exception as exc:
                self._abort_readback(f"AF readback guard could not read ADwin peak telemetry: {exc}")
            reason = guard.mismatch(monitor, before, after)
            if reason:
                self._abort_readback(reason, monitor, after)

    def _complete_readback_guard(self, guard, monitor, drive):
        if isinstance(guard, AfCommissioningGuard):
            warning = guard.observe_peak(monitor, drive)
            if warning:
                record_firing_details(self, guard_warning=warning)
        elif guard is not None:
            reason = guard.mismatch(monitor, drive, drive)
            if reason:
                self._abort_readback(reason, monitor, drive)

    def _read_firing_buffer(self, data_no, count):
        if count <= 0:
            raise AdwinError(f"Data_{data_no} returned an invalid sample count.")
        samples = self.get_data_long(data_no, 1, count)
        if len(samples) != count:
            raise AdwinError(f"Data_{data_no} returned an incomplete buffer.")
        return samples

    def _abort_readback(self, reason, monitor_v=None, drive_v=None):
        record_firing_details(self, guard_trip=reason,
                              guard_monitor_peak_v=monitor_v if monitor_v is not None and math.isfinite(monitor_v) else None,
                              guard_drive_peak_v=drive_v if drive_v is not None and math.isfinite(drive_v) else None)
        try:
            self.recover_safe_field()
        except Exception as exc:
            raise _AfReadbackRecoveryError(f"{reason} Verified AF recovery failed: {exc}") from exc
        raise AfReadbackAbort(reason)

    def run_dense_loopback(
        self,
        request: AdwinDenseCaptureRequest,
        timeout_s: float | None = None,
        should_stop: Callable[[], bool] | None = None,
        *, guard: AfReadbackGuard | AfCommissioningGuard | None = None,
        relay_verified: Callable[[int], None] | None = None,
    ) -> AdwinDenseCaptureResult:
        """Run a dense, board-timed sine capture using the legacy ADwin process.

        Unlike the host-polled loopback path, this loads the ADbasic process onto
        the board, configures its timer/process delay from ``io_rate_hz``, and then
        bulk-reads the captured arrays from DATA_31 / DATA_32 after completion.
        """
        estimated_s = validate_dense_capture_request(request)
        coil = request.active_coil.strip().lower()
        if coil != "off":
            self.board.require_confirmed_wiring()
        timeout_s = max(30.0, estimated_s + 10.0) if timeout_s is None else float(timeout_s)
        if not math.isfinite(timeout_s) or timeout_s < estimated_s:
            raise AdwinError("Dense capture timeout is shorter than its planned ramp/hold/down duration.")
        if should_stop is not None and should_stop():
            raise AdwinError("Dense capture cancelled before output initialization.")
        if coil != "off" and request.diagnostic_ceiling_v is None and request.amplitude_v > self._coil_limits(coil)[0]:
            raise AdwinError("Dense capture amplitude exceeds the selected coil's configured ramp limit.")
        drive_limit, ramp_limit = request.amplitude_v, 10.0
        if guard is not None:
            local_limit, _ = self._coil_limits(coil)
            ramp = AdwinRampRequest(request.ramp_up_slope_vps, request.ramp_down_slope_vps, request.amplitude_v,
                                   request.sine_freq_hz, request.amplitude_v, request.active_coil,
                                   io_rate_hz=request.io_rate_hz)
            drive_limit, ramp_limit = guard.register_limits(ramp, local_limit)
            record_firing_details(self, guard_mode=guard.mode, guard=guard.evidence(), programmed_drive_v=drive_limit,
                                  programmed_overramp_v=ramp_limit)
        self.boot_for_relay_selection()
        self.clear_all_processes()
        self.load_process()
        relay_word = self.set_af_relays(coil, one_chan_on=True)
        if relay_verified is not None:
            relay_verified(relay_word)

        amplitude_v = float(request.amplitude_v)
        sine_freq_hz = float(request.sine_freq_hz)
        io_rate_hz = float(request.io_rate_hz)
        duration_s = float(request.duration_s)

        self.set_fpar(31, float(request.ramp_up_slope_vps))
        self.set_fpar(32, float(request.ramp_down_slope_vps))
        self.set_fpar(33, amplitude_v)
        self.set_fpar(34, sine_freq_hz)
        self.set_fpar(35, drive_limit)
        self.set_fpar(36, ramp_limit)
        self.set_fpar(37, 10.0)

        self.set_par(31, int(request.ramp_mode))
        self.set_par(32, int(request.dac_chan))
        self.set_par(33, int(request.adc_chan))
        self.set_par(34, round(1_000_000.0 / io_rate_hz * 40.0))
        self.set_par(35, int(request.noise_level))
        self.set_par(36, max(1, int(round(duration_s * sine_freq_hz))))
        self.set_par(37, max(1, int(request.ramp_down_periods)))
        self.set_par(38, 1)  # ramp down using number of periods

        mark_firing_start(self)
        self._start_output_process(request.dac_chan, relay_word)

        start = time.monotonic()
        while True:
            if should_stop is not None and should_stop():
                code = int(self._dll.ADB_Stop(self.board.process_num, self._dev))
                self._raise_if_error("Stop_Process", raw_return=code)
                if code != 0:
                    raise AdwinError(f"Dense loopback process stop failed with code {code}.")
                self.clear_all_processes()
                raise AdwinDenseCaptureStopped("Dense loopback capture stopped by user.")
            if self.get_par(4) == 7:
                break
            elapsed = time.monotonic() - start
            self._poll_readback_guard(guard, elapsed)
            if elapsed > timeout_s:
                self._dll.ADB_Stop(self.board.process_num, self._dev)
                self.clear_all_processes()
                raise AdwinError("ADWIN dense loopback timeout while waiting for process completion.")
            time.sleep(0.05)

        time.sleep(max(0.1, min(1.0, duration_s / 4.0)))

        out_counter, in_counter = self.get_par(5), self.get_par(6)
        out_count, in_count = max(0, out_counter - 10), max(0, in_counter - 10)
        up_count = max(0, self.get_par(7))
        down_start = max(0, self.get_par(8))
        timestep_s = float(self.get_fpar(6))
        points_per_period = float(self.get_fpar(7))

        capture_count = min(in_count, out_count) if out_count > 0 else in_count
        if not 1 <= out_count <= 1000000 or not 1 <= in_count <= 1000000 or not math.isfinite(timestep_s) or timestep_s <= 0 or not math.isfinite(points_per_period) or points_per_period < 4:
            raise AdwinError("Dense capture returned invalid timing or data-array counts.")
        adc_count = dac_count = capture_count
        if guard is not None:
            adc_count = min(1_000_000, in_counter - 2)
            dac_count = min(1_000_000, out_counter - 2)
            if max(in_counter, out_counter) - 2 > 1_000_000:
                record_firing_details(self, capture_truncated=True)
        raw_adc = self._read_firing_buffer(31, adc_count)
        raw_dac = self._read_firing_buffer(32, dac_count)
        retain_firing_adc(self, raw_adc, timestep_s)
        retain_firing_dac(self, raw_dac, timestep_s)
        if guard is not None:
            self._complete_readback_guard(guard, max(abs(self.count_to_voltage(v)) for v in raw_adc),
                                          max(abs(self.count_to_voltage(v)) for v in raw_dac))

        steady_start_idx = min(max(up_count - 1, 0), capture_count)
        steady_stop_idx = min(max(down_start - 1, steady_start_idx), capture_count)
        if steady_stop_idx - steady_start_idx >= max(10, int(points_per_period)):
            start_idx = steady_start_idx
            stop_idx = steady_stop_idx
        else:
            start_idx = 0
            stop_idx = capture_count

        dac_v = [self.count_to_voltage(value) for value in raw_dac[start_idx:stop_idx]]
        adc_v = [self.count_to_voltage(value) for value in raw_adc[start_idx:stop_idx]]
        time_s = [i * timestep_s for i in range(len(adc_v))]

        self.clear_all_processes()
        self.set_dac(request.dac_chan, 0.0)
        return AdwinDenseCaptureResult(
            time_s=time_s,
            dac_v=dac_v,
            adc_v=adc_v,
            out_count=out_count,
            in_count=in_count,
            up_count=up_count,
            down_start=down_start,
            timestep_s=timestep_s,
            points_per_period=points_per_period,
            steady_start_idx=start_idx,
            steady_stop_idx=stop_idx,
        )
