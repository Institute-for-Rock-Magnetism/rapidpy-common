"""Four-position empty-rod fit in baseline-adjusted instrument units."""
from __future__ import annotations

from dataclasses import asdict, dataclass
import math
from statistics import median
from typing import TYPE_CHECKING, Iterable

if TYPE_CHECKING:
    from .magnetometer import Position4, Vector3


DEFAULT_DRIFT_FACTOR = 1.0
DEFAULT_SIGMA_FACTOR = 3.0
DEFAULT_WARNING_FRACTION = 0.25
HOLDER_MODELS = ("moment", "vb6_raw")
TURNS = (1, 1j, -1, -1j)
XY = tuple[float, float]


@dataclass(frozen=True)
class HolderFit:
    raw_mean: Position4
    c0: XY
    c_plus: XY
    c_minus: XY
    c2: XY
    mean_z: float
    z_spread: float
    physical_positions: Position4
    block_count: int
    standard_error: float | None
    residual_rms: float
    uncertainty: float
    significance: float
    moment_emu: Vector3
    drift_scale: float
    drift_factor: float
    sigma_factor: float
    warning_fraction: float
    holder_model: str
    decision: str
    warnings: tuple[str, ...]

    @property
    def moment_raw(self) -> Vector3:
        """Up convention of CorrectedSample. Fixed instrument XY cancels."""
        return self.c_plus[0], -self.c_plus[1], self.mean_z

    @property
    def magnitude_emu(self) -> float:
        return math.hypot(*self.moment_emu)

    def summary(self) -> str:
        if self.holder_model == "vb6_raw":
            title, action = "Holder vb6_raw", "per-position average subtracted from specimens"
        elif self.decision == "subtracted":
            title, action = "Holder above drift", "subtracted from specimens"
        else:
            title, action = "Holder below drift", "ignored; specimens use the average baseline"
        limit = max(self.drift_factor * self.drift_scale, self.sigma_factor * self.uncertainty)
        comparison = ">" if self.decision == "subtracted" else "≤"
        gate = "" if self.holder_model == "vb6_raw" else f" {comparison} {limit:.3g} emu"
        line = (f"{title}: |m| {self.magnitude_emu:.3g} emu{gate} "
                f"(drift {self.drift_scale:.3g} emu × {self.drift_factor:g}, "
                f"σ {self.uncertainty:.3g} emu, {self.sigma_factor:g}σ "
                f"{self.sigma_factor * self.uncertainty:.3g} emu, N={self.block_count}) → {action}")
        return line + ("\n" + ". ".join(self.warnings) if self.warnings else "")

    def to_dict(self) -> dict:
        data = asdict(self)
        if math.isinf(self.significance):
            data["significance"] = "infinite"  # JSON has no infinity literal.
        return data

    @classmethod
    def from_dict(cls, data: dict) -> HolderFit:
        values = dict(data)
        for key in ("raw_mean", "physical_positions"):
            values[key] = tuple(tuple(row) for row in values[key])
        for key in ("c0", "c_plus", "c_minus", "c2", "moment_emu", "warnings"):
            values[key] = tuple(values[key])
        if values["significance"] == "infinite":
            values["significance"] = math.inf
        return cls(**values)


def _decompose(block: Position4):
    a, b, c, d = (complex(x, y) for x, y, _ in block)
    # Exact quarter turns avoid introducing a spurious quadrature residual.
    fixed = ((a + c) + (b + d)) / 4
    plus = ((a - c) - 1j * (b - d)) / 4
    minus = ((a - c) + 1j * (b - d)) / 4
    two = ((a + c) - (b + d)) / 4
    z = math.fsum(row[2] / 4 for row in block)
    spread = math.hypot(*(row[2] - z for row in block)) / 2
    return fixed, plus, minus, two, z, spread


