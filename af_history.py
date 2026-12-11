"""Version 1 AF history storage and standalone reader. No hardware imports."""

from __future__ import annotations

import argparse
import atexit
from bisect import bisect_right
from contextlib import closing, contextmanager
from contextvars import ContextVar
import csv
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from hashlib import sha256
import json
import logging
import lzma
import math
import os
from pathlib import Path
from queue import Full, Queue
import re
import sqlite3
from threading import Lock, Thread
from typing import Callable, Sequence
from uuid import uuid4


_LOG = logging.getLogger(__name__)
_VERSION = 1
_MAX_COUNTS = 1_000_000
_PREVIEW_BINS = 512
_FIRING_ID = re.compile(r"(\d{4}-\d{2})-[0-9a-f]{32}")
_OUTCOMES = {"ok", "aborted", "fault"}
_VOLTS_PER_COUNT = 20.0 / 65536


def _config_path() -> Path:
    return Path(os.environ.get("RAPID_CONFIG") or Path.home() / ".rapid" / "config.json").expanduser()


def history_directory() -> Path:
    """Resolve the same station history folder in every RapidPy app."""
    override = os.environ.get("RAPID_AF_HISTORY_DIR", "").strip()
    if override:
        return Path.home() / Path(override).expanduser()
    config = _config_path()
    try:
        directory = json.loads(config.read_text(encoding="utf-8")).get("general", {}).get("data_dir", "")
        if directory.strip():
            return config.parent / Path(directory).expanduser() / "af_history"
    except FileNotFoundError:
        pass
    except (OSError, ValueError, AttributeError):
        _LOG.warning("Could not read RAPID history data directory from %s", config, exc_info=True)
    return Path.home() / ".rapidpy" / "af_history"


def _utc(value: str | datetime) -> str:
    date = datetime.fromisoformat(value) if isinstance(value, str) else value
    if date.utcoffset() is None:
        raise ValueError("AF history timestamps require a UTC offset.")
    return date.astimezone(timezone.utc).isoformat(timespec="microseconds")


def _json(value) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def coil_calibration(source: str, points: Sequence[Sequence[float]]) -> dict | None:
    """Build a portable inverse field calibration from accepted monitor/field pairs."""
    try:
        curve = [(float(volts), float(field_mT)) for volts, field_mT in points]
    except (TypeError, ValueError, OverflowError):
        return None
    curve = [(0.0, 0.0), *(point for point in curve if point != (0.0, 0.0))]
    if (not isinstance(source, str) or not source.strip() or len(curve) < 3
            or any(not math.isfinite(v) for point in curve for v in point)
            or any(u[0] >= v[0] or u[1] >= v[1] for u, v in zip(curve, curve[1:]))):
        return None
    calibration = {"source": source, "monitor_V_to_mT": curve}
    return {**calibration, "id": sha256(_json(calibration).encode("utf-8")).hexdigest()}


def _field_values(calibration: dict | None, monitor_v: Sequence[float]) -> list[float] | None:
    if calibration is None:
        return None
    volts, fields = zip(*calibration["monitor_V_to_mT"])
    slopes = [(b - a) / (v - u) for a, b, u, v in zip(fields, fields[1:], volts, volts[1:])]
    values = []
    for value in monitor_v:
        magnitude = abs(value)
        index = min(bisect_right(volts, magnitude) - 1, len(slopes) - 1)
        values.append(math.copysign(fields[index] + (magnitude - volts[index]) * slopes[index], value))
    return values


