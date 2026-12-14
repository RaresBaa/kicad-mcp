"""Trace current capacity, width, resistance and fusing current."""

from __future__ import annotations

import math
from typing import Any

from . import ALPHA_CU, MIL, RHO_CU, bad, positive, result

MM2_PER_MIL2 = MIL * MIL
CMIL_PER_MM2 = 4 / math.pi / MM2_PER_MIL2  # circular mils per mm²

# IPC-2221 (Figure 6-4 fit): I = k·ΔT^0.44·A^0.725, A in mil².
IPC2221_K = {"external": 0.048, "internal": 0.024}
IPC2221_FORMULA = "IPC-2221: I = k·ΔT^0.44·A^0.725 (A in mil², k = 0.048 external, 0.024 internal)"
# IPC-2152 has charts, not a formula. This fit of the generic chart (Figure 5-2:
# 0.070" board, 3 oz copper, still air, no planes) is by smps.us from Jack Olson's
# coefficients; within ~3% of the chart (10 A, ΔT 20 °C: chart 500 mil², fit 513).
IPC2152_FORMULA = ("IPC-2152 generic chart fit: A = (117.555·ΔT^-0.913 + 1.15)·"
                   "I^(0.84·ΔT^-0.108 + 1.159) (A in mil²)")


def _ipc2152_coeffs(dt: float) -> tuple[float, float]:
    return 117.555 * dt ** -0.913 + 1.15, 0.84 * dt ** -0.108 + 1.159


def _check(standard: str, layer: str) -> None:
    if standard not in ("ipc2152", "ipc2221"):
        raise bad(f"unknown standard {standard!r}", hint="ipc2152 or ipc2221")
    if layer not in IPC2221_K:
        raise bad(f"unknown layer {layer!r}", hint="external or internal")


def area_for_current(current: float, temp_rise: float, standard: str, layer: str,
                     modifier: float = 1.0) -> float:
    """Cross-section in mil² that carries ``current`` at ``temp_rise``."""
    if standard == "ipc2221":
        return (current / (IPC2221_K[layer] * temp_rise ** 0.44)) ** (1 / 0.725)
    # A modifier m < 1 means the real board runs cooler than the chart; the chart is
    # read at the "virtual" rise ΔT/m, as the fit's author describes.
    k1, k2 = _ipc2152_coeffs(temp_rise / modifier)
    return k1 * current ** k2


def current_for_area(area_mil2: float, temp_rise: float, standard: str, layer: str,
                     modifier: float = 1.0) -> float:
    if standard == "ipc2221":
        return IPC2221_K[layer] * temp_rise ** 0.44 * area_mil2 ** 0.725
    k1, k2 = _ipc2152_coeffs(temp_rise / modifier)
    return (area_mil2 / k1) ** (1 / k2)


def _range_warnings(current: float, temp_rise: float, width_mm: float, standard: str,
                    layer: str) -> list[str]:
    w = []
    if standard == "ipc2221":
        if current > 35:
            w.append("IPC-2221 is only fitted up to 35 A")
        if not 10 <= temp_rise <= 100:
            w.append("IPC-2221 is only fitted for a 10–100 °C rise")
        if width_mm > 400 * MIL:
            w.append("IPC-2221 is only fitted up to 400 mil (10.2 mm) wide")
        if layer == "internal":
            w.append("IPC-2221 halves internal capacity arbitrarily; IPC-2152 finds inner "
                     "layers carry about as much as outer ones")
    else:
        if current > 30:
            w.append("IPC-2152 test data only goes up to 30 A")
        if not 2 <= temp_rise <= 100:
            w.append("the IPC-2152 fit only covers a 2–100 °C rise")
    return w


def _resistance(width_mm: float, thickness_um: float, length_mm: float,
                temp_c: float) -> float:
    rho = RHO_CU * (1 + ALPHA_CU * (temp_c - 20))
    return rho * (length_mm * 1e-3) / (width_mm * 1e-3 * thickness_um * 1e-6)


def _electrical(width_mm: float, thickness_um: float, length_mm: float | None,
                temp_c: float, current: float | None) -> dict[str, Any]:
    if length_mm is None:
        return {}
    r = _resistance(width_mm, thickness_um, length_mm, temp_c)
    out: dict[str, Any] = {"resistance_ohm": r}
    if current is not None:
        out |= {"voltage_drop_v": r * current, "power_loss_w": r * current ** 2}
    return out


