"""Shared serial commands and communication checks for a Bartington MS2 meter."""

from contextlib import closing
from dataclasses import dataclass
import re
from typing import Callable

import serial


# Bartington OM0408 §§5.6, 5.8 documents three rear-panel modes and a
# signed four-digit frame. At ×0.1 an MS2B cycle can take 15 seconds.
MS2_FRAMINGS = ("1200,N,8,2", "1200,N,7,2", "9600,N,8,2")
MS2_COMMAND_END = b"\r"
MS2_REPLY_TIMEOUT_S = 17.0
_MEASUREMENT = re.compile(rb"[+-][0-9]{4}\r")


@dataclass(frozen=True)
class MS2ProbeResult:
    framing: str
    reply: bytes


def prepare_ms2_serial(port: str, *, dtr: bool, rts: bool, **settings) -> serial.Serial:
    """Configure modem outputs before opening the serial handle."""
    line = serial.Serial(port=None, **settings)
    line.dtr = dtr
    line.rts = rts
    line.port = port
    return line


def ms2_command(command: str, terminator: bytes = MS2_COMMAND_END) -> bytes:
    """Encode a measurement or zero command, with CR by default."""
    if command not in {"M", "Z"} or terminator not in (MS2_COMMAND_END, b"\r\n"):
        raise ValueError("Choose M or Z with a CR or CRLF terminator.")
    return command.encode("ascii") + terminator


def write_ms2_bytes(
    line: serial.Serial, payload: bytes, raw_trace: Callable[[str, bytes], None] | None,
) -> None:
    written = line.write(payload)
    if written and raw_trace:
        raw_trace("TX", payload[:written])
    if written != len(payload):
        raise serial.SerialException(f"Short MS2 write on {line.port} ({written}/{len(payload)} bytes).")


def probe_ms2(
    port: str,
    *,
    preferred: str = "",
    raw_trace: Callable[[str, bytes], None] | None = None,
) -> MS2ProbeResult | None:
    """Send one non-zeroing measurement request per mode to the chosen port."""
    framings = sorted(MS2_FRAMINGS, key=lambda framing: framing != preferred)
    payload = ms2_command("M")
    baud, parity, bits, stops = framings[0].split(",")
    with closing(prepare_ms2_serial(
        port, dtr=True, rts=False, baudrate=int(baud), bytesize=int(bits), parity=parity,
        stopbits=int(stops), timeout=MS2_REPLY_TIMEOUT_S, write_timeout=1,
    )) as line:
        line.open()
        for framing in framings:
            baud, _, bits, _ = framing.split(",")
            line.baudrate = int(baud)
            line.bytesize = int(bits)
            line.reset_input_buffer()
            write_ms2_bytes(line, payload, raw_trace)
            reply = line.read_until(MS2_COMMAND_END, size=64)
            if reply and raw_trace:
                raw_trace("RX", reply)
            if _MEASUREMENT.fullmatch(reply):
                return MS2ProbeResult(framing, reply)
    return None