def _standalone_calibration(metadata: dict) -> dict | None:
    """Use the existing station curve only when its wiring and frequency match."""
    path = _config_path()
    try:
        modified = path.stat().st_mtime_ns
        fired = datetime.fromisoformat(metadata["utc"])
        if modified > round(fired.timestamp() * 1_000_000) * 1000:
            return None
        config = json.loads(path.read_text(encoding="utf-8"))["af_demag"]
        if path.stat().st_mtime_ns != modified or not config.get("enabled") or config.get("system", "").upper() != "ADWIN":
            return None
        coil = metadata["coil"]
        if (int(config.get("board") or 1) != metadata["board"]
                or config.get("monitor_adc_chan") != metadata["monitor_adc_chan"]
                or config.get("axial_relay_bit") != metadata["axial_relay_bit"]
                or config.get("transverse_relay_bit") != metadata["transverse_relay_bit"]
                or not config.get(f"{coil}_calibrated")
                or not math.isclose(float(config[f"{coil}_frequency_hz"]), metadata["ramp"]["sine_freq_hz"], rel_tol=1e-6)):
            return None
        return coil_calibration(config["calibration_source"], config[f"{coil}_calibration"])
    except (OSError, ValueError, AttributeError, TypeError, KeyError, OverflowError):
        return None


def compress_counts(counts: Sequence[int], coefficient: int) -> bytes:
    """Encode exact uint16 ADC counts as byte-shuffled predictive residuals in XZ."""
    size = len(counts)
    if not 0 < size <= _MAX_COUNTS:
        raise ValueError("Invalid AF history sample count.")
    residuals = bytearray(2 * size)
    previous2 = previous = 0
    for index, count in enumerate(counts):
        if not 0 <= count <= 65535:
            raise ValueError("AF history requires unsigned 16-bit ADC counts.")
        centered = count - 32768
        predicted = (coefficient * previous + 32768) // 65536 - previous2
        residual = (centered - predicted + 32768) % 65536 - 32768
        zigzag = (residual << 1) ^ (residual >> 15)
        residuals[index] = zigzag & 255
        residuals[index + size] = zigzag >> 8
        previous2, previous = previous, centered
    return lzma.compress(residuals, preset=3)


def decompress_counts(payload: bytes, size: int, coefficient: int) -> list[int]:
    if not 0 < size <= _MAX_COUNTS:
        raise ValueError("Invalid AF history sample count.")
    decoder = lzma.LZMADecompressor(format=lzma.FORMAT_XZ, memlimit=64 * 1024**2)
    residuals = decoder.decompress(payload, max_length=2 * size + 1)
    if len(residuals) != 2 * size or not decoder.eof or decoder.unused_data:
        raise ValueError("Invalid AF history waveform payload.")
    counts = []
    previous2 = previous = 0
    for low, high in zip(memoryview(residuals)[:size], memoryview(residuals)[size:]):
        zigzag = low | high << 8
        residual = (zigzag >> 1) ^ -(zigzag & 1)
        predicted = (coefficient * previous + 32768) // 65536 - previous2
        count = (predicted + residual + 32768) % 65536
        counts.append(count)
        previous2, previous = previous, count - 32768
    return counts


def _preview(counts: Sequence[int]) -> list[list[int]]:
    """Keep each bin's extrema in sample order, with exact sample indices."""
    width = math.ceil(len(counts) / _PREVIEW_BINS)
    points = []
    for start in range(0, len(counts), width):
        indexes = range(start, min(start + width, len(counts)))
        low = min(indexes, key=counts.__getitem__)
        high = max(indexes, key=counts.__getitem__)
        points.extend([i, counts[i]] for i in sorted({low, high}))
    return points


@dataclass(frozen=True)
class FiringTrace:
    metadata: dict
    time_s: list[float]
    monitor_v: list[float]
    field_mT: list[float] | None
    raw_adc_counts: list[int] | None = None


_SCHEMA = (
    """CREATE TABLE firings (
        id TEXT PRIMARY KEY, utc TEXT NOT NULL, source TEXT NOT NULL, coil TEXT NOT NULL,
        outcome TEXT NOT NULL, specimen TEXT, metadata TEXT NOT NULL)""",
    "CREATE INDEX firings_utc ON firings(utc DESC, id DESC)",
    "CREATE INDEX firings_source ON firings(source, utc DESC)",
    "CREATE INDEX firings_coil ON firings(coil, utc DESC)",
    "CREATE INDEX firings_outcome ON firings(outcome, utc DESC)",
    "CREATE INDEX firings_specimen ON firings(specimen, utc DESC)",
    """CREATE TABLE waveforms (
        id TEXT PRIMARY KEY REFERENCES firings(id), coefficient INTEGER NOT NULL,
        preview TEXT NOT NULL, payload BLOB NOT NULL)""",
)


