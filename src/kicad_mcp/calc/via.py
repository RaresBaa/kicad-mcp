"""Plated via: resistance, current, thermal resistance and parasitics."""

from __future__ import annotations

import math
from typing import Any

from . import ALPHA_CU, K_CU, RHO_CU, bad, positive, result
from .trace import MM2_PER_MIL2, current_for_area

INCH = 25.4  # mm


def via(drill_mm: float, length_mm: float = 1.6, plating_um: float = 25.0,
        pad_mm: float | None = None, antipad_mm: float | None = None, er: float = 4.5,
        temp_rise: float = 10.0, ambient_c: float = 25.0, current: float | None = None,
        z0_ohm: float = 50.0, power_w: float | None = None) -> dict[str, Any]:
    positive(drill_mm=drill_mm, length_mm=length_mm, plating_um=plating_um, pad_mm=pad_mm,
             antipad_mm=antipad_mm, er=er, temp_rise=temp_rise, z0_ohm=z0_ohm)
    t = plating_um * 1e-3
    hole = drill_mm  # finished hole: the barrel's inside diameter
    area = math.pi * (hole + t) * t  # mm²
    rho = RHO_CU * (1 + ALPHA_CU * (ambient_c + temp_rise - 20))
    r = rho * length_mm * 1e-3 / (area * 1e-6)
    theta = length_mm * 1e-3 / (K_CU * area * 1e-6)
    i_max = current_for_area(area / MM2_PER_MIL2, temp_rise, "ipc2221", "external")
    h_in, d_in = length_mm / INCH, hole / INCH
    l_nh = 5.08 * h_in * (math.log(4 * h_in / d_in) + 1)
    values: dict[str, Any] = {
        "barrel_area_mm2": area, "resistance_ohm": r, "max_current_a": i_max,
        "thermal_resistance_k_per_w": theta, "inductance_nh": l_nh}
    formulas = ["A = π·(d + t)·t", "R = ρ·L/A", "θ = L/(k_Cu·A)",
                "I: IPC-2221 external with the barrel area",
                "L = 5.08·h·(ln(4h/d) + 1) nH, h and d in inches"]
    warnings = []
    if pad_mm is not None and antipad_mm is not None:
        if antipad_mm <= pad_mm:
            raise bad("antipad_mm (clearance hole in the planes) must exceed pad_mm")
        c_pf = 1.41 * er * h_in * pad_mm / (antipad_mm - pad_mm)
        values |= {"capacitance_pf": c_pf,
                   "impedance_ohm": math.sqrt(l_nh * 1e-9 / (c_pf * 1e-12)),
                   "rise_time_degradation_ps": 2.2 * c_pf * z0_ohm / 2}
        formulas += ["C = 1.41·εr·T·D1/(D2 − D1) pF (T in inches)", "Z = √(L/C)",
                     "T10-90 = 2.2·C·Z0/2"]
    else:
        warnings.append("give pad_mm and antipad_mm for capacitance and impedance")
    if current is not None:
        positive(current=current)
        values |= {"voltage_drop_v": r * current, "power_loss_w": r * current ** 2,
                   "vias_for_current": math.ceil(current / i_max)}
    if power_w is not None:
        positive(power_w=power_w)
        values["vias_for_heat"] = math.ceil(power_w * theta / temp_rise)
        formulas.append("vias for heat = ⌈P·θ/ΔT⌉ (vias in parallel)")
    return result(
        "; ".join(formulas),
        assumptions=[f"plating {plating_um:g} µm, drill = finished hole",
                     "current and resistance at ambient + rise; parallel vias share "
                     "equally (spread them, or neighbours heat each other)"],
        warnings=warnings, **values)
