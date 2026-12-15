"""Fail-closed Bartington susceptibility bridge serial transport.

The legacy VB6 ``frmSusceptibilityMeter`` protocol sends ``Z`` (zero) or
``M`` (measure) followed by CRLF and waits for a CR-terminated ASCII reply.
This module preserves that narrow, evidenced boundary without claiming that
coil motion, holder subtraction, or physical calibration has been accepted.
"""
from __future__ import annotations

from dataclasses import dataclass
import math
import re
import threading
import time
from typing import Callable

import serial

from rapidpy_common.communication_log import CommunicationEvent, CommunicationLogger
from rapidpy_common.bartington import MS2_COMMAND_END, ms2_command


class SusceptibilityTransportError(RuntimeError):
    """Raised when bridge configuration, transport, or response data is invalid."""


@dataclass(frozen=True)
class SusceptibilityTransportConfig:
    port: str
    baud: int = 1200
    parity: str = "N"
    bytesize: int = 8
    stopbits: float = 2.0
    read_timeout_s: float = 0.1
    response_timeout_s: float = 35.0
    scale_factor: float = 1.0
    vb6_timing: bool = False
    command_terminator: bytes = b"\r\n"

    def validate(self) -> None:
        if not str(self.port).strip():
            raise SusceptibilityTransportError("Susceptibility bridge serial port is not configured.")
        if self.command_terminator not in {MS2_COMMAND_END, b"\r\n"}:
            raise SusceptibilityTransportError("Susceptibility command terminator must be CR or CRLF.")
        if int(self.baud) <= 0:
            raise SusceptibilityTransportError("Susceptibility bridge baud rate must be positive.")
        if str(self.parity).upper() not in {"N", "E", "O", "M", "S"}:
            raise SusceptibilityTransportError(
                f"Unsupported susceptibility bridge parity: {self.parity!r}."
            )
        if int(self.bytesize) not in {5, 6, 7, 8}:
            raise SusceptibilityTransportError(
                f"Unsupported susceptibility bridge data bits: {self.bytesize!r}."
            )
        if float(self.stopbits) not in {1.0, 1.5, 2.0}:
            raise SusceptibilityTransportError(
                f"Unsupported susceptibility bridge stop bits: {self.stopbits!r}."
            )
        if float(self.read_timeout_s) <= 0 or float(self.response_timeout_s) <= 0:
            raise SusceptibilityTransportError("Susceptibility bridge timeouts must be positive.")
        if not math.isfinite(float(self.scale_factor)) or float(self.scale_factor) <= 0:
            raise SusceptibilityTransportError(
                "Susceptibility bridge scale factor must be finite and positive."
            )


