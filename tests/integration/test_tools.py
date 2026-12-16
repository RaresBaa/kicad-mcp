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


@pytest.fixture
def cache(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    return tmp_path / "cache"


needs_poppler = pytest.mark.skipif(shutil.which("pdftotext") is None, reason="needs poppler")


@needs_poppler
def test_datasheet_embedded_in_footprint(app, cache):
    from conftest import kicad_share
    project = kicad_share() / "demos" / "vme-wren"
    d = call(app, "ds_get", footprint="wren:INFINEON_TDA21535", project=str(project))
    assert d["pages"] > 5 and "kicad-embed://TDA21535.pdf" in d["source"]
    assert "TDA21535" in d["first_page"] and d["sections"]
    hits = call(app, "ds_read", doc=d["doc"], query="TDA21535")["hits"]
    assert hits and hits[0]["snippets"]
    text = call(app, "ds_read", doc=d["doc"], pages="1-2")["pages"]
    assert [p["page"] for p in text] == [1, 2]
    meta, images = call(app, "ds_page", doc=d["doc"], page=1, region=[0, 0, 1, 0.5])
    png = base64.b64decode(images[0].data)
    assert png[:4] == b"\x89PNG" and meta["region"] == [0, 0, 1, 0.5]
    # same content -> same id, served from the cache
    again = call(app, "ds_get", footprint="wren:INFINEON_TDA21535", project=str(project))
    assert again["doc"] == d["doc"]


@needs_poppler
def test_datasheet_download_and_landing_page(app, cache):
    import functools
    import http.server
    import threading
    from conftest import kicad_share
    src = kicad_share() / "demos" / "vme-wren"
    d = call(app, "ds_get", footprint="wren:INFINEON_TDA21535", project=str(src))
    served = cache.parent / "www"
    served.mkdir()
    (served / "part.pdf").write_bytes(open(d["pdf"], "rb").read())
    (served / "product.html").write_text('<html><a href="part.pdf">Datasheet</a></html>')
    handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(served))
    handler.log_message = lambda *a: None
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    try:
        got = call(app, "ds_get", url=f"{base}/part.pdf")
        assert got["doc"] == d["doc"]
        with pytest.raises(Exception, match="part.pdf"):
            call(app, "ds_get", url=f"{base}/product.html")
    finally:
        srv.shutdown()


def test_ref_fetch_local_archive(app, cache, tmp_path, monkeypatch):
    import io
    import zipfile
    from kicad_mcp.services import refdesign
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("eval-main/hw/eval.kicad_pro", "{}")
        z.writestr("eval-main/hw/eval.kicad_sch", "(kicad_sch)")
        z.writestr("eval-main/docs/guide.pdf", "%PDF")
    monkeypatch.setattr(refdesign, "download", lambda url, offline, limit: (buf.getvalue(), url))
    out = call(app, "ref_fetch", url="https://github.com/acme/eval")
    assert out["projects"][0]["project"].endswith("hw/eval.kicad_pro")
    assert out["projects"][0]["schematic"] and out["pdfs"][0].endswith("guide.pdf")


def test_file_edits_when_kicad_has_the_board_closed(app, demo, tmp_path):
    from kicad_mcp.backends import sexpr
    board = demo("pic_programmer") / "pic_programmer.kicad_pcb"

    def pad_angles(ref):
        root = sexpr.parse(board.read_text()).root
        fp = next(f for f in root.lists("footprint")
                  if any(p.value(1) == ref for p in f.lists("property")))
        rot = (fp.find("at").nums() + [0])[2]
        return [((p.find("at").nums() + [0, 0])[2] - rot) % 360 for p in fp.lists("pad")]

    rel = pad_angles("U1")
    out = call(app, "pcb_move", board=str(board), refs=["U1"], to=[120, 60], rotation=90)
    assert out["source"] == "file" and out["saved"] and out["undo_steps"] == 0
    assert out["items"][0]["at"] == [120, 60] and out["items"][0]["rotation"] == 90
    assert pad_angles("U1") == rel  # pads turn with the part

    # KiCad reads the edited file back the same way (its .pos file has y pointing up).
    pos = tmp_path / "pos.csv"
    call(app, "fab_export", kind="pos", output=str(pos), board=str(board))
    row = next(r.split(",") for r in pos.read_text().splitlines() if r.startswith('"U1"'))
    assert [float(row[3]), abs(float(row[4])), float(row[5])] == [120, 60, 90]

    with pytest.raises(Exception, match="flipping needs the board open"):
        call(app, "pcb_move", board=str(board), refs=["U1"], side="bottom")
    assert call(app, "pcb_lock", board=str(board), refs=["U1"])["count"] == 1
    with pytest.raises(Exception, match="U1 locked"):
        call(app, "pcb_move", board=str(board), refs=["U1"], by=[1, 0])
    call(app, "pcb_lock", board=str(board), refs=["U1"], locked=False)
    gone = call(app, "pcb_delete", board=str(board), refs=["U1"])["deleted"]
    assert gone[0]["ref"] == "U1"
    assert call(app, "pcb_overview", board=str(board))["counts"]["footprints"] == 62


