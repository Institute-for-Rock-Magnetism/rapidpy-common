from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
import math
from pathlib import Path
import re


@dataclass(slots=True)
class CitSamHeader:
    format_id: str = "CIT"
    comment: str = ""
    latitude_n: float = 0.0
    longitude_e: float = 0.0
    magnetic_declination_e: float = 0.0
    fold_axis_azimuth: float | None = None
    fold_axis_plunge: float | None = None
    bedding_strike: float | None = None
    bedding_dip: float | None = None


@dataclass(slots=True)
class CitSamEntry:
    specimen_name: str
    strat_level: float | None = None
    site_id: str = ""


def _fmt5(value: float | None) -> str:
    if value is None:
        return " " * 5
    text = f"{value:5.1f}"
    if len(text) > 5:
        raise ValueError(f"{value:g} doesn't fit the five columns a .sam file has for it.")
    return text


def _location(value: float) -> str:
    """All the decimals given. A value with one decimal keeps CIT's five columns."""
    if not math.isfinite(value):
        raise ValueError("Latitude and longitude must be numbers.")
    return (f"{value:.1f}" if round(value, 1) == value else format(Decimal(repr(float(value))), "f")).rjust(5)


def _columns(text: str) -> list[str] | None:
    """Split CIT's five-character columns, or None when the text doesn't follow them."""
    values = []
    for start in range(0, len(text), 6):
        value = text[start:start + 5].strip()
        if text[start + 5:start + 6].strip() or len(value.split()) > 1:
            return None
        values.append(value)
    return values


def locality_fields(line: str) -> list[str]:
    """The seven locality values as text: latitude, longitude, declination, fold axis and bedding.

    CIT and VB6 give each value five columns, so a middle one can be blank. Latitude and
    longitude may be longer than that. The other columns then follow the longitude.
    """
    line = line.rstrip()
    values = _columns(line)
    if values is None or len(values) < 2 or not all(values[:2]):
        longer = re.match(r"\s*(\S+)\s+(\S+)(?:\s(.*))?$", line)
        rest = _columns(longer[3] or "") if longer else None
        values = line.split() if rest is None else [longer[1], longer[2], *rest]
    return (values + [""] * 7)[:7]


def _number(text: str) -> float | None:
    try:
        return float(text)
    except ValueError:
        return None


def _slice_float(line: str, start: int, end: int) -> float | None:
    try:
        text = line[start:end].strip()
        if not text:
            return None
        return float(text)
    except ValueError:
        return None


def read_cit_sam(path: str | Path) -> tuple[CitSamHeader, list[CitSamEntry]]:
    """Read a CIT-style .sam locality file.

    Supports legacy files with or without an explicit format-id first line.
    """
    path = Path(path)
    lines = path.read_text(encoding="latin-1", errors="replace").splitlines()
    if not lines:
        return CitSamHeader(), []

    idx = 0
    first = lines[0].strip().upper()
    format_id = "CIT"
    if first in {"CIT", "2G", "APP", "JRA"}:
        format_id = first
        idx = 1

    comment = lines[idx].rstrip() if idx < len(lines) else ""
    idx += 1

    locality = lines[idx] if idx < len(lines) else ""
    idx += 1

    latitude, longitude, declination, *others = map(_number, locality_fields(locality))
    header = CitSamHeader(
        format_id=format_id,
        comment=comment,
        latitude_n=latitude or 0.0,
        longitude_e=longitude or 0.0,
        magnetic_declination_e=declination or 0.0,
        fold_axis_azimuth=others[0],
        fold_axis_plunge=others[1],
        bedding_strike=others[2],
        bedding_dip=others[3],
    )

    entries: list[CitSamEntry] = []
    for raw in lines[idx:]:
        line = raw.rstrip()
        if not line or line.lstrip().startswith("#!"):
            continue
        level = _slice_float(line, 22, 30)
        if len(line) > 22 and level is None and line[22:30].strip():
            # VB6 takes the whole line as the name, so a name can pass CIT's 22 columns.
            entries.append(CitSamEntry(specimen_name=line.strip()))
            continue
        specimen = line[:22].strip()
        if not specimen:
            continue
        site = line[30:32].strip() if len(line) >= 32 else ""
        entries.append(CitSamEntry(specimen_name=specimen, strat_level=level, site_id=site))

    return header, entries


def write_cit_sam(
    path: str | Path,
    header: CitSamHeader,
    entries: list[CitSamEntry],
    *,
    include_format_line: bool = True,
) -> None:
    path = Path(path)
    declination = header.magnetic_declination_e
    if declination is not None and round(declination, 1) <= -100:
        declination += 360  # the same direction, in the five columns there are

    locality_line = (
        f"{_location(header.latitude_n)} {_location(header.longitude_e)} {_fmt5(declination)}"
        f" {_fmt5(header.fold_axis_azimuth)} {_fmt5(header.fold_axis_plunge)}"
        f" {_fmt5(header.bedding_strike)} {_fmt5(header.bedding_dip)}"
    ).rstrip()

    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="latin-1", newline="\r\n") as fh:
        if include_format_line:
            fh.write((header.format_id or "CIT").upper() + "\n")
        fh.write((header.comment or "")[:255] + "\n")
        fh.write(locality_line + "\n")
        for item in entries:
            name = item.specimen_name or ""
            if len(name) > 22:
                if item.strat_level is not None or item.site_id:
                    raise ValueError(f"{name} is longer than 22 characters, so its line has no room for a level or site.")
                fh.write(name + "\n")
                continue
            specimen = name.ljust(22)
            level = " " * 8 if item.strat_level is None else f"{item.strat_level:8.2f}"[:8]
            site = (item.site_id or "")[:2].ljust(2)
            fh.write(f"{specimen}{level}{site}".rstrip() + "\n")
