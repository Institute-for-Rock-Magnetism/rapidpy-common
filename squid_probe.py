"""Non-configuring 2G SQUID identity check on a caller-owned 1200,8N1 port."""
from __future__ import annotations

import math
import re
from threading import Event
import time

import serial


_NUMBER = re.compile(rb"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?")


def probe_squid(
    transport: serial.Serial, *, stop: Event | None = None, deadline: float = math.inf,
) -> tuple[str, str] | None:
    """Latch once. Require two complete, finite numeric X replies before matching."""
    if stop is None:
        stop = Event()

    def send(command: bytes) -> bool:
        if stop.is_set() or time.monotonic() >= deadline:
            return False
        frame = b"\r" + command + b"\r"
        return transport.write(frame) == len(frame)

    def query(command: bytes) -> str | None:
        transport.reset_input_buffer()
        if not send(command):
            return None
        until = min(deadline, time.monotonic() + 0.35)
        reply = bytearray()
        while not stop.is_set() and time.monotonic() < until:
            byte = transport.read(1)
            if byte == b"\r":
                value = reply.strip()
                if not value:
                    reply.clear()
                    continue
                if _NUMBER.fullmatch(value) and math.isfinite(float(value)):
                    return value.decode("ascii")
                return None
            reply.extend(byte)
        return None

    transport.reset_input_buffer()
    transport.reset_output_buffer()
    for command, delay in ((b"ALC", 0.08), (b"ALD", 0.12)):
        if not send(command) or stop.wait(min(delay, deadline - time.monotonic())):
            return None
    count = query(b"XSC")
    if count is None:
        return None
    data = query(b"XSD")
    return (count, data) if data is not None else None