class AfHistory:
    """Append and query monthly AF history databases. Use off the hardware thread."""

    def __init__(self, root: str | Path | None = None):
        self.root = Path(root) if root is not None else history_directory()

    def append(self, metadata: dict, counts: Sequence[int] | None = None) -> str:
        metadata = dict(metadata)
        utc = _utc(metadata.get("utc", datetime.now(timezone.utc)))
        month = utc[:7]
        firing_id = metadata.get("id") or f"{month}-{uuid4().hex}"
        if not _FIRING_ID.fullmatch(firing_id) or firing_id[:7] != month:
            raise ValueError("Invalid AF history firing ID.")
        if metadata["outcome"] not in _OUTCOMES or metadata["coil"] not in {"axial", "transverse", "off"}:
            raise ValueError("Invalid AF history outcome or coil.")
        count = len(counts) if counts is not None else 0
        waveform = None
        peak_v = metadata.get("measured_peak_v")
        peak_index = None
        if count:
            timestep = metadata["timestep_s"]
            frequency = metadata["ramp"]["sine_freq_hz"]
            if not math.isfinite(timestep) or timestep <= 0 or not math.isfinite(frequency) or frequency <= 0:
                raise ValueError("Invalid AF history sample timing.")
            coefficient = round(131072 * math.cos(2 * math.pi * frequency * timestep))
            payload = compress_counts(counts, coefficient)
            waveform = (firing_id, coefficient, _json(_preview(counts)), payload)
            peak_index = max(range(count), key=lambda i: abs(counts[i] - 32768))
            peak_v = abs(counts[peak_index] - 32768) * _VOLTS_PER_COUNT
            metadata["peak_source"] = "adc_samples"
        peak_fields = _field_values(metadata.get("calibration"), [peak_v]) if peak_v is not None else None
        metadata.update(id=firing_id, utc=utc, sample_count=count, measured_peak_v=peak_v,
                        measured_peak_mT=peak_fields[0] if peak_fields else None, peak_sample_index=peak_index,
                        readback="waveform" if count else "peak_only" if peak_v is not None else "unavailable")
        row = (firing_id, utc, metadata["source"], metadata["coil"], metadata["outcome"],
               metadata.get("specimen"), _json(metadata))
        self.root.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.root / f"{month}.afh.sqlite3", timeout=10)) as connection, connection:
            connection.execute("PRAGMA synchronous=FULL")
            connection.execute("BEGIN IMMEDIATE")
            if self._version(connection) == 0:
                for statement in _SCHEMA:
                    connection.execute(statement)
                connection.execute(f"PRAGMA user_version={_VERSION}")
            connection.execute("INSERT INTO firings VALUES (?, ?, ?, ?, ?, ?, ?)", row)
            if waveform is not None:
                connection.execute("INSERT INTO waveforms VALUES (?, ?, ?, ?)", waveform)
        return firing_id

    @staticmethod
    def _version(connection) -> int:
        version = connection.execute("PRAGMA user_version").fetchone()[0]
        if version not in (0, _VERSION):
            raise ValueError(f"Unsupported AF history database version {version}.")
        return version

    @staticmethod
    def _open(path: Path):
        # Permit SQLite to recover a hot rollback journal, and never create a missing shard.
        return closing(sqlite3.connect(path.resolve().as_uri() + "?mode=rw", uri=True, timeout=10))

    def list_firings(self, *, start_utc=None, end_utc=None, source=None, coil=None, outcome=None,
                     specimen=None, limit=None, offset=0) -> list[dict]:
        if offset < 0 or (limit is not None and limit < 0):
            raise ValueError("History limit and offset must be nonnegative.")
        start = _utc(start_utc) if start_utc is not None else None
        end = _utc(end_utc) if end_utc is not None else None
        filters = (("utc >= ?", start), ("utc < ?", end), ("source = ?", source), ("coil = ?", coil),
                   ("outcome = ?", outcome), ("specimen = ?", specimen))
        predicates, arguments = [], []
        for predicate, value in filters:
            if value is not None:
                predicates.append(predicate)
                arguments.append(value)
        query = "SELECT metadata FROM firings"
        if predicates:
            query += " WHERE " + " AND ".join(predicates)
        query += " ORDER BY utc DESC, id DESC LIMIT ? OFFSET ?"
        rows = []
        for path in sorted(self.root.glob("????-??.afh.sqlite3"), reverse=True):
            month = path.name[:7]
            if (start is not None and month < start[:7]) or (end is not None and month > end[:7]):
                continue
            remaining = -1 if limit is None else limit - len(rows)
            if remaining == 0:
                break
            with self._open(path) as connection:
                if self._version(connection) == 0:
                    continue
                if offset:
                    count_query = "SELECT count(*) FROM firings" + (" WHERE " + " AND ".join(predicates) if predicates else "")
                    shard_count = connection.execute(count_query, arguments).fetchone()[0]
                    if offset >= shard_count:
                        offset -= shard_count
                        continue
                rows.extend(json.loads(row[0]) for row in connection.execute(query, (*arguments, remaining, offset)))
                offset = 0
        return rows

    def _record(self, firing_id: str, columns: str):
        match = _FIRING_ID.fullmatch(firing_id)
        if not match:
            raise KeyError(firing_id)
        path = self.root / f"{match[1]}.afh.sqlite3"
        if path.is_file():
            with self._open(path) as connection:
                if self._version(connection):
                    row = connection.execute(
                        f"SELECT metadata, {columns} FROM firings LEFT JOIN waveforms USING (id) WHERE id = ?",
                        (firing_id,),
                    ).fetchone()
                    if row is not None:
                        return (json.loads(row[0]), *row[1:])
        raise KeyError(firing_id)

    @staticmethod
    def _trace(metadata, indexes, counts, *, raw=None) -> FiringTrace:
        volts = [(value - 32768) * _VOLTS_PER_COUNT for value in counts]
        times = [i * metadata["timestep_s"] for i in indexes]
        return FiringTrace(metadata, times, volts, _field_values(metadata.get("calibration"), volts), raw)

    def load_waveform(self, firing_id: str) -> FiringTrace:
        metadata, coefficient, payload = self._record(firing_id, "coefficient, payload")
        if payload is None:
            return self._trace(metadata, (), ())
        counts = decompress_counts(payload, metadata["sample_count"], coefficient)
        return self._trace(metadata, range(len(counts)), counts, raw=counts)

    def load_preview(self, firing_id: str) -> FiringTrace:
        metadata, preview = self._record(firing_id, "preview")
        indexes, counts = zip(*json.loads(preview)) if preview is not None else ((), ())
        return self._trace(metadata, indexes, counts)

    def compare(self, firing_ids: Sequence[str], *, preview=True) -> list[FiringTrace]:
        load = self.load_preview if preview else self.load_waveform
        return [load(firing_id) for firing_id in firing_ids]

    def peak_series(self, *, coil: str, **filters) -> list[dict]:
        return self.list_firings(coil=coil, **filters)

    def export_csv(self, firing_id: str, path: str | Path) -> None:
        trace = self.load_waveform(firing_id)
        with Path(path).open("x", encoding="utf-8", newline="") as handle:
            handle.write("# " + _json(trace.metadata) + "\n")
            writer = csv.writer(handle)
            writer.writerow(("time_s", "raw_adc_count", "monitor_v", "field_mT"))
            fields = trace.field_mT if trace.field_mT is not None else [None] * len(trace.time_s)
            writer.writerows(zip(trace.time_s, trace.raw_adc_counts or (), trace.monitor_v, fields))


