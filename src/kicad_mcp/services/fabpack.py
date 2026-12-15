"""Fabrication packages: Gerbers, drill files, BOM and placement, zipped per fab."""

from __future__ import annotations

import csv
import io
import re
import zipfile
from pathlib import Path
from typing import Any

from ..model.netlist import Netlist

# Fields that carry a JLCPCB/LCSC part number, in the order they are tried.
LCSC_FIELDS = ("JLCPCB Part #", "LCSC Part #", "LCSC Part", "LCSC", "LCSC#", "JLC", "JLCPCB")
MPN_FIELDS = ("MPN", "Manufacturer Part Number", "Mfr. Part #", "PN")

FAB_LAYERS = ["F.Mask", "B.Mask", "F.Paste", "B.Paste", "F.SilkS", "B.SilkS", "Edge.Cuts"]


def _ref_key(ref: str) -> tuple:
    m = re.match(r"([^\d]*)(\d*)(.*)", ref)
    prefix, num, rest = m.groups() if m else (ref, "", "")
    return (prefix, int(num) if num else -1, rest)


def _first(fields: dict[str, str], names: tuple[str, ...]) -> str:
    lower = {k.lower(): v for k, v in fields.items()}
    for n in names:
        v = lower.get(n.lower(), "").strip()
        if v and v != "~":
            return v
    return ""


def bom_rows(nl: Netlist) -> tuple[list[dict[str, Any]], list[str]]:
    """Grouped BOM lines of parts that are fitted and on the board."""
    rows: dict[tuple, dict[str, Any]] = {}
    skipped = []
    for c in sorted(nl.components.values(), key=lambda c: _ref_key(c.ref)):
        if c.ref.startswith("#"):
            continue
        if c.dnp or c.exclude_from_board or "exclude_from_bom" in c.fields:
            skipped.append(c.ref)
            continue
        lcsc, mpn = _first(c.fields, LCSC_FIELDS), _first(c.fields, MPN_FIELDS)
        key = (c.value, c.footprint, lcsc, mpn)
        row = rows.setdefault(key, {"refs": [], "value": c.value, "footprint": c.footprint,
                                    "lcsc": lcsc, "mpn": mpn})
        row["refs"].append(c.ref)
    return list(rows.values()), skipped


def _csv(header: list[str], rows: list[list[Any]]) -> str:
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(header)
    w.writerows(rows)
    return buf.getvalue()


def jlcpcb_bom(rows: list[dict[str, Any]]) -> str:
    # Column names from JLCPCB's sample BOM (Sample-BOM_JLCSMT.xlsx).
    return _csv(["Comment", "Designator", "Footprint", "JLCPCB Part #"],
                [[r["value"], ",".join(r["refs"]), r["footprint"].split(":")[-1], r["lcsc"]]
                 for r in rows])


def generic_bom(rows: list[dict[str, Any]]) -> str:
    return _csv(["Reference", "Qty", "Value", "Footprint", "MPN", "LCSC"],
                [[",".join(r["refs"]), len(r["refs"]), r["value"], r["footprint"], r["mpn"],
                  r["lcsc"]] for r in rows])


def read_pos(text: str) -> list[dict[str, str]]:
    """kicad-cli's CSV position file: Ref, Val, Package, PosX, PosY, Rot, Side."""
    return list(csv.DictReader(io.StringIO(text)))


def jlcpcb_cpl(pos: list[dict[str, str]], fitted: set[str]) -> str:
    # Column names and the "95.0518mm" / Top / Bottom style from JLCPCB's sample CPL.
    out = []
    for p in sorted(pos, key=lambda p: _ref_key(p["Ref"])):
        if p["Ref"] not in fitted:
            continue
        out.append([p["Ref"], f'{float(p["PosX"]):.4f}mm', f'{float(p["PosY"]):.4f}mm',
                    "Bottom" if p["Side"].lower().startswith("b") else "Top",
                    f'{float(p["Rot"]):g}'])
    return _csv(["Designator", "Mid X", "Mid Y", "Layer", "Rotation"], out)


def zip_files(target: Path, files: list[Path]) -> Path:
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as z:
        for f in sorted(files):
            z.write(f, f.name)
    return target
