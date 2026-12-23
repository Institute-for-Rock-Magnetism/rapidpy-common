"""AF firing history storage and standalone reader."""

from __future__ import annotations

import argparse
import atexit
from array import array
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
from multiprocessing import get_context
import multiprocessing.util  # Register process shutdown before the history drain hook.
import os
from pathlib import Path
from queue import Full, Queue
import re
import sqlite3
from threading import Lock, Thread
from time import sleep
from typing import Callable, Sequence
from uuid import uuid4

from .relay_wiring import load_relay_wiring


_LOG = logging.getLogger(__name__)
_VERSION = 2
_MAX_COUNTS = 1_000_000
_QUEUED_COUNTS = 4 * _MAX_COUNTS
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
        return (Path.home() / Path(override).expanduser()).resolve()
    if os.name == "nt":
        local = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
        return local / "RAPID" / "af_history"
    local = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state")
    return local / "rapid" / "af_history"


def _require_local(root):
    if os.name == "nt":
        import ctypes
        local = root.resolve()
        sync_roots = (os.environ.get(name) for name in ("OneDrive", "OneDriveCommercial", "OneDriveConsumer"))
        if (local.anchor.startswith("\\\\") or ctypes.windll.kernel32.GetDriveTypeW(local.anchor) == 4
                or any(setting and local.is_relative_to(Path(setting).resolve()) for setting in sync_roots)):
            raise ValueError("AF history requires local, unsynced storage. Choose a local RAPID_AF_HISTORY_DIR.")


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