def _warn(warning: Callable[[str], None] | None, message: str) -> None:
    try:
        _LOG.warning(message)
    except Exception:
        pass
    if warning is not None:
        try:
            warning(f"[WARNING] {message}")
        except Exception:
            pass


@dataclass
class _FiringObservation:
    controller: object
    request: object
    metadata: dict
    warning: Callable[[str], None] | None
    utc: str | None = None
    counts: Sequence[int] | None = None
    timestep_s: float | None = None
    firmware_peak_v: float | None = None


class _HistoryWriter:
    def __init__(self):
        self.pending = Queue(maxsize=8)
        self.dropped = None
        self._start_lock = Lock()
        self._thread = None

    def submit(self, observation: _FiringObservation) -> None:
        if self._thread is None:
            with self._start_lock:
                if self._thread is None:
                    thread = Thread(target=self._write, name="AF history writer", daemon=True)
                    thread.start()
                    self._thread = thread
        try:
            self.pending.put_nowait(observation)
        except Full:
            # Coalesce overload warnings without retaining the dropped waveforms.
            self.dropped = (observation.warning, observation.metadata["id"])

    def _write(self) -> None:
        while (observation := self.pending.get()) is not None:
            try:
                metadata = dict(observation.metadata, ramp=asdict(observation.request))
                if (metadata["calibration"] is None and metadata["source"] in {"af_tuner", "af_clip_test"}
                        and metadata["coil"] != "off"):
                    metadata["calibration"] = _standalone_calibration(metadata)
                AfHistory().append(metadata, observation.counts)
            except Exception as exc:
                _warn(observation.warning, f"AF history could not save {observation.metadata['id']}: {exc}")
            finally:
                self.pending.task_done()
            dropped = self.dropped
            if dropped is not None:
                self.dropped = None
                warning, firing_id = dropped
                _warn(warning, f"AF history queue full. One or more firings were dropped, including {firing_id}.")
        self.pending.task_done()

    def close(self) -> None:
        if self._thread is not None:
            try:
                self.pending.put(None, timeout=1)
                self._thread.join(timeout=4)
            except Full:
                pass
            if self._thread.is_alive():
                _warn(None, "AF history did not finish writing before application exit.")


