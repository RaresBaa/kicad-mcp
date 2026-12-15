"""Part sourcing on canned provider responses (no network)."""

import pytest

from kicad_mcp import errors
from kicad_mcp.services import sourcing
from kicad_mcp.tools.parts import package_fits

PARTS = [
    {"lcsc": 1, "mfr": "OUT", "package": "0402", "stock": 0, "price": 0.001,
     "is_basic": True, "is_preferred": False},
    {"lcsc": 2, "mfr": "EXT", "package": "0402", "stock": 900, "price": "1-9:0.5,10-:0.4",
     "is_basic": False, "is_preferred": True},
    {"lcsc": 3, "mfr": "BASIC", "package": "0402", "stock": 50, "price": 0.01,
     "is_basic": True, "is_preferred": False},
    {"lcsc": 4, "mfr": "NOSTOCK", "package": "0402", "stock": None, "price": 0.02,
     "is_basic": True, "is_preferred": False},
]
EASYEDA = {"success": True, "result": {
    "lcsc": {"stock": 777, "url": "https://lcsc.com/product-detail/x_C4.html"},
    "dataStr": {"head": {"c_para": {"Manufacturer": "UNI-ROYAL(厚声)",
                                     "Manufacturer Part": "NOSTOCK",
                                     "link": "https://item.szlcsc.com/1.html"}}},
    "packageDetail": {"title": "R0402", "dataStr": {"head": {"c_para": {}}}}}}


@pytest.fixture
def provider(monkeypatch):
    calls = []

    def fake(url, offline):
        calls.append(url)
        if offline:
            raise errors.KicadError(errors.INVALID_ARGUMENT, "offline")
        if "easyeda" in url:
            return EASYEDA
        for p in PARTS:
            if f"search=C{p['lcsc']}" in url:
                return {"components": [p]}
        return {"components": PARTS}
    monkeypatch.setattr(sourcing, "_get_json", fake)
    return calls


def test_codes_prices_and_status():
    assert sourcing.lcsc_code(" c8734 ") == "C8734" == sourcing.lcsc_code("8734")
    with pytest.raises(errors.KicadError):
        sourcing.lcsc_code("R12")
    breaks = sourcing.price_breaks("10-99:0.4,1-9:0.5,100-:0.3")
    assert [b["min_qty"] for b in breaks] == [1, 10, 100] and breaks[-1]["max_qty"] is None
    assert [sourcing.unit_price(breaks, q) for q in (1, 10, 5000)] == [0.5, 0.4, 0.3]
    assert sourcing.price_breaks(0.25)[0]["unit_price"] == 0.25
    assert sourcing.stock_status(None) == "unknown"
    assert sourcing.stock_status(0) == "out of stock"
    assert sourcing.stock_status(5, 10) == "short: 5 of 10"
    assert sourcing.stock_status(10, 10) == "in stock"
    assert sourcing._clean_maker("ST(意法半导体)") == "ST"
    assert sourcing._clean_maker("Texas Instruments (TI)") == "Texas Instruments (TI)"


def test_search_hides_out_of_stock_and_ranks(provider):
    r = sourcing.search("10k", offline=False)
    # Unknown stock is kept, after the parts known to be in stock.
    assert [p["mpn"] for p in r["parts"]] == ["BASIC", "EXT", "NOSTOCK"]
    assert r["out_of_stock_hidden"] == 1 and "note_stock" in r
    every = sourcing.search("10k", offline=False, in_stock=False)
    assert [p["stock_status"] for p in every["parts"]] == [
        "in stock", "in stock", "unknown", "out of stock"]


def test_missing_stock_falls_back_to_lcsc(provider):
    p = sourcing.catalogue("C4", offline=False)
    assert p["stock"] == 777 and p["stock_status"] == "in stock"
    assert p["stock_source"].startswith("LCSC")
    assert sourcing.catalogue("C2", offline=False)["stock_source"] == "JLCPCB assembly"
    assert sourcing.catalogue("C99", offline=False) is None


def test_details_prefer_a_pdf_datasheet(provider):
    p = sourcing.lcsc("C4", offline=False)
    assert p["manufacturer"] == "UNI-ROYAL"
    # The szlcsc link is a product page, not a PDF.
    assert p["datasheet"] == "https://lcsc.com/product-detail/x_C4.html"


def test_offline_is_refused(provider):
    with pytest.raises(errors.KicadError):
        sourcing.search("10k", offline=True)


def test_package_fits():
    assert package_fits("0402", "Resistor_SMD:R_0402_1005Metric")
    assert package_fits("LQFP-48(7x7)", "Package_QFP:LQFP-48_7x7mm_P0.5mm")
    assert package_fits("0603", "Resistor_SMD:R_0402_1005Metric") is False
    assert package_fits("SOT-23", "") is None
