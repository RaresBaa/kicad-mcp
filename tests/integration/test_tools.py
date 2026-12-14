"""Tool-level tests through the MCP layer, using kicad-cli and KiCad's demo projects."""

import asyncio
import base64
import json
import shutil

import pytest

from kicad_mcp.config import Config
from kicad_mcp.server import build_app

pytestmark = pytest.mark.skipif(shutil.which("kicad-cli") is None, reason="needs kicad-cli")


@pytest.fixture(scope="module")
def app():
    return build_app(Config.from_env("full"))


def call(app, _tool, **args):
    result = asyncio.run(app.mcp.call_tool(_tool, args))
    texts = [c.text for c in result.content if c.type == "text"]
    images = [c for c in result.content if c.type == "image"]
    data = json.loads(texts[0]) if texts else None
    return (data, images) if images else data


def test_status(app):
    s = call(app, "kicad_status")
    assert s["kicad_cli"].startswith("10.")


def test_schematic_reads_match_netlist(app, demo):
    p = str(demo("pic_programmer"))
    ov = call(app, "sch_overview", schematic=p)
    assert len(ov["sheets"]) == 2 and ov["unannotated"] == []
    syms = call(app, "sch_list_symbols", schematic=p, ref="U6")["symbols"]
    assert syms[0]["value"] == "PIC_8_PINS"
    pin = call(app, "sch_pin_net", schematic=p, pin="U6.1")
    assert pin["net"] == "/pic_sockets/VCC_PIC" and "C6.1" in pin["connected_to"]
    detail = call(app, "sch_get_symbol", schematic=p, ref="U6")
    assert {p["number"]: p["net"] for p in detail["pins"]}["1"] == "/pic_sockets/VCC_PIC"
    bom = call(app, "sch_bom", schematic=p)
    assert bom["parts"] == 63


def test_erc_and_drc(app, demo):
    p = str(demo("pic_programmer"))
    erc = call(app, "sch_erc", schematic=p)
    assert "counts" in erc
    drc = call(app, "pcb_drc", board=p)
    assert drc["source"] == "file" and drc["counts"]["schematic_parity"] == 0


def test_board_reads(app, demo):
    p = str(demo("pic_programmer"))
    ov = call(app, "pcb_overview", board=p)
    assert ov["size_mm"] == [160.02, 99.06] and ov["counts"]["footprints"] == 63
    c1 = call(app, "pcb_get_footprint", board=p, ref="C1")
    assert c1["rotation"] == 180 and c1["pads"][1]["at"] == [85.49, 78.867]
    nets = call(app, "pcb_nets", board=p, name="VCC")
    assert nets["nets"][0]["track_length_mm"] > 0


def test_library_reads(app):
    r = call(app, "sym_get", lib_id="Device:R")
    assert [p["number"] for p in r["pins"]] == ["1", "2"]
    fp = call(app, "fp_get", lib_id="Resistor_SMD:R_0603_1608Metric")
    assert {p["number"] for p in fp["pads"]} == {"1", "2"}
    hits = call(app, "lib_search_footprints", query="SOIC-8 3.9x4.9", limit=3)["results"]
    assert all("SOIC-8" in h["name"] for h in hits)


def test_not_found_is_structured(app, demo):
    p = str(demo("pic_programmer"))
    with pytest.raises(Exception) as e:
        call(app, "pcb_get_footprint", board=p, ref="NOPE")
    assert '"code": "not_found"' in str(e.value)


@pytest.mark.skipif(shutil.which("rsvg-convert") is None, reason="needs librsvg")
def test_screenshots(app, demo):
    p = str(demo("pic_programmer"))
    meta, images = call(app, "screenshot", path=p, scale=True, width=800)
    png = base64.b64decode(images[0].data)
    assert png[:8] == b"\x89PNG\r\n\x1a\n"
    assert meta["grid_mm"] > 0 and meta["width_px"] == 800
    meta, _ = call(app, "screenshot", path=p, refs=["U6"], width=600)
    assert meta["outlined"] == ["U6"]
    meta, _ = call(app, "screenshot", target="schematic", path=p)
    assert "pic_programmer" in meta["sheets"]
    meta, _ = call(app, "screenshot", target="footprint", item="Resistor_SMD:R_0603_1608Metric", scale=True)
    assert "relative" in meta["coordinates"]


def test_calc_tools(app):
    w = call(app, "calc_trace_width", current=2, copper_oz=2, standard="ipc2221", length_mm=50)
    assert 0.3 < w["width_mm"] < 0.6 and w["resistance_ohm"] > 0 and "formula" in w
    z = call(app, "calc_impedance", kind="microstrip", h=1.6, er=4.4, target=50)
    assert 2.9 < z["w_mm"] < 3.2
    with pytest.raises(Exception, match="invalid_argument"):
        call(app, "calc_impedance", kind="stripline", w=0.2)


def test_calc_impedance_from_board_stackup(app, demo):
    board = str(demo("video") / "video.kicad_pcb")
    outer = call(app, "calc_impedance", board=board, layer="F.Cu", target=50)
    assert outer["kind"] == "microstrip" and outer["from_board"]["h"] > 0
    inner = call(app, "calc_impedance", board=board, layer="In1.Cu", w=0.2)
    assert inner["kind"] == "stripline" and 20 < inner["z0_ohm"] < 120
