"""Guarded, non-blocking producer binding for a single source and epoch."""
from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from itertools import count
from typing import TYPE_CHECKING

from .model import (
    Axis, AxisGeometry, CaptureReading, Channel, PickupPoint, Provenance, Source, Stamp, TwinObservation, ValueKind,
)
from .store import TwinStore, _DROP

if TYPE_CHECKING:
    from rapidpy_common.squid_stream import SquidTrace


@dataclass(frozen=True, slots=True)
class _Operation:
    feed: TwinFeed
    channel: Channel
    role: str
    identity: str


_operations: ContextVar[tuple[_Operation, ...]] = ContextVar("twin_operations", default=())


@contextmanager
def operation_scope(channel: Channel, role: str, *, feed: TwinFeed | None = None,
                    child: bool = False) -> Iterator[str | None]:
    """Reuse an outer operation by channel; issue a child for each physical command."""
    stack = _operations.get()
    if feed is None and stack:
        feed = stack[-1].feed
    if feed is None or not feed.available:
        yield None
        return
    parent = next((item for item in reversed(stack)
                   if item.channel == channel and item.feed._store is feed._store
                   and item.feed.epoch == feed.epoch), None)
    identity = (parent.identity if parent is not None and not child
                else f"{feed.epoch}:{feed.source_session}:{next(feed._operations)}")
    token = _operations.set((*stack, _Operation(feed, channel, role, identity)))
    try:
        yield identity
    finally:
        _operations.reset(token)


class TwinFeed:
    def __init__(self, store: TwinStore, *, epoch: int, source: Source, source_session: str,
                 provenance: Provenance, now: Callable[[], float]) -> None:
        self._store = store
        self._epoch = epoch
        self._source = source
        self._session = source_session
        self._provenance = provenance
        self._now = now
        self._sequences = count(1)
        self._operations = count(1)
        self._drops = store._bind(epoch, source, source_session, provenance)

    @property
    def epoch(self) -> int:
        return self._epoch

    @property
    def provenance(self):
        return self._provenance

    @property
    def source_session(self) -> str:
        return self._session

    @property
    def geometry(self):
        return self._store._state.snapshot.geometry

    @property
    def available(self) -> bool:
        return self._drops is not None and self._store._state.snapshot.epoch == self.epoch

    def retire(self) -> None:
        """Invalidate a producer binding while retaining the last accepted state."""
        with self._store._lock:
            self._drops = None

    def same_epoch_as(self, other: TwinFeed) -> bool:
        return self._store is other._store and self.epoch == other.epoch

    def operation_scope(self, channel: Channel, role: str, *, child: bool = False):
        return operation_scope(channel, role, feed=self, child=child)

    def emit(self, event_kind: str, build: Callable[[Stamp], TwinObservation], *,
             kind: ValueKind, operation_id: str | None = None) -> bool:
        if not self.available:
            return False
        store = self._store
        drops = self._drops
        if not store._lock.acquire(blocking=False):
            if drops is not None:
                drops.append(_DROP)
            return False
        try:
            if not self.available:
                return False
            stamp = Stamp(self.epoch, self._source, self._session, next(self._sequences),
                          self._now(), self._provenance, kind)
            return store._publish_locked(build(stamp), event_kind, operation_id, stamp)
        except Exception:
            drops.append(_DROP)
            return False
        finally:
            store._lock.release()


def capture_reading(stamp: Stamp, trace: SquidTrace, *, lift_axis: AxisGeometry,
                    specimen_height_cm: float | None, squid_gain: tuple[float | None, ...] | None,
                    range_factor: float | None) -> CaptureReading:
    """Map bounded, already captured XYZ/position pairs on a vertical segment.

    The caller supplies range, gain and height only when established for the
    captured samples. The trace's clock is relative to its own start.
    """
    from bisect import bisect_right

    from .geometry import finite, to_axis_units

    if (trace.motion.get("segment") not in ("descent", "ascent") or specimen_height_cm is None
            or squid_gain is None or range_factor is None or tuple(trace.timing.axes) != ("X", "Y", "Z")
            or lift_axis.axis is not Axis.LIFT or lift_axis.unit_per_count is None):
        return CaptureReading(stamp)
    scales = tuple(finite(gain * range_factor) if gain is not None else None for gain in squid_gain)
    if any(scale is None or scale == 0 for scale in scales):
        return CaptureReading(stamp)

    count = len(trace.samples)
    keep = min(count, 64)
    shift = stamp.t_s - trace.duration_s
    points = []
    for i in range(keep):
        sample = trace.samples[0 if keep == 1 else i * (count - 1) // (keep - 1)]
        t_s = finite(sample.t_s)
        if t_s is None:
            continue
        index = bisect_right(trace.positions, t_s, key=lambda entry: entry.t_s) - 1
        if index < 0:
            continue
        position = trace.positions[index]
        if t_s - position.t_s > trace.timing.interval_s:
            continue
        carriage = to_axis_units(position.position, lift_axis)
        moment = tuple(finite(raw * scale) for raw, scale in zip(sample.raw, scales))
        if carriage is not None and len(moment) == 3 and None not in moment:
            z = finite(carriage - specimen_height_cm / 2)
            if z is not None:
                points.append(PickupPoint(z, shift + t_s, moment, ValueKind.OBSERVED, stamp.provenance))
    return CaptureReading(stamp, tuple(points))
