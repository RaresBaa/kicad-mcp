"""Small circuit calculators: LED resistor, RC/LC/RL, crystal caps, I²C pull-ups,
attenuators, electrical length and junction temperature."""

from __future__ import annotations

import math
from typing import Any

from . import C0, bad, positive, result
from .eseries import eng, neighbours


def led_resistor(supply_v: float, forward_v: float, current_a: float, leds_in_series: int = 1,
                 series: str = "E24") -> dict[str, Any]:
    positive(supply_v=supply_v, forward_v=forward_v, current_a=current_a)
    drop = supply_v - forward_v * leds_in_series
    if drop <= 0:
        raise bad("supply is below the LEDs' total forward voltage")
    r = drop / current_a
    _, above = neighbours(r, series)
    i_real = drop / above
    return result("R = (Vs − n·Vf)/I; next value up so the current stays below target",
                  resistance_ohm=r, chosen_ohm=above, chosen=eng(above, "Ω"),
                  current_a=i_real, resistor_power_w=drop * i_real,
                  led_power_w=forward_v * i_real,
                  warnings=["pick a resistor rated ≥ 2× its power"]
                  if drop * i_real > 0.125 else [])


def filter_rc(r_ohm: float | None = None, c_f: float | None = None, l_h: float | None = None,
              cutoff_hz: float | None = None) -> dict[str, Any]:
    """Give two of R, C, L, f: RC and RL give the -3 dB corner, LC the resonance."""
    positive(r_ohm=r_ohm, c_f=c_f, l_h=l_h, cutoff_hz=cutoff_hz)
    given = {k for k, v in {"r": r_ohm, "c": c_f, "l": l_h, "f": cutoff_hz}.items() if v}
    tau = 2 * math.pi
    if given == {"r", "c"}:
        f, kind = 1 / (tau * r_ohm * c_f), "RC"
    elif given == {"r", "l"}:
        f, kind = r_ohm / (tau * l_h), "RL"
    elif given == {"l", "c"}:
        f, kind = 1 / (tau * math.sqrt(l_h * c_f)), "LC"
    elif given == {"f", "r"}:
        return result("C = 1/(2π·R·f)  (or L = R/(2π·f) for RL)", c_f=1 / (tau * r_ohm * cutoff_hz),
                      l_h=r_ohm / (tau * cutoff_hz), c=eng(1 / (tau * r_ohm * cutoff_hz), "F"))
    elif given == {"f", "c"}:
        return result("R = 1/(2π·C·f); L = 1/((2π·f)²·C) for LC resonance",
                      r_ohm=1 / (tau * c_f * cutoff_hz), l_h=1 / ((tau * cutoff_hz) ** 2 * c_f))
    elif given == {"f", "l"}:
        return result("C = 1/((2π·f)²·L) for LC resonance; R = 2π·f·L for RL",
                      c_f=1 / ((tau * cutoff_hz) ** 2 * l_h), r_ohm=tau * cutoff_hz * l_h)
    else:
        raise bad("give exactly two of r_ohm, c_f, l_h, cutoff_hz")
    values: dict[str, Any] = {"frequency_hz": f, "frequency": eng(f, "Hz")}
    if kind == "RC":
        values["time_constant_s"] = r_ohm * c_f
    elif kind == "RL":
        values["time_constant_s"] = l_h / r_ohm
    else:
        values["characteristic_impedance_ohm"] = math.sqrt(l_h / c_f)
    return result({"RC": "f = 1/(2π·R·C)", "RL": "f = R/(2π·L)",
                   "LC": "f0 = 1/(2π·√(L·C)), Z = √(L/C)"}[kind], **values)


def crystal_caps(load_pf: float, stray_pf: float = 3.0, series: str = "E12") -> dict[str, Any]:
    positive(load_pf=load_pf)
    c = 2 * (load_pf - stray_pf)
    if c <= 0:
        raise bad("stray capacitance already exceeds the load capacitance")
    below, above = neighbours(c, series)
    best = below if c / below <= above / c else above
    return result("C1 = C2 = 2·(CL − Cstray)",
                  assumptions=["equal caps; stray is pins + traces, typically 2–5 pF"],
                  capacitor_pf=c, nearest_pf=best,
                  load_with_nearest_pf=best / 2 + stray_pf)