_WRITER = _HistoryWriter()
atexit.register(_WRITER.close)
_ACTIVE_FIRING: ContextVar[_FiringObservation | None] = ContextVar("af_history_firing", default=None)
_CONTEXT: ContextVar[dict | None] = ContextVar("af_history_context", default=None)


@contextmanager
def firing_context(**details):
    """Attach caller context such as operator, step, specimen and run identity."""
    token = _CONTEXT.set({**(_CONTEXT.get() or {}), **details})
    try:
        yield
    finally:
        _CONTEXT.reset(token)


@dataclass
class MeterReadback:
    peak_mT: float | None = None
    firing: _FiringObservation | None = field(default=None, repr=False)


@contextmanager
def meter_readback():
    """Let an existing post-ramp meter reading annotate this firing on handoff."""
    reading = MeterReadback()
    with firing_context(_meter_readback=reading):
        try:
            yield reading
        finally:
            if reading.firing is not None:
                reading.firing.metadata["gaussmeter_peak_mT"] = reading.peak_mT
                _submit(reading.firing)


def mark_firing_start(controller) -> None:
    """Mark an existing board start attempt. No board I/O."""
    observation = _ACTIVE_FIRING.get()
    if observation is not None and observation.controller is controller:
        observation.utc = datetime.now(timezone.utc).isoformat(timespec="microseconds")


