"""Parts and imports through the MCP layer, offline: a vendor zip installed into the
personal library, and BOM stock/cost plus parts_assign on KiCad's cm5_minima demo
against a canned parts provider."""

import asyncio
import json
import shutil
import stat
import zipfile

import pytest

from kicad_mcp.config import Config
from kicad_mcp.server import build_app
from kicad_mcp.services import sourcing

pytestmark = pytest.mark.skipif(shutil.which("kicad-cli") is None, reason="needs kicad-cli")

SYMBOL = """(kicad_symbol_lib (version 20211014) (generator vendor)
  (symbol "VND_LDO" (in_bom yes) (on_board yes)
    (property "Reference" "U" (id 0) (at 0 5.08 0) (effects (font (size 1.27 1.27))))
    (property "Value" "VND_LDO" (id 1) (at 0 -5.08 0) (effects (font (size 1.27 1.27))))
    (property "Footprint" "VendorParts:SOT23X" (id 2) (at 0 0 0)
      (effects (font (size 1.27 1.27)) hide))
    (property "Datasheet" "" (id 3) (at 0 0 0) (effects (font (size 1.27 1.27)) hide))
    (symbol "VND_LDO_0_1"
      (rectangle (start -5.08 2.54) (end 5.08 -2.54) (stroke (width 0) (type default))
        (fill (type background)))
      (pin power_in line (at -7.62 0 0) (length 2.54)
        (name "VIN" (effects (font (size 1.27 1.27)))) (number "1" (effects (font (size 1.27 1.27)))))
      (pin power_in line (at 0 -5.08 90) (length 2.54)
        (name "GND" (effects (font (size 1.27 1.27)))) (number "2" (effects (font (size 1.27 1.27)))))
      (pin power_out line (at 7.62 0 180) (length 2.54)
        (name "VOUT" (effects (font (size 1.27 1.27)))) (number "3" (effects (font (size 1.27 1.27)))))
    )
  )
)
"""

FOOTPRINT = """(module SOT23X (layer F.Cu) (tedit 5DC5F6A4)
  (attr smd)
  (fp_text reference REF** (at 0 -2.5) (layer F.SilkS) (effects (font (size 1 1) (thickness 0.15))))
  (fp_text value SOT23X (at 0 2.5) (layer F.Fab) (effects (font (size 1 1) (thickness 0.15))))
  (fp_line (start -1.7 -1.6) (end 1.7 -1.6) (layer F.CrtYd) (width 0.05))
  (fp_line (start 1.7 -1.6) (end 1.7 1.6) (layer F.CrtYd) (width 0.05))
  (fp_line (start 1.7 1.6) (end -1.7 1.6) (layer F.CrtYd) (width 0.05))
  (fp_line (start -1.7 1.6) (end -1.7 -1.6) (layer F.CrtYd) (width 0.05))
  (pad 1 smd rect (at -1 0.95) (size 0.9 0.8) (layers F.Cu F.Paste F.Mask))
  (pad 2 smd rect (at -1 -0.95) (size 0.9 0.8) (layers F.Cu F.Paste F.Mask))
  (pad 3 smd rect (at 1 0) (size 0.9 0.8) (layers F.Cu F.Paste F.Mask))
  (model ${KIPRJMOD}/SamacSys_Parts.3dshapes/SOT23X.stp (at (xyz 0 0 0)) (scale (xyz 1 1 1))
    (rotate (xyz 0 0 0)))
)
"""