I2C_MODES = {  # rise time limit s, sink current A at VOL = 0.4 V
    "standard": (1000e-9, 3e-3), "fast": (300e-9, 3e-3), "fast_plus": (120e-9, 20e-3)}


def i2c_pullup(bus_capacitance_pf: float, vdd: float = 3.3, mode: str = "fast",
               series: str = "E24") -> dict[str, Any]:
    positive(bus_capacitance_pf=bus_capacitance_pf, vdd=vdd)
    if mode not in I2C_MODES:
        raise bad(f"unknown mode {mode!r}", hint=", ".join(I2C_MODES))
    tr, iol = I2C_MODES[mode]
    r_min = (vdd - 0.4) / iol
    r_max = tr / (0.8473 * bus_capacitance_pf * 1e-12)
    warnings = []
    if bus_capacitance_pf > (550 if mode == "fast_plus" else 400):
        warnings.append("bus capacitance above the I²C limit for this mode")
    if r_max < r_min:
        warnings.append("no resistor works: reduce bus capacitance or slow the bus")
        pick = None
    else:
        _, pick = neighbours(math.sqrt(r_min * r_max), series)
    return result("Rmin = (Vdd − 0.4 V)/IOL; Rmax = tr/(0.8473·Cb)  (NXP UM10204)",
                  r_min_ohm=r_min, r_max_ohm=r_max, suggested_ohm=pick, warnings=warnings)


def attenuator(db: float, z_ohm: float = 50.0, topology: str = "pi") -> dict[str, Any]:
    positive(db=db, z_ohm=z_ohm)
    k = 10 ** (db / 20)
    if topology == "pi":
        values = {"r_shunt_ohm": z_ohm * (k + 1) / (k - 1),
                  "r_series_ohm": z_ohm * (k * k - 1) / (2 * k)}
    elif topology == "tee":
        values = {"r_series_ohm": z_ohm * (k - 1) / (k + 1),
                  "r_shunt_ohm": 2 * z_ohm * k / (k * k - 1)}
    elif topology == "bridged_tee":
        values = {"r_bridge_ohm": z_ohm * (k - 1), "r_shunt_ohm": z_ohm / (k - 1),
                  "r_arms_ohm": z_ohm}
    else:
        raise bad(f"unknown topology {topology!r}", hint="pi, tee or bridged_tee")
    return result(f"matched {topology} attenuator, K = 10^(dB/20)", **values)


def electrical_length(eeff: float = 1.0, frequency_hz: float | None = None,
                      length_mm: float | None = None,
                      skew_ps: float | None = None) -> dict[str, Any]:
    positive(eeff=eeff, frequency_hz=frequency_hz, length_mm=length_mm, skew_ps=skew_ps)
    v = C0 / math.sqrt(eeff)  # m/s
    values: dict[str, Any] = {"velocity_m_per_s": v, "delay_ps_per_mm": 1e9 / v}
    if frequency_hz:
        values["wavelength_mm"] = v / frequency_hz * 1e3
    if length_mm:
        values["delay_ps"] = length_mm * 1e9 / v
        if frequency_hz:
            values["electrical_length_deg"] = 360 * length_mm / values["wavelength_mm"]
    if skew_ps:
        values["length_for_skew_mm"] = skew_ps * 1e-12 * v * 1e3
    return result("v = c/√εeff; λ = v/f; delay = L/v; ΔL = skew·v", **values)


def junction_temp(power_w: float, theta_ja: float | None = None, ambient_c: float = 25.0,
                  theta_jc: float | None = None, theta_ca: float | None = None,
                  tj_max_c: float | None = None) -> dict[str, Any]:
    positive(power_w=power_w)
    if theta_ja is None:
        if theta_jc is None or theta_ca is None:
            raise bad("give theta_ja, or theta_jc and theta_ca (case to air: heatsink/copper)")
        theta_ja = theta_jc + theta_ca
    tj = ambient_c + power_w * theta_ja
    values: dict[str, Any] = {"junction_c": tj, "theta_ja": theta_ja}
    warnings = []
    if tj_max_c is not None:
        values["max_power_w"] = (tj_max_c - ambient_c) / theta_ja
        if tj > tj_max_c:
            warnings.append(f"junction exceeds its {tj_max_c:g} °C limit")
    return result("Tj = Ta + P·θJA", warnings=warnings,
                  assumptions=["θJA from a datasheet is measured on a JEDEC test board; "
                               "real boards differ ±50%"], **values)
