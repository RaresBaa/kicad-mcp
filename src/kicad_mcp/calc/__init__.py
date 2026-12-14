"""Engineering calculators: pure functions, mm / °C / A / Ω in, dicts out.

Every result carries the formula used, its assumptions and any warnings (for
example inputs outside the range the formula was fitted on).
"""

from __future__ import annotations

import math
from typing import Any

from .. import errors

ETA0 = 376.730313  # free-space impedance, Ω
C0 = 299_792_458.0  # speed of light, m/s
RHO_CU = 1.72e-8  # copper resistivity at 20 °C, Ω·m (KiCad's value)
ALPHA_CU = 0.00393  # copper temperature coefficient, 1/°C
K_CU = 401.0  # copper thermal conductivity, W/(m·K)
MIL = 0.0254  # mm
UM_PER_OZ = 34.79  # 1 oz/ft² copper


def sig(x: float, digits: int = 4) -> float:
    """Round to significant digits (keeps results readable)."""
    if x == 0 or not math.isfinite(x):
        return x
    return round(x, digits - 1 - math.floor(math.log10(abs(x))))


def result(formula: str, *, assumptions: list[str] | None = None,
           warnings: list[str] | None = None, **values: Any) -> dict[str, Any]:
    out = {k: sig(v) if isinstance(v, float) else v for k, v in values.items()}
    out["formula"] = formula
    if assumptions:
        out["assumptions"] = assumptions
    out["warnings"] = warnings or []
    return out


def bad(message: str, hint: str | None = None) -> errors.KicadError:
    return errors.KicadError(errors.INVALID_ARGUMENT, message, hint=hint)


def positive(**values: float | None) -> None:
    for name, v in values.items():
        if v is not None and not (v > 0 and math.isfinite(v)):
            raise bad(f"{name} must be a positive number, got {v}")


def copper_um(copper_oz: float | None, thickness_um: float | None) -> float:
    """Copper thickness from either weight (oz/ft²) or µm; 1 oz if neither."""
    if thickness_um is not None:
        positive(thickness_um=thickness_um)
        return thickness_um
    oz = 1.0 if copper_oz is None else copper_oz
    positive(copper_oz=oz)
    return oz * UM_PER_OZ


def solve_decreasing(f, target: float, lo: float, hi: float, rel: float = 1e-9) -> float:
    """x in [lo, hi] with f(x) == target for a decreasing f, by bisection in log space."""
    flo, fhi = f(lo), f(hi)
    if not (fhi <= target <= flo):
        raise bad(f"target {target:g} is outside the reachable range "
                  f"{fhi:.4g}…{flo:.4g}")
    for _ in range(200):
        mid = math.sqrt(lo * hi)
        if f(mid) > target:
            lo = mid
        else:
            hi = mid
        if hi / lo - 1 < rel:
            break
    return math.sqrt(lo * hi)
