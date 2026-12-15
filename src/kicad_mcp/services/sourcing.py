"""Part sourcing from JLCPCB/LCSC: jlcsearch (stock, prices, basic/extended) and
EasyEDA's part pages (manufacturer, datasheet). Neither needs an API key."""

from __future__ import annotations

import json
import re
import time
import urllib.parse
from typing import Any

from .. import errors
from .datasheet import download

JLCSEARCH = "https://jlcsearch.tscircuit.com/components/list.json"
EASYEDA = "https://easyeda.com/api/products/{code}/components?version=6.4.19.5"
CURRENCY = "USD"
# JLCPCB's fee per unique extended part in an assembly order.
EXTENDED_FEE = 3.0
_TTL = 600
_cache: dict[str, tuple[float, Any]] = {}


def lcsc_code(code: str) -> str:
    m = re.fullmatch(r"\s*[Cc]?(\d{1,9})\s*", str(code))
    if not m:
        raise errors.KicadError(errors.INVALID_ARGUMENT, f"not an LCSC part number: {code!r}",
                                hint="LCSC numbers look like C8734")
    return f"C{int(m.group(1))}"


def _get_json(url: str, offline: bool) -> Any:
    hit = _cache.get(url)
    if hit and time.monotonic() - hit[0] < _TTL:
        return hit[1]
    if offline:
        raise errors.KicadError(errors.INVALID_ARGUMENT, "part lookups are disabled (offline)",
                                hint="unset KICAD_MCP_OFFLINE to use the parts providers")
    data, _ = download(url, offline, 8 * 1024 * 1024)
    try:
        value = json.loads(data)
    except ValueError:
        raise errors.KicadError(errors.PARSE_FAILED, "the parts provider sent no JSON",
                                url=url) from None
    _cache[url] = (time.monotonic(), value)
    return value


def price_breaks(raw: Any) -> list[dict[str, Any]]:
    """'1-9:1.52,10-29:1.32,1000-:0.97' (or a single number) as quantity breaks."""
    if isinstance(raw, (int, float)):
        return [{"min_qty": 1, "max_qty": None, "unit_price": float(raw)}]
    out = []
    for part in str(raw or "").split(","):
        m = re.fullmatch(r"\s*(\d+)-(\d*):([\d.]+)\s*", part)
        if m:
            out.append({"min_qty": int(m.group(1)),
                        "max_qty": int(m.group(2)) if m.group(2) else None,
                        "unit_price": float(m.group(3))})
    return sorted(out, key=lambda b: b["min_qty"])


def unit_price(breaks: list[dict[str, Any]], qty: int) -> float | None:
    """The price at qty; below the first break JLCPCB sells the first break."""
    if not breaks:
        return None
    best = breaks[0]["unit_price"]
    for b in breaks:
        if qty >= b["min_qty"]:
            best = b["unit_price"]
    return best


def stock_status(stock: int | None, need: int = 1) -> str:
    if stock is None:
        return "unknown"
    if stock <= 0:
        return "out of stock"
    return "in stock" if stock >= need else f"short: {stock} of {need}"


def _part(c: dict[str, Any]) -> dict[str, Any]:
    breaks = price_breaks(c.get("price"))
    out = {"lcsc": f"C{c.get('lcsc')}", "mpn": c.get("mfr", ""),
           "package": c.get("package", ""), "description": c.get("description", ""),
           "stock": c.get("stock"), "stock_status": stock_status(c.get("stock")),
           "basic": bool(c.get("is_basic")),
           "preferred": bool(c.get("is_preferred")),
           "unit_price": breaks[0]["unit_price"] if breaks else None}
    if len(breaks) > 1:
        out["price_breaks"] = breaks
    if c.get("subcategory") or c.get("category"):
        out["category"] = c.get("subcategory") or c.get("category")
    return out


