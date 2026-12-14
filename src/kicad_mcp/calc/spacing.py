"""Conductor spacing for a voltage: IPC-2221 Table 6-1."""

from __future__ import annotations

from typing import Any

from . import bad, result

CONDITIONS = {
    "B1": "internal conductors",
    "B2": "external, uncoated, sea level to 3050 m",
    "B3": "external, uncoated, above 3050 m",
    "B4": "external, permanent polymer coating",
    "A5": "external, conformal coating over the assembly",
    "A6": "external component lead/termination, uncoated",
    "A7": "external component lead/termination, conformal coated",
}
# Upper voltage of each row (peak V, DC or AC); above 500 V: value at 500 V + per-volt.
LIMITS = (15, 30, 50, 100, 150, 170, 250, 300, 500)
TABLE = {  # mm per row, then mm per volt above 500 V
    "B1": ((0.05, 0.05, 0.1, 0.1, 0.2, 0.2, 0.2, 0.2, 0.25), 0.0025),
    "B2": ((0.1, 0.1, 0.6, 0.6, 0.6, 1.25, 1.25, 1.25, 2.5), 0.005),
    "B3": ((0.1, 0.1, 0.6, 1.5, 3.2, 3.2, 6.4, 12.5, 12.5), 0.025),
    "B4": ((0.05, 0.05, 0.13, 0.13, 0.4, 0.4, 0.4, 0.4, 0.8), 0.00305),
    "A5": ((0.13, 0.13, 0.13, 0.13, 0.4, 0.4, 0.4, 0.4, 0.8), 0.00305),
    "A6": ((0.13, 0.25, 0.4, 0.5, 0.8, 0.8, 0.8, 0.8, 1.5), 0.00305),
    "A7": ((0.13, 0.13, 0.13, 0.13, 0.4, 0.4, 0.4, 0.8, 0.8), 0.00305),
}


def clearance(voltage: float, condition: str | None = None) -> dict[str, Any]:
    v = abs(voltage)
    conds = [condition.upper()] if condition else list(TABLE)
    for c in conds:
        if c not in TABLE:
            raise bad(f"unknown condition {c!r}", hint=", ".join(TABLE))

    def one(c: str) -> float:
        rows, per_volt = TABLE[c]
        for limit, mm in zip(LIMITS, rows):
            if v <= limit:
                return mm
        return rows[-1] + (v - 500) * per_volt

    spacing = {c: {"clearance_mm": round(one(c), 4), "condition": CONDITIONS[c]} for c in conds}
    return result(
        "IPC-2221 Table 6-1 minimum electrical spacing (above 500 V: 500 V value + mm/V)",
        assumptions=["peak voltage between the conductors, DC or AC",
                     "minimums: safety standards (IEC 62368, 60664) often need far more "
                     "creepage for mains"],
        voltage_v=v, spacing=spacing)