def fit_holder(blocks: Iterable[Position4], *, drifts: Iterable[Vector3] | None = None,
               axis_calibration: Vector3 = (1., 1., 1.), range_factor: float = 1.,
               drift_factor: float = DEFAULT_DRIFT_FACTOR, sigma_factor: float = DEFAULT_SIGMA_FACTOR,
               warning_fraction: float = DEFAULT_WARNING_FRACTION,
               holder_model: str = "moment") -> HolderFit:
    """Fit i/5-adjusted raw blocks. All gate quantities and errors are in emu.

    Native acquisition already calibrates the observations and passes unit gains.
    Collections require identical gains and range across their accepted blocks.
    """
    blocks = tuple(blocks)
    n = len(blocks)
    drifts = tuple(drifts) if drifts is not None else ((0., 0., 0.),) * n
    if not n or any(len(block) != 4 or any(len(row) != 3 or not all(map(math.isfinite, row))
                                          for row in block) for block in blocks):
        raise ValueError("Expected one or more finite 4 by 3 holder blocks")
    if len(drifts) != n or any(len(d) != 3 or not all(map(math.isfinite, d)) for d in drifts):
        raise ValueError("Expected one finite drift vector per holder block")
    if holder_model not in HOLDER_MODELS or any(type(v) not in (int, float) or not math.isfinite(v)
            or v < 0 for v in (drift_factor, sigma_factor, warning_fraction)):
        raise ValueError("Invalid holder model or thresholds")
    if not math.isfinite(range_factor) or range_factor <= 0 or not all(map(math.isfinite, axis_calibration)):
        raise ValueError("Invalid holder calibration")

    def emu(vector):
        return tuple(v * gain * range_factor for v, gain in zip(vector, axis_calibration))

    drift_scale = median(math.hypot(*emu(d)) for d in drifts)
    # Preserve the exact summation order of the original collection average.
    raw = tuple(tuple(math.fsum(block[k][axis] / n for block in blocks)
                      for axis in range(3)) for k in range(4))
    fixed, plus, minus, two, z, spread = _decompose(raw)
    physical = tuple((h.real, h.imag, z) for h in (fixed + plus * turn for turn in TURNS))
    fits = [_decompose(block) for block in blocks]

    def power(a, b, axial):
        # Two XY harmonics and one axial term, in the holder's own units.
        x, y, z_gain = axis_calibration
        return math.hypot(abs(complex(a.real * x, a.imag * y)),
                          abs(complex(b.real * x, b.imag * y)), axial * z_gain) ** 2

    # Pool power before averaging, so opposite residuals cannot cancel.
    residual = math.sqrt(math.fsum(power(m, t, s) / n
                                   for _, _, m, t, _, s in fits)) * range_factor
    error = None
    if n > 1:
        error = math.sqrt(math.fsum(power(f - fixed, p - plus, v - z)
                                    for f, p, _, _, v, _ in fits) / (n * (n - 1))) * range_factor
    uncertainty = max(error or 0., residual)
    moment = emu((plus.real, -plus.imag, z))
    magnitude = math.hypot(*moment)
    score = magnitude / uncertainty if uncertainty else (math.inf if magnitude else 0.)
    above = magnitude > max(drift_factor * drift_scale, sigma_factor * uncertainty)
    decision = "subtracted" if above or holder_model == "vb6_raw" else "ignored"
    warnings = []
    if error and error * sigma_factor > magnitude:
        warnings.append("Large block-to-block scatter")
    if residual > warning_fraction * math.hypot(*moment[:2]):
        warnings.append("Drift-dominated holder, check SQUID zero settle")
    if n < 3:
        warnings.append("Measure at least 3 blocks")
    return HolderFit(raw, (fixed.real, fixed.imag), (plus.real, plus.imag),
                     (minus.real, minus.imag), (two.real, two.imag), z, spread, physical,
                     n, error, residual, uncertainty, score, moment, drift_scale, drift_factor,
                     sigma_factor, warning_fraction, holder_model, decision, tuple(warnings))