def retain_firing_adc(controller, counts: Sequence[int], timestep_s: float, *, firmware_peak_v=None) -> None:
    """Pass ownership of an already-read host buffer to the observer without copying."""
    observation = _ACTIVE_FIRING.get()
    if observation is not None and observation.controller is controller:
        observation.counts = counts
        observation.timestep_s = timestep_s
        observation.firmware_peak_v = firmware_peak_v


def _submit(observation) -> None:
    try:
        observation.controller = None
        _WRITER.submit(observation)
    except Exception as exc:
        _warn(observation.warning, f"AF history could not queue {observation.metadata['id']}: {exc}")


def run_observed(controller, method, request, *, source, operation, warning=None, firmware_version=None,
                 calibration=None, commanded_peak_mT=None, **options):
    """Observe a controller call. A calibration factory is evaluated after the ramp."""
    if os.environ.get("RAPID_AF_HISTORY_DISABLED") == "1":
        return method(request, **options)
    observation = _FiringObservation(controller, request, {}, warning)
    token = _ACTIVE_FIRING.set(observation)
    result = error = None
    try:
        result = method(request, **options)
        return result
    except BaseException as exc:
        error = exc
        raise
    finally:
        _ACTIVE_FIRING.reset(token)
        if observation.utc is not None:
            try:
                context = dict(_CONTEXT.get() or {})
                meter = context.pop("_meter_readback", None)
                board = controller.board
                message = str(error) if error is not None else ""
                cancelled = (isinstance(error, InterruptedError) or "cancelled" in message
                             or "stopped by user" in message) and "stop failed" not in message
                peak_v = getattr(result, "monitor_peak_v", None)
                timestep = observation.timestep_s if observation.timestep_s is not None else getattr(result, "timestep_s", None)
                observation.metadata = dict(
                    context, id=f"{observation.utc[:7]}-{uuid4().hex}", utc=observation.utc,
                    source=source, operation=operation, coil=request.active_coil.strip().lower(), outcome=(
                        "ok" if error is None else "aborted" if cancelled else "fault"), message=message,
                    board=board.board_num, process=board.process_num, process_file=board.process_file,
                    boot_file=board.boot_file, firmware_version=firmware_version or None,
                    monitor_adc_chan=getattr(request, "adc_chan", board.monitor_adc_chan),
                    ramp_dac_chan=getattr(request, "dac_chan", board.ramp_dac_chan),
                    axial_relay_bit=board.axial_relay_bit, transverse_relay_bit=board.trans_relay_bit,
                    commanded_peak_mT=commanded_peak_mT, calibration=calibration() if callable(calibration) else calibration,
                    firmware_monitor_peak_v=peak_v if observation.counts is None else observation.firmware_peak_v,
                    measured_peak_v=peak_v, peak_source="firmware_fpar4" if peak_v is not None else None,
                    drive_peak_v=getattr(result, "ramp_peak_v", None), timestep_s=timestep,
                    points_per_period=getattr(result, "points_per_period", None),
                    input_count=getattr(result, "in_count", None), output_count=getattr(result, "out_count", None),
                    ramp_up_last_point=getattr(result, "up_count", None), ramp_down_first_point=getattr(result, "down_start", None),
                )
                if meter is None:
                    _submit(observation)
                else:
                    meter.firing = observation
            except Exception as exc:
                _warn(warning, f"AF history could not prepare the firing record: {exc}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, help="directory containing monthly AF history files")
    commands = parser.add_subparsers(dest="command", required=True)
    listing = commands.add_parser("list", help="print JSON firing metadata")
    listing.add_argument("--coil", choices=("axial", "transverse", "off"))
    listing.add_argument("--limit", type=int, default=20)
    export = commands.add_parser("export", help="export one firing's samples and metadata")
    export.add_argument("firing_id")
    export.add_argument("path", type=Path)
    args = parser.parse_args()
    history = AfHistory(args.root)
    if args.command == "list":
        for metadata in history.list_firings(coil=args.coil, limit=args.limit):
            print(_json(metadata))
    else:
        history.export_csv(args.firing_id, args.path)


if __name__ == "__main__":
    main()