class SusceptibilitySerialClient:
    """Thread-safe serial client for the VB6-evidenced zero/measure protocol."""

    def __init__(
        self,
        config: SusceptibilityTransportConfig,
        *,
        serial_factory: Callable[..., object] | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        logger: CommunicationLogger | None = None,
        raw_trace: Callable[[str, bytes], None] | None = None,
    ) -> None:
        config.validate()
        self.config = config
        self._serial_factory = serial_factory
        self._clock = clock
        self._sleep = sleep
        self._raw_trace = raw_trace
        self.measurement_lag_s: float | None = None
        self._serial: object | None = None
        self._connection_failed = False
        self._lock = threading.RLock()
        self._logger = logger or CommunicationLogger(
            "SUSCEPTIBILITY", port=str(config.port), max_payload_chars=2048
        )

    @property
    def is_connected(self) -> bool:
        transport = self._serial
        return (not self._connection_failed and transport is not None
                and getattr(transport, "is_open", None) is True)

    def communication_events(self) -> tuple[CommunicationEvent, ...]:
        return tuple(self._logger.transcript.events)

    def connect(self) -> None:
        with self._lock:
            if self.is_connected:
                return
            if self._serial is not None:
                self.close()  # Settle a retained original handle before replacement.
            try:
                factory = self._serial_factory or serial.Serial
                transport = factory(
                    port=None,
                    baudrate=int(self.config.baud),
                    bytesize=int(self.config.bytesize),
                    parity=str(self.config.parity).upper(),
                    stopbits=float(self.config.stopbits),
                    timeout=0 if self.config.vb6_timing else float(self.config.read_timeout_s),
                    write_timeout=float(self.config.read_timeout_s),
                    xonxoff=False,
                    rtscts=False,
                    dsrdtr=False,
                )
                self._serial = transport
                transport.dtr = True
                transport.rts = False
                transport.port = str(self.config.port)
                transport.open()
                if getattr(transport, 'is_open', None) is not True:
                    raise SusceptibilityTransportError('Serial transport did not report an open connection.')
            except Exception as exc:
                self._connection_failed = True
                self._logger.error(f"connect failed: {exc}")
                if self._serial is not None:
                    try:
                        self.close()
                    except Exception as close_error:
                        raise SusceptibilityTransportError(
                            f'Bridge connection failed: {exc}; cleanup failed, original handle retained: {close_error}'
                        ) from exc
                raise SusceptibilityTransportError(
                    f"Unable to open susceptibility bridge {self.config.port}:{self.config.baud}: {exc}"
                ) from exc
            self._connection_failed = False
            self.measurement_lag_s = None
            self._logger.info(
                f"connected {self.config.port}:{self.config.baud} "
                f"{self.config.parity},{self.config.bytesize},{self.config.stopbits:g}"
            )

    def close(self) -> None:
        with self._lock:
            transport = self._serial
            if transport is None:
                return
            try:
                transport.close()
                if getattr(transport, 'is_open', True) is not False:
                    raise SusceptibilityTransportError('Original susceptibility serial handle remains open after close.')
            except Exception as exc:
                self._logger.error(f'close failed; original handle retained: {exc}')
                raise
            self._serial = None
            self._connection_failed = False
            self._logger.info("disconnected")

    def zero(self, *, settle_timeout_s: float | None = None) -> str:
        """Zero the bridge. A standalone MS2 may be silent during the zero cycle."""

        with self._lock:
            timeout = self._response_timeout()
            if settle_timeout_s is not None:
                timeout = max(timeout, settle_timeout_s)
            response = self._exchange(
                "Z", detail="zero susceptibility bridge", timeout_s=timeout,
                allow_silence=settle_timeout_s is not None,
            )
            if settle_timeout_s is not None and response:
                text = response[:-1].strip(" \t")
                if text != "OK" and not (_DECIMAL.fullmatch(text) and float(text) == 0):
                    raise SusceptibilityTransportError(
                        f"Unexpected susceptibility zero reply: {response!r}."
                    )
            return response

    def calibrate_lag(self) -> float:
        """Time one measurement with the VB6 30 s lag allowance plus 1 s."""

        with self._lock:
            self.measurement_lag_s = None
            start = self._clock()
            self._measure(31.0)
            self.measurement_lag_s = self._clock() - start
            return self.measurement_lag_s

    def measure(self) -> float:
        """Return one finite, scale-adjusted bridge reading."""

        return self.measure_with_reply()[0]

    def measure_with_reply(self) -> tuple[float, str]:
        """Return the scaled reading and its complete wire reply."""

        with self._lock:
            if self.config.vb6_timing and self.measurement_lag_s is None:
                self.calibrate_lag()
                self._sleep(0.5)
            return self._measure(self._response_timeout())

    def _response_timeout(self) -> float:
        if self.config.vb6_timing:
            return (self.measurement_lag_s or 0.0) + 1.0
        return self.config.response_timeout_s

    def _measure(self, timeout_s: float) -> tuple[float, str]:
        response = self._exchange("M", detail="measure susceptibility", timeout_s=timeout_s)
        text = response[:-1].strip(" \t") if self.config.vb6_timing else response[:-1].strip()
        try:
            if self.config.vb6_timing and not _DECIMAL.fullmatch(text):
                raise ValueError(text)
            raw_value = float(text)
        except ValueError as exc:
            self._logger.error("measure response is not numeric", payload=response)
            raise SusceptibilityTransportError(
                f"Susceptibility bridge returned a non-numeric measurement: {text!r}."
            ) from exc
        value = raw_value * float(self.config.scale_factor)
        if not math.isfinite(value):
            self._logger.error("measure response is non-finite", payload=response)
            raise SusceptibilityTransportError(
                f"Susceptibility bridge returned a non-finite measurement: {text!r}."
            )
        return value, response

    def _exchange(
        self, command: str, *, detail: str, timeout_s: float, allow_silence: bool = False
    ) -> str:
        with self._lock:
            transport = self._require_connected()
            payload = ms2_command(command, self.config.command_terminator)
            try:
                transport.rts = False
                for method_name in ("reset_output_buffer", "reset_input_buffer"):
                    method = getattr(transport, method_name, None)
                    if callable(method):
                        method()
                self._logger.sent(payload.decode("ascii"), detail=detail)
                written = getattr(transport, "write")(payload)
                if self._raw_trace:
                    self._raw_trace("TX", payload[:written])
                if written is not None and int(written) != len(payload):
                    raise SusceptibilityTransportError(
                        f"short write ({written}/{len(payload)} bytes)"
                    )
                if not self.config.vb6_timing:
                    flush = getattr(transport, "flush", None)
                    if callable(flush):
                        flush()
                response = self._read_cr_terminated(transport, timeout_s, allow_silence)
            except Exception as exc:
                if isinstance(exc, SusceptibilityTransportError):
                    wrapped = exc
                else:
                    wrapped = SusceptibilityTransportError(str(exc))
                self._logger.error(f"{detail} failed: {wrapped}", payload=payload.decode("ascii"))
                if wrapped is exc:
                    raise
                raise wrapped from exc
            if response:
                self._logger.received(response, detail=detail)
            return response

    def _require_connected(self) -> object:
        if not self.is_connected or self._serial is None:
            raise SusceptibilityTransportError("Susceptibility bridge is not connected.")
        return self._serial

    def _read_cr_terminated(self, transport: object, timeout_s: float, allow_silence: bool) -> str:
        deadline = self._clock() + timeout_s
        raw = bytearray()
        try:
            while True:
                if self.config.vb6_timing:
                    self._sleep(0.1)
                chunk = getattr(transport, "read")(1)
                if chunk:
                    if not isinstance(chunk, (bytes, bytearray)):
                        raise SusceptibilityTransportError("serial read returned non-byte data")
                    raw.extend(chunk)
                if raw.endswith(b"\r") or self._clock() > deadline:
                    break
        finally:
            if raw and self._raw_trace:
                self._raw_trace("RX", bytes(raw))
        if not raw:
            if allow_silence:
                return ""
            raise SusceptibilityTransportError(
                f"Susceptibility bridge returned an empty response (timeout after {timeout_s:g} s)."
            )
        if not raw.endswith(b"\r"):
            raise SusceptibilityTransportError(
                f"Susceptibility bridge returned an unterminated partial response: {bytes(raw)!r}."
            )
        try:
            return bytes(raw).decode("ascii")
        except UnicodeDecodeError as exc:
            raise SusceptibilityTransportError(
                f"Susceptibility bridge returned non-ASCII bytes: {bytes(raw)!r}."
            ) from exc


_DECIMAL = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[Ee][+-]?[0-9]+)?")
