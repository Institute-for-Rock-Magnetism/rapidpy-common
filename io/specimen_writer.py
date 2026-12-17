"""
specimen_writer.py - Write / append VB6-format specimen data files.
"""
from __future__ import annotations
from pathlib import Path
from rapidpy_common.data_model import MeasurementStep, SpecimenMeta
from rapidpy_common.io import vb6_format
from rapidpy_common.io.rmg_writer import RmgTreatment, label_treatment


def _fit5(value: float) -> str:
    """Five columns. Values finer than 0.1 keep the decimals that fit."""
    text = f"{value:5.1f}"
    for places in (2, 3):
        if float(text) == value:
            break
        finer = f"{value:.{places}f}"
        if len(finer) <= 5:
            text = finer
    return text


def write_header(path, meta: SpecimenMeta) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    line2 = " " * 8
    line2 += _fit5(meta.core_plate_strike) if meta.has_core_orientation else " " * 5
    line2 += " "
    line2 += _fit5(meta.core_plate_dip) if meta.has_core_orientation else " " * 5
    line2 += " "
    line2 += _fit5(meta.bedding_strike)
    line2 += " "
    line2 += _fit5(meta.bedding_dip)
    line2 += " "
    line2 += _fit5(meta.volume)
    if meta.fold_axis is not None:
        line2 += " "
        line2 += _fit5(meta.fold_axis)
        if meta.fold_plunge is not None:
            line2 += " "
            line2 += _fit5(meta.fold_plunge)
    with path.open("w", encoding="latin-1", errors="replace", newline="\r\n") as fh:
        fh.write((meta.comment or "") + "\n")
        fh.write(line2 + "\n")


def specimen_row(step: MeasurementStep, treatment: RmgTreatment | None = None, instrument: str = "") -> str:
    """The line VB6's Sample.WriteData adds after a measurement, with its line ending.

    ``instrument`` is VB6's MailFromName. The operator's name stands in for it when it isn't set.
    """
    if treatment is None:
        treatment = label_treatment(step.demag_label)
    label, whole = vb6_format.step_label(treatment.step_type, treatment.level, treatment.bias_field_g,
                                         treatment.spin_speed_rps)
    return vb6_format.sample_row(
        label, whole, gdec=step.gdec, ginc=step.ginc, sdec=step.sdec, sinc=step.sinc,
        intensity=step.intensity_emu_per_cm3 if step.intensity_emu_per_cm3 is not None else step.moment,
        error_angle=step.error_angle, crdec=step.crdec, crinc=step.crinc,
        sd_raw=step.axis_sd_raw if step.axis_sd_raw is not None else (step.sdx, step.sdy, step.sdz),
        instrument=instrument or step.operator or "", moment=step.timestamp) + "\r\n"


def append_step(path, step: MeasurementStep, treatment: RmgTreatment | None = None, instrument: str = "") -> None:
    with Path(path).open("a", encoding="latin-1", errors="replace", newline="") as fh:
        fh.write(specimen_row(step, treatment, instrument))
