"""In-memory device doubles shared by the module test suites. Never open hardware."""
from __future__ import annotations

import threading


class FakeSerial:
    def __init__(self, **kwargs):
        self.port = kwargs["port"]
        self.kwargs = kwargs
        self.is_open = True
        self.writes = []

    def write(self, value):
        self.writes.append(value)

    def flush(self): pass
    def reset_input_buffer(self): pass
    def reset_output_buffer(self): pass
    def close(self): self.is_open = False
    def read_until(self, _terminator): return b"@16 ACK 0000\r"


class FakeVacuumSerial:
    def __init__(self, responses: dict[str, str]) -> None:
        self.is_open = True
        self.rts = False
        self.writes: list[bytes] = []
        self._responses = dict(responses)
        self._buffer = b""

    def reset_input_buffer(self) -> None:
        self._buffer = b""

    def reset_output_buffer(self) -> None:
        return None

    def write(self, payload: bytes) -> int:
        self.writes.append(payload)
        if payload != b"\r":
            command = payload.decode("ascii")
            response = self._responses.get(command)
            if response is not None:
                self._buffer = (response + "\r").encode("ascii")
        return len(payload)

    def flush(self) -> None:
        return None

    def read(self, size: int = 1) -> bytes:
        chunk, self._buffer = self._buffer[:size], self._buffer[size:]
        return chunk


class SquidReading:
    def __init__(self, counts: float, dvm: float) -> None:
        self.counts = counts
        self.dvm = dvm


class FakeStreamClient:
    """Minimal 2G client: counts and DVM follow a programmable function of time."""

    def __init__(self, *, fail_after: int | None = None, block_event: threading.Event | None = None) -> None:
        self.calls: list[tuple] = []
        self._latches = 0
        self._fail_after = fail_after
        self._block_event = block_event

    def latch(self, axis="A", *, settle_s=0.0, count_hold_s=None, data_hold_s=None):
        if self._block_event is not None:
            self._block_event.wait(5.0)
        self._latches += 1
        if self._fail_after is not None and self._latches > self._fail_after:
            raise OSError("serial link dropped")
        self.calls.append(("latch", count_hold_s, data_hold_s))
        return (f"{axis}LC", f"{axis}LD")

    def read_axis(self, axis, *, range_value=1.0):
        self.calls.append(("read_axis", axis))
        return SquidReading(counts=2.0, dvm=0.25 * "XYZ".index(axis) + self._latches)

    def read_axis_data(self, axis):
        self.calls.append(("read_axis_data", axis))
        return 0.25 * "XYZ".index(axis) + self._latches