def test_board_checks_on_a_real_board(app, demo):
    folder = demo("cm5_minima")
    board = str(folder / "CM5_MINIMA_3.kicad_pcb")
    nets = call(app, "pcb_nets", board=board, name="+5V")["nets"]
    assert nets and nets[0]["track_length_mm"] > 0  # old files name track nets by code

    pro = folder / "CM5_MINIMA_3.kicad_pro"
    settings = json.loads(pro.read_text())
    settings["text_variables"] = {"CURRENT_+5V": "3A", "CURRENT_/USB_C.D_*": "50mA"}
    pro.write_text(json.dumps(settings))
    r = call(app, "pcb_check_current_capacity", board=board, currents={"+5V": 0.1})
    by_net = {e["net"]: e for e in r["nets"]}
    assert by_net["+5V"]["current_a"] == 0.1 and by_net["+5V"]["from"] == "+5V"
    assert by_net["/USB_C.D_P"]["status"] == "ok"
    assert "text variable CURRENT_/USB_C.D_*" in by_net["/USB_C.D_N"]["from"]
    r = call(app, "pcb_check_current_capacity", board=board)
    five = next(e for e in r["nets"] if e["net"] == "+5V")
    assert five["status"] == "undersized" and five["zones_on"]
    assert all(t["copper_um"] == 35 for t in five["tracks"] if t["layer"] == "F.Cu")

    z = call(app, "pcb_check_impedance", board=board)
    assert z["checked"]["pairs"] == 18
    usb = next(e for e in z["results"] if e.get("pair") == ["/USB_C.D_P", "/USB_C.D_N"])
    assert usb["net_class"] == "90ohm" and usb["status"] == "ok"
    assert 85 < usb["segments"][0]["zdiff_ohm"] < 100
    rst = next(e for e in z["results"] if e.get("net") == "/CM5/PCIE_PI.nRST")
    assert rst["status"] == "no_target"
    z = call(app, "pcb_check_impedance", board=board, nets=["/CM5/ETH_PI.TRD0_N"])
    assert z["checked"] == {"nets": 0, "pairs": 1}
    with pytest.raises(Exception, match="not_found"):
        call(app, "pcb_check_impedance", board=board, net_class="75ohm")


def test_review_report(app, demo):
    p = str(demo("pic_programmer"))
    tree = call(app, "review_power_tree", project=p)
    by = {c["ref"]: c for c in tree["converters"]}
    assert by["U3"]["vout"] == 5.0 and by["U3"]["output"] == "VCC"
    assert by["U4"]["type"] == "boost" and by["U4"]["output"] == "VPP"
    assert "connector P1 (via D1)" in tree["tree"][0]
    rep = call(app, "review_report", project=p)
    verdicts = {c["check"]: c["verdict"] for c in rep["checks"]}
    assert list(verdicts) == ["erc", "drc", "parity", "missing", "power_tree", "decoupling",
                              "esd", "silkscreen"]
    assert verdicts["parity"] == "PASS" and verdicts["decoupling"] == "WARN"
    assert rep["verdict"] in ("WARN", "FAIL") and rep["board_source"] == "file"
    esd = call(app, "review_esd", project=p, connectors=["J1"])
    assert esd["connectors"][0]["unprotected"] == ["/PC-CLOCK-OUT", "/PC-DATA-IN",
                                                    "/PC-DATA-OUT", "/VPP_ON"]


def test_fab_ibom(app, demo):
    if not shutil.which("generate_interactive_bom"):
        pytest.skip("InteractiveHtmlBom not installed")
    d = demo("pic_programmer")
    r = call(app, "fab_ibom", board=str(d / "pic_programmer.kicad_pcb"), exclude=["J*"])
    html = d / "bom" / "pic_programmer-ibom.html"
    assert r["html"] == str(html) and html.stat().st_size > 50_000
    assert r["columns"][:2] == ["Value", "Footprint"]
    assert r["bom_lines"] > 10 and r["parts"] > 40 and r["bottom"] == 0
    assert "J1" in r["left_out"] and r["nets"] > 20


def test_fab_panelize(app, demo):
    if not shutil.which("kikit"):
        pytest.skip("KiKit not installed")
    d = demo("pic_programmer")
    r = call(app, "fab_panelize", board=str(d / "pic_programmer.kicad_pcb"), rows=1, cols=2,
             label="{boardTitle}")
    out = d / "panel" / "pic_programmer-panel.kicad_pcb"
    assert r["panel"] == str(out) and out.is_file() and r["boards"] == 2
    assert not (d / "panel" / "~pic_programmer-panel.kicad_pro.lck").exists()
    assert (d / "panel" / "pic_programmer-panel.kikit.json").is_file()
    w, h = r["size_mm"]
    assert 300 < w < 340 and 100 < h < 125
    assert r["drc"]["new_in_panel"] == {}
    with pytest.raises(Exception, match="replace the board"):
        call(app, "fab_panelize", board=str(d / "pic_programmer.kicad_pcb"),
             output=str(d / "pic_programmer.kicad_pcb"))
