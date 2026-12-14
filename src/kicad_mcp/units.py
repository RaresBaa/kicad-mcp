"""Unit conversion. The tool API is millimetres and degrees; IPC uses nanometres."""

from __future__ import annotations

NM_PER_MM = 1_000_000
MM_PER_MIL = 0.0254
MM_PER_INCH = 25.4
# 1 oz/ft² of copper is 1.378 mil = 34.79 µm; KiCad and most fabs round to 35 µm.
UM_PER_OZ = 34.79


def mm_to_nm(mm: float) -> int:
    return round(mm * NM_PER_MM)


def nm_to_mm(nm: int | float) -> float:
    return round(nm / NM_PER_MM, 6)


def mil_to_mm(mil: float) -> float:
    return mil * MM_PER_MIL


def mm_to_mil(mm: float) -> float:
    return mm / MM_PER_MIL


def oz_to_um(oz: float) -> float:
    return oz * UM_PER_OZ


def um_to_oz(um: float) -> float:
    return um / UM_PER_OZ


def xy_mm(vec) -> list[float]:
    """kipy Vector2 (nm) -> [x, y] in mm."""
    return [nm_to_mm(vec.x), nm_to_mm(vec.y)]
