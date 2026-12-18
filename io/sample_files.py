"""Add results to the sample's own files beside the .sam file, as VB6 did.

VB6 kept one folder per sample set. Every measurement added a line to the sample
file, and to the ``.rmg``, ``<step>.UP`` and ``<step>.stat`` files in that
folder. Lines are only ever added. Existing text, from VB6 or from anyone's
editing, stays as it is.

Each addition is first written to a small record in RAPID's data folder. If a
file is busy, for example open in Excel, the record is kept and added later.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import time
import uuid

from rapidpy_common.data_model import MeasurementStep, SpecimenMeta
from rapidpy_common.io import vb6_format
from rapidpy_common.io.rmg_writer import RmgTreatment, rmg_rows
from rapidpy_common.io.specimen_writer import specimen_row
from rapidpy_common.paths import absolute_io_path
from rapidpy_common.specimen_paths import contained_path

PENDING_DIRECTORY = '.rapidpy-sample-files'
_BUSY_SECONDS = 3.


class SampleFiles:
    def __init__(self, folder: str | Path, pending: str | Path, *, instrument: str = '',
                 backup: str | Path | None = None):
        self.folder = Path(folder).resolve()
        self.instrument = instrument
        self._pending = Path(pending)
        self._backup = Path(backup) if backup else None

    def check(self, name: str) -> list[str]:
        """Add anything still waiting, then make sure this sample's files can be changed.

        Returns messages about other folders. Raises if this one isn't ready.
        """
        self.check_access(name)
        messages = []
        for folder, message in self._add_waiting():
            if folder == self.folder:
                raise ValueError(message)
            messages.append(message)
        return messages

    def check_access(self, name: str) -> None:
        if not self.folder.is_dir():
            raise ValueError(f"The sample folder {self.folder} isn't available.")
        for file in (name, f'{name}.rmg'):
            path = self._path(self.folder, file)
            if path.exists():
                try:
                    with path.open('r+b'):
                        pass
                except OSError as exc:
                    raise ValueError(f"RAPID can't add results to {self.folder / file}. "
                                     f"Close any program that has it open, then start again. ({exc})") from exc

    def add_up(self, name: str, treatment: RmgTreatment, blocks, statistics, moment) -> str:
        """Record the Up side. VB6 adds the sample's result line after the Down side."""
        return self._add(name, self._raw_files(name, treatment, blocks, statistics, moment))

    def add_step(self, meta: SpecimenMeta, step: MeasurementStep, treatment: RmgTreatment, *, blocks=(),
                 statistics=None, susceptibility: float = 0., axis_sd_emu=None, sample_height_cm=None,
                 holder_emu=None) -> str:
        """Add one result. Returns a message if a file is busy; the result is then kept and added later."""
        volume = meta.volume if meta.volume > 0 else 1.
        rows = rmg_rows(step, susceptibility, meta=meta, treatment=treatment, axis_sd_emu=axis_sd_emu,
                        sample_height_cm=sample_height_cm, holder_emu=holder_emu, instrument=self.instrument)
        files = [
            (meta.name, vb6_format.sample_header(meta.comment, meta.core_plate_strike, meta.core_plate_dip,
                                                 meta.bedding_strike, meta.bedding_dip, volume),
             specimen_row(step, treatment, self.instrument)),
            (f'{meta.name}.rmg', vb6_format.rmg_header(meta.name, meta.comment, volume), rows),
        ]
        files += self._raw_files(meta.name, treatment, blocks, statistics, step.timestamp)
        return self._add(meta.name, files)

    def _raw_files(self, name, treatment, blocks, statistics, moment):
        if not blocks or statistics is None:
            return []  # a backend without raw readings has nothing to record here
        label, whole = vb6_format.step_label(treatment.step_type, treatment.level, treatment.bias_field_g,
                                             treatment.spin_speed_rps)
        # VB6 named these files by its six-character label, so AFmax100 and AFmax200 shared one.
        stem = ''.join('-' if char in '<>:"/\\|?*' else char for char in whole or label)
        return [(f'{stem}.UP', vb6_format.UP_HEADER + '\r\n', vb6_format.up_rows(name, blocks, moment)),
                (f'{stem}.stat', vb6_format.STAT_HEADER + '\r\n', vb6_format.stat_row(name, statistics) + '\r\n')]

    # -- adding ------------------------------------------------------------

    @staticmethod
    def _path(folder: Path, file: str) -> Path:
        return absolute_io_path(contained_path(folder, file, output=True))

    def _add(self, name, files) -> str:
        if not files:
            return ''
        record = dict(folder=str(self.folder), sample=name, backup=str(self._backup or ''), files=[
            dict(file=file, header=header, rows=rows, size=self._size(self._path(self.folder, file)))
            for file, header, rows in files])
        pending = absolute_io_path(self._pending)
        pending.mkdir(parents=True, exist_ok=True)
        # Waiting records are added in name order. Windows' clock can repeat, so never reuse a stamp.
        stamps = [int(path.name[:20]) for path in pending.glob('*.json') if path.name[:20].isdigit()]
        stamp = max([time.time_ns(), *(value + 1 for value in stamps)])
        target = pending / f'{stamp:020d}-{uuid.uuid4().hex[:8]}.json'
        part = target.with_suffix('.part')
        with part.open('x', encoding='utf-8') as stream:
            json.dump(record, stream)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(part, target)
        return ' '.join(message for _, message in self._add_waiting())

    def _add_waiting(self) -> list[tuple[Path | None, str]]:
        """Add every waiting record in order. A folder that fails keeps its later records waiting too."""
        failed: dict[Path, str] = {}
        notes = []
        pending = absolute_io_path(self._pending)
        for path in sorted(pending.glob('*.json')) if pending.is_dir() else ():
            record = json.loads(path.read_text(encoding='utf-8'))
            folder = Path(record['folder'])
            if folder in failed:
                continue
            try:
                for entry in record['files']:
                    self._append(self._path(folder, entry['file']), entry)
            except (OSError, ValueError) as exc:
                failed[folder] = (f"{record['sample']}'s result is saved but isn't in {folder} yet. "
                                  f"Close any program using the files there. RAPID adds it next time. ({exc})")
                continue
            path.unlink()
            if record['backup']:
                problem = self._copy_backup(folder, record)
                if problem:
                    notes.append((None, problem))
        return [*failed.items(), *notes]

    @staticmethod
    def _size(path: Path) -> int:
        try:
            return path.stat().st_size
        except FileNotFoundError:
            return 0

    def _append(self, path: Path, entry) -> None:
        rows = entry['rows'].encode('latin-1', 'replace')
        deadline = time.monotonic() + _BUSY_SECONDS
        while True:
            try:
                with path.open('r+b' if path.exists() else 'x+b') as stream:
                    end = stream.seek(0, os.SEEK_END)
                    # An interrupted attempt may already have added all or part of these lines.
                    stream.seek(min(entry['size'], end))
                    added = stream.read()
                    if rows in added:
                        return
                    new_file = entry['header'].encode('latin-1', 'replace') + rows
                    whole = new_file if entry['size'] == 0 else rows
                    if end == 0:
                        rows = new_file
                    elif added and whole.startswith(added):
                        rows = whole[len(added):]
                    else:
                        stream.seek(end - 1)
                        if stream.read(1) != b'\n':
                            rows = b'\r\n' + rows  # a hand-edited last line without an ending
                    stream.seek(end)
                    stream.write(rows)
                    stream.flush()
                    os.fsync(stream.fileno())
                return
            except PermissionError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(.2)

    @staticmethod
    def _copy_backup(folder: Path, record) -> str:
        """VB6's BackupSpecFile. The set's own files are already complete if this copy fails."""
        try:
            target = Path(record['backup']) / folder.name
            for entry in record['files'][:2]:
                copy = absolute_io_path(target / entry['file'])
                copy.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(absolute_io_path(folder / entry['file']), copy)
        except OSError as exc:
            return f"{record['sample']}'s result is saved, but the backup copy failed: {exc}"
        return ''
