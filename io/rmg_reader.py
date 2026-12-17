"""Read both VB6's complete RMG rows and the earlier sparse sidecars."""

from collections.abc import Iterable
from datetime import datetime
from pathlib import Path
import csv
import math

from rapidpy_common.data_model import RmgRecord


def read_rmg(path: str | Path) -> list[RmgRecord]:
    with Path(path).open(encoding='latin-1', newline='') as handle:
        return parse_rmg(handle)


def parse_rmg(lines: Iterable[str]) -> list[RmgRecord]:
    """Decode RMG rows from files or verified archive members."""
    records = []
    for line in lines:
        # VB6 doesn't quote the comment, so a quotation mark in it must not join lines.
        fields = next(csv.reader([line]), [])
        if len(fields) < 2 or not fields[0].strip():
            continue
        padded = fields + [''] * (20 - len(fields))
        if padded[13].strip() == 'Holder' and fields[0].startswith(('Instrument:', 'Time:')):
            continue  # the holder moment recorded when a run starts

        def number(index):
            text = padded[index].strip()
            if not text:
                return None
            value = float(text)
            if not math.isfinite(value):
                raise ValueError('Nonfinite RMG field')
            return value

        try:
            level = number(1)
            if level is None and len(fields) < 9:
                continue
            records.append(RmgRecord(padded[0].strip(), level, number(8) or 0., fields,
                bias_field_g=number(2), spin_speed_rps=number(3), hold_time_s=number(4),
                moment_z_emu=number(5), sd_z_emu=number(6), intensity_z_emu_per_cm3=number(7),
                moment_x_emu=number(9), sd_x_emu=number(10), moment_y_emu=number(11), sd_y_emu=number(12),
                remarks=padded[13].strip(), core_dec=number(14), core_inc=number(15),
                intensity_emu_per_cm3=number(16), csd=number(17), sample_height_cm=number(18),
                timestamp=_timestamp(padded[19].strip())))
        except ValueError:
            # Specimen metadata, headings and Rockmag info lines can
            # precede or interrupt the numeric rows.
            continue
    return records


def _timestamp(text: str) -> str:
    """VB6 prints the computer's date style. Return the same form as RAPID's other files."""
    for style in ('%m/%d/%Y %I:%M:%S %p', '%m/%d/%Y %H:%M:%S'):
        try:
            return datetime.strptime(text, style).strftime('%Y-%m-%d %H:%M:%S')
        except ValueError:
            continue
    return text