def search(query: str, offline: bool, package: str | None = None, basic_only: bool = False,
           in_stock: bool = True, limit: int = 10) -> dict[str, Any]:
    params = {"search": query}
    if package:
        params["package"] = package
    if basic_only:
        params["is_basic"] = "true"
    data = _get_json(f"{JLCSEARCH}?{urllib.parse.urlencode(params)}", offline)
    found = [_part(c) for c in data.get("components", [])]
    hidden = 0
    if in_stock:
        hidden = sum(1 for p in found if p["stock"] is not None and p["stock"] <= 0)
        found = [p for p in found if p["stock"] is None or p["stock"] > 0]
    rank = {"in stock": 0, "unknown": 1}
    # In stock first; basic parts carry no extended-part fee; then preferred, then stock.
    found.sort(key=lambda p: (rank.get(p["stock_status"], 2), not p["basic"],
                              not p["preferred"], -(p["stock"] or 0)))
    out: dict[str, Any] = {"parts": found[:limit], "matches": len(found)}
    if hidden:
        out["out_of_stock_hidden"] = hidden
    if any(p["stock_status"] == "unknown" for p in out["parts"]):
        out["note_stock"] = "stock 'unknown': the catalogue has no figure; parts_lcsc checks it"
    return out


def _clean_maker(name: str) -> str:
    """'ST(意法半导体)' -> 'ST': drop a parenthesised local-language name."""
    return re.sub(r"\s*[(（][^)）]*[^\x00-\x7f][^)）]*[)）]\s*$", "", name).strip()


def easyeda_info(code: str, offline: bool) -> dict[str, Any]:
    data = _get_json(EASYEDA.format(code=code), offline)
    res = data.get("result") if isinstance(data, dict) else None
    if not data or not data.get("success") or not res:
        return {}
    para = (res.get("dataStr") or {}).get("head", {}).get("c_para", {})
    pkg = res.get("packageDetail") or {}
    pkg_para = (pkg.get("dataStr") or {}).get("head", {}).get("c_para", {})
    out = {"manufacturer": _clean_maker(para.get("Manufacturer", "")),
           "mpn": para.get("Manufacturer Part", "") or para.get("name", ""),
           "product_page": (res.get("lcsc") or {}).get("url", ""),
           "easyeda_footprint": pkg.get("title") or para.get("package", ""),
           "jlc_class": para.get("JLCPCB Part Class", "")}
    links = [pkg_para.get("link") or "", para.get("link") or ""]
    # The links are sometimes product pages on the Chinese site: only take a PDF.
    pdf = next((u for u in links if re.search(r"(?i)\.pdf(\?|$)", u)), "")
    out["datasheet"] = pdf or out["product_page"]
    out = {k: v for k, v in out.items() if v}
    stock = (res.get("lcsc") or {}).get("stock")
    if isinstance(stock, int):
        out["lcsc_stock"] = stock
    return out


def catalogue(code: str, offline: bool) -> dict[str, Any] | None:
    """JLCPCB's entry for a part (stock, prices), or None if it is not listed."""
    code = lcsc_code(code)
    data = _get_json(f"{JLCSEARCH}?{urllib.parse.urlencode({'search': code})}", offline)
    hit = next((c for c in data.get("components", []) if f"C{c.get('lcsc')}" == code), None)
    if hit is None:
        return None
    part = _part(hit)
    if part["stock"] is None:
        # jlcsearch has no stock for some parts: LCSC's own stock is the next best.
        try:
            lcsc_stock = easyeda_info(code, offline).get("lcsc_stock")
        except errors.KicadError:
            lcsc_stock = None
        if lcsc_stock is not None:
            part.update(stock=lcsc_stock, stock_status=stock_status(lcsc_stock),
                        stock_source="LCSC distributor (JLCPCB assembly stock unknown)")
    else:
        part["stock_source"] = "JLCPCB assembly"
    return part


def lcsc(code: str, offline: bool) -> dict[str, Any]:
    code = lcsc_code(code)
    hit = catalogue(code, offline)
    try:
        info = easyeda_info(code, offline)
    except errors.KicadError:
        info = {}
    if hit is None and not info:
        raise errors.KicadError(errors.NOT_FOUND, f"{code} is not a known LCSC part",
                                hint="parts_search finds parts by value, package or MPN")
    out = hit or {"lcsc": code, "stock": None, "stock_status": "not listed",
                  "note": "not in JLCPCB's assembly catalogue: no stock or price"}
    for k, v in info.items():
        if k == "mpn" and out.get("mpn"):
            continue
        out[k] = v
    return out