@pytest.fixture
def app(tmp_path, monkeypatch):
    monkeypatch.setenv("KICAD_CONFIG_HOME", str(tmp_path / "cfg"))
    monkeypatch.setenv("KICAD_MCP_USER_LIB", str(tmp_path / "mylibs"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    return build_app(Config.from_env("full"))


def call(app, _tool, **args):
    result = asyncio.run(app.mcp.call_tool(_tool, args))
    texts = [c.text for c in result.content if c.type == "text"]
    images = [c for c in result.content if c.type == "image"]
    out = json.loads(texts[-1]) if texts else None
    if images and isinstance(out, dict):
        out["_images"] = len(images)
    return out


def error(app, _tool, **args):
    with pytest.raises(Exception) as e:
        call(app, _tool, **args)
    text = str(e.value)
    return json.loads(text[text.index("{"):])["error"]


@pytest.fixture
def vendor_zip(tmp_path):
    z = tmp_path / "LIB_VND_LDO.zip"
    with zipfile.ZipFile(z, "w") as f:
        f.writestr("VND_LDO/KiCad/VND_LDO.kicad_sym", SYMBOL)
        f.writestr("VND_LDO/KiCad/SOT23X.kicad_mod", FOOTPRINT)
        f.writestr("VND_LDO/3D/SOT23X.stp", "ISO-10303-21;\nEND-ISO-10303-21;\n")
        f.writestr("__MACOSX/VND_LDO/KiCad/._VND_LDO.kicad_sym", "junk")
    return z


def test_import_zip(app, vendor_zip, tmp_path):
    r = call(app, "lib_import_zip", path=str(vendor_zip))
    assert r["_images"] == 2
    assert r["symbols"] == [{"lib_id": "mylibs:VND_LDO", "pins": 3,
                             "footprint": "mylibs:SOT23X"}]
    fp = r["footprints"][0]
    assert fp["lib_id"] == "mylibs:SOT23X" and fp["pads"] == 3 and "warning" not in fp
    assert fp["models"] == ["SOT23X.stp"] and r["models"] == ["SOT23X.stp"]
    lib = tmp_path / "mylibs"
    text = (lib / "mylibs.pretty" / "SOT23X.kicad_mod").read_text()
    assert str(lib / "mylibs.3dshapes" / "SOT23X.stp") in text and "(version 2026" in text
    assert {e["nickname"] for e in r["registered"]} == {"mylibs"}
    assert "mylibs" in (tmp_path / "cfg" / "10.0" / "sym-lib-table").read_text()
    # Nothing was unpacked next to the download.
    assert sorted(p.name for p in tmp_path.iterdir()) == ["LIB_VND_LDO.zip", "cache", "cfg",
                                                          "mylibs"]

    e = error(app, "lib_import_zip", path=str(vendor_zip))
    assert e["code"] == "invalid_argument" and "VND_LDO" in e["message"]
    again = call(app, "lib_import_zip", path=str(vendor_zip), overwrite=True)
    assert "symbol VND_LDO" in again["replaced"] and "registered" not in again
    assert (lib / "mylibs.kicad_sym").read_text().count('(symbol "VND_LDO"') == 1


def test_import_needs_kicad_files(app, tmp_path):
    z = tmp_path / "x.zip"
    with zipfile.ZipFile(z, "w") as f:
        f.writestr("Altium/part.PcbLib", "binary")
    assert error(app, "lib_import_zip", path=str(z))["code"] == "not_found"


def test_lcsc_import_offline(tmp_path, monkeypatch):
    monkeypatch.setenv("KICAD_MCP_OFFLINE", "1")
    monkeypatch.setenv("KICAD_MCP_USER_LIB", str(tmp_path / "mylibs"))
    app = build_app(Config.from_env("full"))
    assert "offline" in error(app, "lib_import_lcsc", code="C8734")["message"]


@pytest.fixture
def cm5(tmp_path):
    from conftest import kicad_share
    share = kicad_share()
    if share is None or not (share / "demos" / "cm5_minima").is_dir():
        pytest.skip("KiCad cm5_minima demo not found")
    dst = tmp_path / "cm5"
    shutil.copytree(share / "demos" / "cm5_minima", dst)
    for p in [dst, *dst.rglob("*")]:
        p.chmod(p.stat().st_mode | stat.S_IWUSR)
    return dst / "CM5_MINIMA_3.kicad_sch"


@pytest.fixture
def provider(monkeypatch):
    """Every part in stock at 500 except C15850 (none) and C25744 (not listed)."""
    def fake(url, offline):
        if "easyeda" in url:
            return {"success": True, "result": {
                "lcsc": {"stock": 5, "url": "https://lcsc.com/p"},
                "dataStr": {"head": {"c_para": {"Manufacturer": "UNI-ROYAL(厚声)",
                                                 "Manufacturer Part": "0402WGF1002TCE"}}}}}
        code = url.rsplit("search=C", 1)[-1]
        if code == "25744":
            return {"components": []}
        return {"components": [{"lcsc": int(code), "mfr": f"MPN{code}", "package": "0402",
                                "stock": 0 if code == "15850" else 500,
                                "price": "1-9:0.10,10-:0.05", "is_basic": code != "160402",
                                "is_preferred": False}]}
    monkeypatch.setattr(sourcing, "_get_json", fake)


def test_bom_cost_and_assign(app, cm5, provider):
    r = call(app, "bom_cost", schematic=str(cm5), boards=10)
    lines = {ln["lcsc"]: ln for ln in r["lines"]}
    assert lines["C15850"]["stock_status"] == "out of stock"
    assert lines["C160402"]["stock_status"] == "in stock"
    assert lines["C160402"]["unit_price"] == 0.05 and lines["C160402"]["basic"] is False
    assert r["stock"]["short_or_out"] >= 1 and r["stock"]["all_buildable"] is False
    assert any(s["lcsc"] == "C15850" for s in r["short_stock"])
    assert r["extended_parts"] == 1 and r["extended_fee_estimate"] == 3.0
    assert r["no_lcsc"] and r["parts_total"] == pytest.approx(
        sum(ln.get("line_total", 0) for ln in r["lines"]), abs=0.01)

    r = call(app, "parts_assign", schematic=str(cm5), refs=["R10[78]"], code="C25744")
    assert r["part"]["stock_status"] == "not listed"
    assert set(r["changed"]) == {"R107", "R108"}
    assert r["changed"]["R107"]["Manufacturer"] == "UNI-ROYAL"
    assert any("not listed" in w for w in r["warnings"])
    after = call(app, "sch_get_symbol", schematic=str(cm5), ref="R107")
    fields = after.get("fields") or after.get("properties")
    assert fields["MPN"] == "0402WGF1002TCE"
