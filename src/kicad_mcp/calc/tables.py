"""Reference tables: galvanic compatibility (anodic index)."""

from __future__ import annotations

from typing import Any

from . import bad, result

# Anodic index in volts (MIL-STD-889 style table, as in KiCad's calculator).
ANODIC_INDEX = {
    "gold": 0.00, "rhodium": 0.05, "silver": 0.15, "nickel": 0.30, "copper": 0.35,
    "brass": 0.40, "bronze": 0.40, "stainless_18cr": 0.50, "chromium": 0.60,
    "stainless_12cr": 0.60, "tin": 0.65, "solder_snpb": 0.65, "lead": 0.70,
    "aluminium_2000": 0.75, "iron": 0.85, "steel": 0.85, "aluminium": 0.90,
    "cadmium": 0.95, "zinc": 1.25, "galvanised_steel": 1.20, "magnesium": 1.75,
}
LIMITS = {"harsh": 0.15, "normal": 0.25, "controlled": 0.50}


def galvanic(metal_a: str, metal_b: str) -> dict[str, Any]:
    def key(m: str) -> str:
        k = m.strip().lower().replace(" ", "_").replace("aluminum", "aluminium")
        if k not in ANODIC_INDEX:
            raise bad(f"unknown metal {m!r}", hint=", ".join(ANODIC_INDEX))
        return k

    a, b = key(metal_a), key(metal_b)
    diff = abs(ANODIC_INDEX[a] - ANODIC_INDEX[b])
    anode = a if ANODIC_INDEX[a] > ANODIC_INDEX[b] else b
    return result(
        "difference of anodic indices",
        assumptions=["harsh: outdoor/salt, normal: indoor unconditioned, "
                     "controlled: dry, temperature/humidity controlled"],
        difference_v=diff, corrodes=anode if diff else None,
        ok={env: diff <= lim for env, lim in LIMITS.items()},
        limits_v=LIMITS)
