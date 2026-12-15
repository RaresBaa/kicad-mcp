"""parts_ tools: JLCPCB/LCSC search, part details, assigning parts and BOM cost."""

from __future__ import annotations

import fnmatch
import re
from typing import Annotated, Any

from pydantic import Field

from .. import errors
from ..model.netlist import parse_netlist
from ..services import sourcing
from ..services.datasheet import NO_DATASHEET
from ..services.fabpack import LCSC_FIELDS, MPN_FIELDS, bom_rows
from ..services.schedit import SchematicEdit
from .schematic import SchPath, root_schematic

LcscCode = Annotated[str, Field(description="LCSC part number, e.g. C8734")]
SOURCE = "JLCPCB assembly catalogue (jlcsearch) and EasyEDA; prices in USD, may be stale"


def _squash(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", re.sub(r"\(.*?\)", "", s.lower()))


def package_fits(package: str, footprint: str) -> bool | None:
    """Whether a footprint name mentions the part's package; None if unknown."""
    pkg, fp = _squash(package), _squash(footprint.split(":")[-1])
    if not pkg or not fp:
        return None
    return pkg in fp


def _field_name(sym, names: tuple[str, ...], default: str) -> str:
    have = {p.value(0, "").lower(): p.value(0, "") for p in sym.lists("property")}
    return next((have[n.lower()] for n in names if n.lower() in have), default)


def _prop(sym, name: str) -> str:
    return next((p.value(1, "") for p in sym.lists("property") if p.value(0) == name), "")


def register(app) -> None:
    offline = app.config.offline

    @app.tool(title="Search JLCPCB/LCSC parts", open_world=True)
    def parts_search(
            query: Annotated[str, Field(
                description="Value, description words or an MPN, e.g. '10k 1%', 'AMS1117-3.3'")],
            package: Annotated[str | None, Field(
                description="Package filter as JLCPCB names it, e.g. 0402, SOT-23-5")] = None,
            basic_only: Annotated[bool, Field(
                description="Only basic parts (no extended-part fee at JLCPCB assembly)")] = False,
            in_stock: bool = True,
            limit: Annotated[int, Field(ge=1, le=50)] = 10) -> dict[str, Any]:
        """Search JLCPCB's assembly parts (LCSC numbers) without an API key. Each part
        has stock and stock_status; out-of-stock parts are hidden unless in_stock=false
        (then listed last). Basic and preferred parts come first, then by stock. unit_price is the 1-piece price;
        price_breaks give quantity prices."""
        out = sourcing.search(query, offline, package, basic_only, in_stock, limit)
        out["source"] = SOURCE
        if not out["parts"]:
            out["hint"] = "fewer words, or drop the package filter (it must match JLCPCB's name)"
        return out

    @app.tool(title="LCSC part details", open_world=True)
    def parts_lcsc(code: LcscCode) -> dict[str, Any]:
        """One part by LCSC number: stock and stock_status, price breaks, basic/extended, package,
        manufacturer, datasheet URL (ds_get reads it) and EasyEDA footprint name
        (lib_import_lcsc fetches symbol, footprint and 3D model)."""
        out = sourcing.lcsc(code, offline)
        out["source"] = SOURCE
        return out

    @app.tool("edit", title="Assign an LCSC part to symbols", open_world=True)
    def parts_assign(
            schematic: SchPath,
            refs: Annotated[list[str], Field(description="References or globs, e.g. ['R1', 'R4*']")],
            code: LcscCode,
            datasheet: Annotated[bool, Field(
                description="Also fill an empty Datasheet field from the part")] = True,
    ) -> dict[str, Any]:
        """Write a part's LCSC number, MPN and manufacturer into symbols' fields (an
        existing LCSC/MPN field is reused, else LCSC and MPN are added). Warns when
        the footprint name doesn't mention the part's package."""
        part = sourcing.lcsc(code, offline)
        root = root_schematic(schematic)
        ed = SchematicEdit(root)
        chosen = sorted(r for r in ed.all_refs()
                        if r and any(fnmatch.fnmatchcase(r, g) for g in refs))
        if not chosen:
            raise errors.KicadError(errors.NOT_FOUND, f"no symbols match {refs}")
        changed: dict[str, dict[str, str]] = {}
        warnings: list[str] = []
        done: set[int] = set()
        for ref in chosen:
            for sh, sym in ed.symbols(ref):
                if id(sym) in done:
                    continue
                done.add(id(sym))
                want = {_field_name(sym, LCSC_FIELDS, "LCSC"): part["lcsc"]}
                if part.get("mpn"):
                    want[_field_name(sym, MPN_FIELDS, "MPN")] = part["mpn"]
                if part.get("manufacturer"):
                    want["Manufacturer"] = part["manufacturer"]
                if (datasheet and part.get("datasheet")
                        and _prop(sym, "Datasheet").strip().lower() in NO_DATASHEET):
                    want["Datasheet"] = part["datasheet"]
                for name, value in want.items():
                    what = ed.set_field(sym, name, value)
                    if what != "unchanged":
                        changed.setdefault(ref, {})[name] = value
                if part.get("stock_status") != "in stock" and ref == chosen[0]:
                    warnings.append(f"{part['lcsc']} is {part.get('stock_status', 'unknown')} "
                                    "at JLCPCB")
                fits = package_fits(part.get("package", ""), _prop(sym, "Footprint"))
                if fits is False:
                    warnings.append(f"{ref}: footprint {_prop(sym, 'Footprint')} may not fit "
                                    f"package {part['package']}")
                ed.touch(sh)
        out: dict[str, Any] = {"part": {k: part.get(k) for k in
                                        ("lcsc", "mpn", "manufacturer", "package", "basic",
                                         "stock", "stock_status", "unit_price") if k in part}}
        if not changed:
            return {**out, "saved": [], "matched": chosen, "note": "nothing changed"}
        files = ed.save(lambda: parse_netlist(app.cli.netlist(root)))
        out.update(saved=files, changed=changed,
                   note="written to the files; KiCad must not have the schematic open")
        if warnings:
            out["warnings"] = warnings
        return out

    @app.tool(title="BOM cost from LCSC prices", open_world=True)
    def bom_cost(
            schematic: SchPath,
            boards: Annotated[int, Field(ge=1, description="Number of boards to build")] = 1,
    ) -> dict[str, Any]:
        """Check stock and price the fitted parts that carry an LCSC number at JLCPCB's
        quantity breaks for the given number of boards: each line has stock_status
        (in stock, short, out of stock), stock sums it up. Also counts
        extended parts (each adds JLCPCB's per-part assembly fee). Parts without an
        LCSC number are listed, not priced. Excludes PCB and assembly charges."""
        root = root_schematic(schematic)
        rows, skipped = bom_rows(parse_netlist(app.cli.netlist(root)))
        lines, unpriced, missing, short = [], [], [], []
        total = 0.0
        extended = set()
        for r in rows:
            if not r["lcsc"]:
                unpriced.append({"refs": r["refs"], "value": r["value"], "mpn": r["mpn"]})
                continue
            need = len(r["refs"]) * boards
            try:
                code = sourcing.lcsc_code(r["lcsc"])
            except errors.KicadError:
                missing.append({"refs": r["refs"], "lcsc": r["lcsc"], "why": "malformed"})
                continue
            part = sourcing.catalogue(code, offline)
            if part is None:
                missing.append({"refs": r["refs"], "lcsc": code, "why": "not listed"})
                continue
            breaks = part.get("price_breaks") or (
                [{"min_qty": 1, "unit_price": part["unit_price"]}]
                if part["unit_price"] is not None else [])
            price = sourcing.unit_price(breaks, need)
            line = {"refs": r["refs"], "lcsc": part["lcsc"], "mpn": part["mpn"],
                    "qty": need, "unit_price": price, "basic": part["basic"],
                    "stock": part["stock"],
                    "stock_status": sourcing.stock_status(part["stock"], need)}
            if part.get("stock_source", "").startswith("LCSC"):
                line["stock_source"] = "LCSC"
            if price is not None:
                line["line_total"] = round(price * need, 4)
                total += price * need
            if not part["basic"]:
                extended.add(part["lcsc"])
            if line["stock_status"] != "in stock":
                short.append({"refs": r["refs"], "lcsc": part["lcsc"],
                              "need": need, "stock": part["stock"]})
            lines.append(line)
        fee = len(extended) * sourcing.EXTENDED_FEE
        out: dict[str, Any] = {
            "boards": boards,
            "stock": {"in_stock": len(lines) - len(short), "short_or_out": len(short),
                      "not_listed": len(missing), "no_lcsc": len(unpriced),
                      "all_buildable": not short and not missing and not unpriced},
            "currency": sourcing.CURRENCY, "lines": lines,
            "parts_total": round(total, 2), "per_board": round(total / boards, 4),
            "extended_parts": len(extended),
            "extended_fee_estimate": fee,
            "source": SOURCE,
            "assumptions": [f"extended parts: about {sourcing.EXTENDED_FEE:g} {sourcing.CURRENCY} "
                            "each per order at JLCPCB assembly",
                            "no attrition, PCB, setup or shipping costs"]}
        if unpriced:
            out["no_lcsc"] = unpriced
            out["hint"] = "parts_search and parts_assign add LCSC numbers"
        if missing:
            out["not_in_catalogue"] = missing
        if short:
            out["short_stock"] = short
            out["hint_stock"] = "parts_search finds in-stock alternatives (same package)"
        if skipped:
            out["not_fitted"] = skipped
        return out