def trace_width(current: float, temp_rise: float = 10.0, thickness_um: float = 34.79,
                layer: str = "external", standard: str = "ipc2152", modifier: float = 1.0,
                length_mm: float | None = None, ambient_c: float = 25.0) -> dict[str, Any]:
    positive(current=current, temp_rise=temp_rise, thickness_um=thickness_um,
             modifier=modifier, length_mm=length_mm)
    _check(standard, layer)
    area = area_for_current(current, temp_rise, standard, layer, modifier)
    width = area * MM2_PER_MIL2 / (thickness_um * 1e-3)
    other = "ipc2221" if standard == "ipc2152" else "ipc2152"
    other_w = area_for_current(current, temp_rise, other, layer) * MM2_PER_MIL2 / (
        thickness_um * 1e-3)
    assumptions = [f"copper {thickness_um:g} µm, ambient {ambient_c:g} °C",
                   "resistance at ambient + rise"]
    if standard == "ipc2152":
        assumptions.insert(0, "generic chart (no planes, 1.6–1.8 mm board): conservative "
                              "when a copper plane is near; use modifier < 1 for that")
    return result(
        IPC2152_FORMULA if standard == "ipc2152" else IPC2221_FORMULA,
        assumptions=assumptions,
        warnings=_range_warnings(current, temp_rise, width, standard, layer),
        width_mm=width, width_mil=width / MIL, area_mm2=area * MM2_PER_MIL2, area_mil2=area,
        **{f"width_mm_{other}": other_w},
        **_electrical(width, thickness_um, length_mm, ambient_c + temp_rise, current))


def trace_current(width_mm: float, temp_rise: float = 10.0, thickness_um: float = 34.79,
                  layer: str = "external", standard: str = "ipc2152", modifier: float = 1.0,
                  length_mm: float | None = None, ambient_c: float = 25.0) -> dict[str, Any]:
    positive(width_mm=width_mm, temp_rise=temp_rise, thickness_um=thickness_um,
             modifier=modifier, length_mm=length_mm)
    _check(standard, layer)
    area = width_mm * thickness_um * 1e-3 / MM2_PER_MIL2
    current = current_for_area(area, temp_rise, standard, layer, modifier)
    other = "ipc2221" if standard == "ipc2152" else "ipc2152"
    return result(
        IPC2152_FORMULA if standard == "ipc2152" else IPC2221_FORMULA,
        assumptions=[f"copper {thickness_um:g} µm, ambient {ambient_c:g} °C"],
        warnings=_range_warnings(current, temp_rise, width_mm, standard, layer),
        current_a=current, area_mm2=area * MM2_PER_MIL2, area_mil2=area,
        **{f"current_a_{other}": current_for_area(area, temp_rise, other, layer)},
        **_electrical(width_mm, thickness_um, length_mm, ambient_c + temp_rise, current))


def trace_resistance(width_mm: float, length_mm: float, thickness_um: float = 34.79,
                     temp_c: float = 25.0, current: float | None = None) -> dict[str, Any]:
    positive(width_mm=width_mm, length_mm=length_mm, thickness_um=thickness_um)
    return result(
        "R = ρ·L/(w·t), ρ = 1.72e-8 Ω·m·(1 + 0.00393·(T − 20 °C))",
        assumptions=["DC: no skin effect", "rectangular cross-section"],
        **_electrical(width_mm, thickness_um, length_mm, temp_c, current))


def fusing_current(width_mm: float, thickness_um: float = 34.79, time_s: float = 1.0,
                   ambient_c: float = 25.0, melt_c: float = 1083.0) -> dict[str, Any]:
    """Onderdonk's adiabatic fusing equation."""
    positive(width_mm=width_mm, thickness_um=thickness_um, time_s=time_s)
    if melt_c <= ambient_c:
        raise bad("melt_c must be above ambient_c")
    area_mm2 = width_mm * thickness_um * 1e-3
    cmil = area_mm2 * CMIL_PER_MM2
    i = cmil * math.sqrt(math.log10(1 + (melt_c - ambient_c) / (234 + ambient_c)) / (33 * time_s))
    warnings = []
    if time_s > 10:
        warnings.append("Onderdonk assumes no heat loss: optimistic beyond ~10 s")
    return result(
        "Onderdonk: I = A·√(log10(1 + (Tm − Ta)/(234 + Ta))/(33·t)), A in circular mils",
        assumptions=["adiabatic (no heat leaves the copper)",
                     f"fails at {melt_c:g} °C (1083 °C melts copper; FR-4 is damaged far lower)"],
        warnings=warnings, current_a=i, area_mm2=area_mm2)