def _standalone_calibration(metadata: dict, path: Path) -> dict | None:
    """Use the existing station curve only when its wiring and frequency match."""
    try:
        modified = path.stat().st_mtime_ns
        fired = datetime.fromisoformat(metadata["utc"])
        if modified > round(fired.timestamp() * 1_000_000) * 1000:
            return None
        config = json.loads(path.read_text(encoding="utf-8"))["af_demag"]
        if path.stat().st_mtime_ns != modified or not config.get("enabled") or config.get("system", "").upper() != "ADWIN":
            return None
        coil = metadata["coil"]
        wiring = load_relay_wiring(config)
        if (int(config.get("board") or 1) != metadata["board"]
                or config.get("monitor_adc_chan") != metadata["monitor_adc_chan"]
                or wiring.safe_off_word != metadata.get("safe_off_word", 0)
                or (wiring.axial_mask, wiring.transverse_mask) != (metadata["axial_relay_mask"], metadata["transverse_relay_mask"])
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
    drive_time_s: list[float] = field(default_factory=list)
    drive_v: list[float] = field(default_factory=list)
    drive_envelope_time_s: list[float] = field(default_factory=list)
    drive_envelope_v: list[float] = field(default_factory=list)
    raw_dac_counts: list[int] | None = None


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
_DRIVE_SCHEMA = """CREATE TABLE drive_waveforms (
    id TEXT PRIMARY KEY REFERENCES firings(id), coefficient INTEGER NOT NULL,
    preview TEXT NOT NULL, envelope TEXT NOT NULL, payload BLOB NOT NULL)"""


def _drive_envelope(counts):
    width = math.ceil(len(counts) / _PREVIEW_BINS)
    envelope = []
    for start in range(0, len(counts), width):
        index = max(range(start, min(start + width, len(counts))), key=lambda i: abs(counts[i] - 32768))
        envelope.append((index, counts[index]))
    return envelope


def _readback_diagnostics(counts, metadata, peak_index):
    """Report clipping and a near-peak, windowed harmonic line spectrum."""
    frequency = metadata["ramp"]["sine_freq_hz"]
    timestep = metadata["timestep_s"]
    period = 1 / (frequency * timestep)
    rail_count = sum(value == 0 or value == 65535 for value in counts)
    plateau = 0
    run = 0
    previous = None
    peak_counts = abs(counts[peak_index] - 32768)
    for count in counts:
        run = run + 1 if previous == count and abs(count - 32768) >= .9 * peak_counts else 1
        plateau = max(plateau, run)
        previous = count
    result = dict(adc_rail_samples=rail_count, clipped=bool(rail_count),
                  flat_top=peak_counts >= 32 and plateau >= max(3, math.ceil(.12 * period)),
                  longest_plateau_samples=plateau, harmonics=[], thd=None)
    if len(counts) < max(16, math.ceil(4 * period)) or peak_counts < 32:
        return result
    up = max(0, (metadata.get("ramp_up_last_point") or 1) - 1)
    down = min(len(counts), (metadata.get("ramp_down_first_point") or 1) - 1)
    if down - up >= 4 * period:
        start, stop = up, min(down, up + round(32 * period))
    else:
        width = min(len(counts), round(8 * period))
        start = max(0, min(peak_index - width // 2, len(counts) - width))
        stop = start + width
    samples = counts[start:stop]
    center = sum(samples) / len(samples)
    weights = [.5 - .5 * math.cos(2 * math.pi * i / (len(samples) - 1)) for i in range(len(samples))]
    values = [(count - center) * weight for count, weight in zip(samples, weights)]
    scale = 2 * _VOLTS_PER_COUNT / sum(weights)
    for order in range(1, 11):
        if order / period >= .5:
            break
        angle = 2 * math.pi * order / period
        real = sum(value * math.cos(i * angle) for i, value in enumerate(values))
        imaginary = sum(value * math.sin(i * angle) for i, value in enumerate(values))
        result["harmonics"].append(dict(order=order, frequency_hz=order * frequency,
                                        amplitude_v=math.hypot(real, imaginary) * scale))
    harmonics = result["harmonics"]
    if len(harmonics) > 1 and harmonics[0]["amplitude_v"] > 10 * _VOLTS_PER_COUNT:
        result["thd"] = math.sqrt(sum(line["amplitude_v"] ** 2 for line in harmonics[1:])) / harmonics[0]["amplitude_v"]
    result["spectrum_start_sample"] = start
    result["spectrum_stop_sample"] = stop
    return result


def _decode_metadata(value):
    metadata = json.loads(value)
    if "measured_peak_mT" in metadata:
        metadata.setdefault("estimated_peak_mT", metadata.pop("measured_peak_mT"))
    if metadata.get("source") == "adwin_comms" and metadata.get("coil") == "off":
        metadata.setdefault("chain", "ADwin loopback")
    elif metadata.get("coil") not in (None, "off"):
        metadata.setdefault("chain", "coil firing")
    return metadata


class AfHistory:
    """Append and query monthly AF history databases. Use off the hardware thread."""

    def __init__(self, root: str | Path | None = None):
        self.root = Path(root) if root is not None else history_directory()

    def append(self, metadata: dict, counts: Sequence[int] | None = None, drive_counts: Sequence[int] | None = None) -> str:
        metadata = dict(metadata)
        if metadata.get("source") == "adwin_comms" and metadata.get("coil") == "off":
            metadata.setdefault("chain", "ADwin loopback")
        utc = _utc(metadata.get("utc", datetime.now(timezone.utc)))
        month = utc[:7]
        firing_id = metadata.get("id") or f"{month}-{uuid4().hex}"
        if not _FIRING_ID.fullmatch(firing_id) or firing_id[:7] != month:
            raise ValueError("Invalid AF history firing ID.")
        if metadata["outcome"] not in _OUTCOMES or metadata["coil"] not in {"axial", "transverse", "off"}:
            raise ValueError("Invalid AF history outcome or coil.")
        count = len(counts) if counts is not None else 0
        drive_count = len(drive_counts) if drive_counts is not None else 0
        waveform = drive_waveform = None
        peak_v = metadata.get("measured_peak_v")
        peak_index = None
        if count or drive_count:
            timestep = metadata["timestep_s"]
            frequency = metadata["ramp"]["sine_freq_hz"]
            if not math.isfinite(timestep) or timestep <= 0 or not math.isfinite(frequency) or frequency <= 0:
                raise ValueError("Invalid AF history sample timing.")
            coefficient = round(131072 * math.cos(2 * math.pi * frequency * timestep))
        if count:
            payload = compress_counts(counts, coefficient)
            waveform = (firing_id, coefficient, _json(_preview(counts)), payload)
            peak_index = max(range(count), key=lambda i: abs(counts[i] - 32768))
            peak_v = abs(counts[peak_index] - 32768) * _VOLTS_PER_COUNT
            metadata["peak_source"] = "adc_samples"
            metadata["readback_diagnostics"] = _readback_diagnostics(counts, metadata, peak_index)
        if drive_count:
            envelope = _drive_envelope(drive_counts)
            drive_waveform = (firing_id, coefficient, _json(_preview(drive_counts)), _json(envelope),
                              compress_counts(drive_counts, coefficient))
            metadata["drive_peak_v"] = max(abs(value - 32768) for _, value in envelope) * _VOLTS_PER_COUNT
            metadata["drive_peak_source"] = "dac_command_samples"
        drive_peak = metadata.get("drive_peak_v")
        if peak_v is not None and drive_peak and drive_peak > 0:
            metadata.update(readback_drive_ratio=peak_v / drive_peak,
                            readback_drive_source=[metadata.get("peak_source"), metadata.get("drive_peak_source")])
        peak_fields = _field_values(metadata.get("calibration"), [peak_v]) if peak_v is not None else None
        metadata.update(id=firing_id, utc=utc, sample_count=count, measured_peak_v=peak_v,
                        drive_sample_count=drive_count, estimated_peak_mT=peak_fields[0] if peak_fields else None,
                        peak_sample_index=peak_index,
                        readback="waveform" if count else "peak_only" if peak_v is not None else "unavailable")
        row = (firing_id, utc, metadata["source"], metadata["coil"], metadata["outcome"],
               metadata.get("specimen"), _json(metadata))
        _require_local(self.root)
        self.root.mkdir(parents=True, exist_ok=True)
        self._insert(self.root / f"{month}.afh.sqlite3", row, waveform, drive_waveform)
        return firing_id

    def _insert(self, path, row, waveform, drive_waveform):
        for attempt in range(5):
            try:
                with closing(sqlite3.connect(path, timeout=1)) as connection, connection:
                    if connection.execute("PRAGMA journal_mode=WAL").fetchone()[0].lower() != "wal":
                        raise sqlite3.OperationalError("AF history could not enable WAL.")
                    connection.execute("PRAGMA synchronous=FULL")
                    connection.execute("BEGIN IMMEDIATE")
                    version = self._version(connection)
                    if version == 0:
                        for statement in _SCHEMA:
                            connection.execute(statement)
                    if version < 2:
                        connection.execute(_DRIVE_SCHEMA)
                        connection.execute(f"PRAGMA user_version={_VERSION}")
                    connection.execute("INSERT INTO firings VALUES (?, ?, ?, ?, ?, ?, ?)", row)
                    if waveform is not None:
                        connection.execute("INSERT INTO waveforms VALUES (?, ?, ?, ?)", waveform)
                    if drive_waveform is not None:
                        connection.execute("INSERT INTO drive_waveforms VALUES (?, ?, ?, ?, ?)", drive_waveform)
                return
            except sqlite3.OperationalError as exc:
                code = getattr(exc, "sqlite_errorcode", 0) & 255
                if attempt == 4 or code not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                    raise
                sleep(.1 * 2 ** attempt)

    @staticmethod
    def _version(connection) -> int:
        version = connection.execute("PRAGMA user_version").fetchone()[0]
        if version not in (0, 1, _VERSION):
            raise ValueError(f"Unsupported AF history database version {version}.")
        return version

    @staticmethod
    def _open(path: Path):
        # Permit SQLite recovery and never create a missing shard.
        _require_local(path.parent)
        return closing(sqlite3.connect(path.resolve().as_uri() + "?mode=rw", uri=True, timeout=10))

    def list_firings(self, *, start_utc=None, end_utc=None, source=None, coil=None, outcome=None,
                     specimen=None, chain=None, operation=None, frequency_hz=None, simulated=None,
                     with_transfer=False, with_metric=None, before=None, limit=None, offset=0) -> list[dict]:
        if offset < 0 or (limit is not None and limit < 0):
            raise ValueError("History limit and offset must be nonnegative.")
        start = _utc(start_utc) if start_utc is not None else None
        end = _utc(end_utc) if end_utc is not None else None
        filters = (("utc >= ?", start), ("utc < ?", end), ("source = ?", source), ("coil = ?", coil),
                   ("outcome = ?", outcome), ("specimen = ?", specimen),
                   ("json_extract(metadata, '$.operation') = ?", operation),
                   ("json_extract(metadata, '$.ramp.sine_freq_hz') = ?", frequency_hz),
                   ("coalesce(json_extract(metadata, '$.simulated'), 0) = ?", simulated),
                   ("""coalesce(json_extract(metadata, '$.chain'), CASE
                       WHEN source = 'adwin_comms' AND coil = 'off' THEN 'ADwin loopback'
                       WHEN coil != 'off' THEN 'coil firing' END) = ?""", chain))
        predicates, arguments = [], []
        for predicate, value in filters:
            if value is not None:
                predicates.append(predicate)
                arguments.append(value)
        if with_transfer:
            predicates.append("json_type(metadata, '$.readback_drive_ratio') IN ('real', 'integer')")
        if with_metric == "estimated_peak_mT":
            predicates.append("""coalesce(json_type(metadata, '$.estimated_peak_mT'),
                               json_type(metadata, '$.measured_peak_mT')) IN ('real', 'integer')""")
        elif with_metric is not None:
            predicates.append("json_type(metadata, ?) IN ('real', 'integer')")
            arguments.append(f"$.{with_metric}")
        if before is not None:
            predicates.append("(utc, id) < (?, ?)")
            arguments.extend(before)
        query = "SELECT metadata FROM firings"
        if predicates:
            query += " WHERE " + " AND ".join(predicates)
        query += " ORDER BY utc DESC, id DESC LIMIT ? OFFSET ?"
        rows = []
        for path in sorted(self.root.glob("????-??.afh.sqlite3"), reverse=True):
            month = path.name[:7]
            if ((start is not None and month < start[:7]) or (end is not None and month > end[:7])
                    or (before is not None and month > before[0][:7])):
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
                rows.extend(_decode_metadata(row[0]) for row in connection.execute(query, (*arguments, remaining, offset)))
                offset = 0
        return rows

    def _record(self, firing_id: str, columns: str, drive_columns: str, drive_column_count: int):
        match = _FIRING_ID.fullmatch(firing_id)
        if not match:
            raise KeyError(firing_id)
        path = self.root / f"{match[1]}.afh.sqlite3"
        if path.is_file():
            with self._open(path) as connection:
                version = self._version(connection)
                if version:
                    join = "LEFT JOIN drive_waveforms AS drive USING (id)" if version >= 2 else ""
                    if version < 2:
                        drive_columns = ", ".join(["NULL"] * drive_column_count)
                    row = connection.execute(
                        f"""SELECT metadata, {columns}, {drive_columns}
                            FROM firings LEFT JOIN waveforms AS adc USING (id) {join} WHERE id = ?""",
                        (firing_id,),
                    ).fetchone()
                    if row is not None:
                        return (_decode_metadata(row[0]), *row[1:])
        raise KeyError(firing_id)

    @staticmethod
    def _trace(metadata, indexes, counts, *, raw=None, drive=(), envelope=(), raw_dac=None) -> FiringTrace:
        volts = [(value - 32768) * _VOLTS_PER_COUNT for value in counts]
        times = [i * metadata["timestep_s"] for i in indexes]
        dt = metadata.get("timestep_s")
        drive_times, drive_volts = [], []
        for index, value in drive:
            drive_times.append(index * dt)
            drive_volts.append((value - 32768) * _VOLTS_PER_COUNT)
        return FiringTrace(metadata, times, volts, _field_values(metadata.get("calibration"), volts), raw,
                           drive_times, drive_volts,
                           [i * dt for i, _ in envelope], [abs(v - 32768) * _VOLTS_PER_COUNT for _, v in envelope],
                           raw_dac)

    def load_waveform(self, firing_id: str) -> FiringTrace:
        metadata, coefficient, payload, dac_coefficient, dac_payload, envelope = self._record(
            firing_id, "adc.coefficient, adc.payload", "drive.coefficient, drive.payload, drive.envelope", 3)
        counts = decompress_counts(payload, metadata["sample_count"], coefficient) if payload is not None else None
        dac = decompress_counts(dac_payload, metadata["drive_sample_count"], dac_coefficient) if dac_payload is not None else None
        return self._trace(metadata, range(len(counts or ())), counts or (), raw=counts,
                           drive=enumerate(dac or ()), envelope=json.loads(envelope) if envelope else (), raw_dac=dac)

    def load_preview(self, firing_id: str) -> FiringTrace:
        metadata, preview, drive, envelope = self._record(firing_id, "adc.preview", "drive.preview, drive.envelope", 2)
        indexes, counts = zip(*json.loads(preview)) if preview is not None else ((), ())
        return self._trace(metadata, indexes, counts, drive=json.loads(drive) if drive else (),
                           envelope=json.loads(envelope) if envelope else ())

    def compare(self, firing_ids: Sequence[str], *, preview=True) -> list[FiringTrace]:
        load = self.load_preview if preview else self.load_waveform
        return [load(firing_id) for firing_id in firing_ids]

    def peak_series(self, *, coil: str, **filters) -> list[dict]:
        return self.list_firings(coil=coil, **filters)

    def transfer_series(self, *, coil: str, **filters) -> list[dict]:
        """Return newest-first firing metadata with a readback/DAC peak ratio."""
        return self.peak_series(coil=coil, with_transfer=True, **filters)

    def export_csv(self, firing_id: str, path: str | Path) -> None:
        trace = self.load_waveform(firing_id)
        with Path(path).open("x", encoding="utf-8", newline="") as handle:
            handle.write("# " + _json(trace.metadata) + "\n")
            writer = csv.writer(handle)
            writer.writerow(("time_s", "raw_adc_count", "monitor_v", "field_mT", "raw_dac_count", "drive_v"))
            fields = trace.field_mT if trace.field_mT is not None else [None] * len(trace.time_s)
            for i in range(max(len(trace.time_s), len(trace.drive_time_s))):
                adc = (trace.raw_adc_counts[i], trace.monitor_v[i], fields[i]) if i < len(trace.time_s) else (None,) * 3
                dac = (trace.raw_dac_counts[i], trace.drive_v[i]) if i < len(trace.drive_time_s) else (None, None)
                writer.writerow((i * trace.metadata["timestep_s"], *adc, *dac))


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
    drive_counts: Sequence[int] | None = None
    timestep_s: float | None = None
    firmware_peak_v: float | None = None
    capture_waveform: bool = False


def _storage_process(connection):
    with connection:
        while True:
            try:
                job = connection.recv()
            except EOFError:
                break
            if job is None:
                break
            root, config_path, metadata, counts, drive_counts = job
            try:
                if (metadata["calibration"] is None and metadata["source"] in {"af_tuner", "af_clip_test"}
                        and metadata["coil"] != "off"):
                    metadata["calibration"] = _standalone_calibration(metadata, config_path)
                AfHistory(root).append(metadata, counts, drive_counts)
            except Exception as exc:
                connection.send(f"{type(exc).__name__}: {exc}")
            else:
                connection.send(None)


class _HistoryWriter:
    def __init__(self):
        self.pending = Queue(maxsize=8)
        self.dropped = None
        self._lock = Lock()
        self._thread = None
        self._sample_count = 0
        self._closed = False

    def start(self):
        with self._lock:
            if self._closed:
                raise RuntimeError("AF history writer has closed.")
            if self._thread is None:
                self._thread = Thread(target=self._write, name="AF history handoff", daemon=True)
                self._thread.start()

    def submit(self, observation: _FiringObservation) -> None:
        self.start()
        samples = len(observation.counts or ()) + len(observation.drive_counts or ())
        with self._lock:
            if self._closed:
                raise RuntimeError("AF history writer has closed.")
            try:
                if self._sample_count + samples > _QUEUED_COUNTS:
                    raise Full
                self.pending.put_nowait((observation, samples))
                self._sample_count += samples
            except Full:
                self.dropped = (observation.warning, observation.metadata["id"])

    def _write(self) -> None:
        ctx = get_context("spawn")
        connection = process = None
        while (item := self.pending.get()) is not None:
            observation, samples = item
            try:
                if connection is None:
                    parent, child = ctx.Pipe()
                    worker = ctx.Process(target=_storage_process, args=(child,), name="AF history storage", daemon=True)
                    with child:
                        try:
                            worker.start()
                        except Exception:
                            parent.close()
                            raise
                    connection, process = parent, worker
                metadata = dict(observation.metadata, ramp=asdict(observation.request))
                connection.send((history_directory(), _config_path(), metadata,
                                 observation.counts, observation.drive_counts))
                if not connection.poll(60):
                    raise TimeoutError("storage process did not respond")
                error = connection.recv()
                if error:
                    _warn(observation.warning, f"AF history could not save {metadata['id']}: {error}")
            except Exception as exc:
                _warn(observation.warning, f"AF history could not save {observation.metadata['id']}: {exc}")
                if connection is not None:
                    connection.close()
                    if process.is_alive():
                        process.terminate()
                    process.join(timeout=1)
                    connection = process = None
            finally:
                self.pending.task_done()
                with self._lock:
                    self._sample_count -= samples
                    dropped, self.dropped = self.dropped, None
            if dropped is not None:
                warning, firing_id = dropped
                _warn(warning, f"AF history queue full. One or more firings were dropped, including {firing_id}.")
            # Release the last job before blocking for more data.
            del item, observation
        if connection is not None:
            with connection:
                try:
                    connection.send(None)
                except OSError:
                    pass
            process.join(timeout=1)
        self.pending.task_done()

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            thread = self._thread
        if thread is not None:
            try:
                self.pending.put(None, timeout=4)
                thread.join(timeout=8)
            except Full:
                pass
            if thread.is_alive():
                _warn(None, "AF history did not finish writing before application exit.")


_WRITER = _HistoryWriter()
atexit.register(_WRITER.close)
_ACTIVE_FIRING: ContextVar[_FiringObservation | None] = ContextVar("af_history_firing", default=None)
_CONTEXT: ContextVar[dict | None] = ContextVar("af_history_context", default=None)


def start_history_writer():
    if os.environ.get("RAPID_AF_HISTORY_DISABLED") != "1":
        try:
            _WRITER.start()
        except Exception as exc:
            _warn(None, f"AF history writer could not start: {exc}")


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


def firing_observation_active(controller):
    observation = _ACTIVE_FIRING.get()
    return observation is not None and observation.controller is controller


def firing_waveform_requested(controller):
    observation = _ACTIVE_FIRING.get()
    return observation is not None and observation.controller is controller and observation.capture_waveform


def record_firing_details(controller, **details):
    observation = _ACTIVE_FIRING.get()
    if observation is not None and observation.controller is controller:
        observation.metadata.update(details)


def retain_firing_adc(controller, counts: Sequence[int], timestep_s: float, *, firmware_peak_v=None) -> None:
    """Pass ownership of an already-read host buffer to the observer without copying."""
    observation = _ACTIVE_FIRING.get()
    if observation is not None and observation.controller is controller:
        observation.counts = counts
        observation.timestep_s = timestep_s
        observation.firmware_peak_v = firmware_peak_v


def retain_firing_dac(controller, counts, timestep_s):
    observation = _ACTIVE_FIRING.get()
    if observation is not None and observation.controller is controller:
        observation.drive_counts = counts
        observation.timestep_s = timestep_s


def _submit(observation) -> None:
    try:
        observation.controller = None
        _WRITER.submit(observation)
    except Exception as exc:
        _warn(observation.warning, f"AF history could not queue {observation.metadata['id']}: {exc}")


def run_observed(controller, method, request, *, source, operation, warning=None, firmware_version=None,
                 calibration=None, commanded_peak_mT=None, capture_waveform=False, on_waveform=None, **options):
    """Observe a controller call. A calibration factory is evaluated after the ramp.

    ``on_waveform(adc_counts, dac_counts, timestep_s)`` receives a completed run's samples.
    """
    commissioning = getattr(options.get("guard"), "mode", None) == "commissioning"
    saving = os.environ.get("RAPID_AF_HISTORY_DISABLED") != "1" or commissioning
    if not saving and on_waveform is None:
        return method(request, **options)
    observation = _FiringObservation(controller, request, {}, warning, capture_waveform=capture_waveform or commissioning)
    token = _ACTIVE_FIRING.set(observation)
    result = error = None
    try:
        result = method(request, **options)
        if on_waveform is not None and observation.counts is not None and observation.drive_counts is not None:
            on_waveform(observation.counts, observation.drive_counts, observation.timestep_s)
        return result
    except BaseException as exc:
        error = exc
        raise
    finally:
        _ACTIVE_FIRING.reset(token)
        if observation.utc is not None and saving:
            try:
                context = dict(_CONTEXT.get() or {})
                meter = context.pop("_meter_readback", None)
                board = controller.board
                message = str(error) if error is not None else ""
                from .af_readback_guard import AfReadbackAbort
                cancelled = (isinstance(error, (AfReadbackAbort, InterruptedError)) or "cancelled" in message
                             or "stopped by user" in message) and "stop failed" not in message
                observed = observation.metadata
                for key in ("monitor_capture_warning", "drive_capture_warning", "guard_warning"):
                    if key in observed:
                        _warn(warning, observed[key])
                peak_v = _finite(getattr(result, "monitor_peak_v", observed.get("guard_monitor_peak_v")))
                timestep = observation.timestep_s if observation.timestep_s is not None else getattr(result, "timestep_s", None)
                drive_peak_v = _finite(getattr(result, "ramp_peak_v", observed.get("guard_drive_peak_v")))
                points_per_period = getattr(result, "points_per_period", None)
                observation.metadata = dict(
                    {**context, **observed}, id=f"{observation.utc[:7]}-{uuid4().hex}", utc=observation.utc,
                    source=source, operation=operation, coil=request.active_coil.strip().lower(), outcome=(
                        "ok" if error is None else "aborted" if cancelled else "fault"), message=message,
                    board=board.board_num, process=board.process_num, process_file=board.process_file,
                    boot_file=board.boot_file, firmware_version=firmware_version or None,
                    monitor_adc_chan=getattr(request, "adc_chan", board.monitor_adc_chan),
                    ramp_dac_chan=getattr(request, "dac_chan", board.ramp_dac_chan),
                    axial_relay_mask=board.axial_relay_mask, transverse_relay_mask=board.trans_relay_mask,
                    commanded_peak_mT=commanded_peak_mT, calibration=calibration() if callable(calibration) else calibration,
                    chain="ADwin loopback" if source == "adwin_comms" and request.active_coil == "off" else "coil firing",
                    simulated=context.get("simulated", False),
                    firmware_monitor_peak_v=_finite(observation.firmware_peak_v) if observation.counts is not None else peak_v,
                    measured_peak_v=peak_v, peak_source="firmware_fpar4" if peak_v is not None else None,
                    drive_peak_v=drive_peak_v, timestep_s=_finite(timestep),
                    drive_peak_source="firmware_fpar5" if drive_peak_v is not None else None,
                    points_per_period=_finite(points_per_period),
                    input_count=getattr(result, "in_count", None), output_count=getattr(result, "out_count", None),
                    ramp_up_last_point=getattr(result, "up_count", None), ramp_down_first_point=getattr(result, "down_start", None),
                )
                if meter is None:
                    _submit(observation)
                else:
                    meter.firing = observation
            except Exception as exc:
                _warn(warning, f"AF history could not prepare the firing record: {exc}")


def _finite(value):
    return value if value is not None and math.isfinite(value) else None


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
