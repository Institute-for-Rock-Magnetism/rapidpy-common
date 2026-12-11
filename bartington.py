"""One-shot serial communication check for a Bartington MS2 meter."""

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


def probe_ms2(
    port: str,
    *,
    preferred: str = "",
    raw_trace: Callable[[str, bytes], None] | None = None,
) -> MS2ProbeResult | None:
    """Send one non-zeroing measurement request per mode to the chosen port."""
    framings = sorted(MS2_FRAMINGS, key=lambda framing: framing != preferred)
    payload = b"M" + MS2_COMMAND_END
    baud, _, bits, _ = framings[0].split(",")
    with serial.Serial(
        baudrate=int(baud), bytesize=int(bits), parity=serial.PARITY_NONE,
        stopbits=serial.STOPBITS_TWO, timeout=MS2_REPLY_TIMEOUT_S, write_timeout=1,
    ) as line:
        line.rts = False
        line.dtr = True
        line.port = port
        line.open()
        for framing in framings:
            baud, _, bits, _ = framing.split(",")
            line.baudrate = int(baud)
            line.bytesize = int(bits)
            line.reset_input_buffer()
            if line.write(payload) != len(payload):
                raise serial.SerialException(f"Short MS2 command write on {port}.")
            if raw_trace:
                raw_trace("TX", payload)
            reply = line.read_until(MS2_COMMAND_END, size=64)
            if reply and raw_trace:
                raw_trace("RX", reply)
            if _MEASUREMENT.fullmatch(reply):
                return MS2ProbeResult(framing, reply)
    return None
