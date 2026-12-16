"""Live PCB tools against a headless pcbnew (Xvfb) with the IPC API enabled.

pcbnew runs with its own config folder and socket, so a KiCad the user is running
is never touched.
"""

import asyncio
import json
import shutil
from dataclasses import replace
from pathlib import Path

import pytest

from kicad_mcp.config import Config
from kicad_mcp.server import build_app

pytestmark = pytest.mark.skipif(
    not (shutil.which("pcbnew") and shutil.which("xvfb-run")), reason="needs pcbnew and xvfb-run")


@pytest.fixture(scope="module")
def pcbnew(tmp_path_factory):
    from conftest import kicad_share
    share = kicad_share()
    if share is None:
        pytest.skip("KiCad demos not found")
    root = tmp_path_factory.mktemp("live")
    proj = root / "pic_programmer"
    shutil.copytree(share / "demos" / "pic_programmer", proj)
    for p in [proj, *proj.rglob("*")]:
        p.chmod(p.stat().st_mode | 0o200)
    board = proj / "pic_programmer.kicad_pcb"
    from conftest import headless_pcbnew
    with headless_pcbnew(root, board) as (sock, display):
        yield sock, board, display


@pytest.fixture(scope="module")
def app(pcbnew):
    return build_app(replace(Config.from_env("full"), api_socket=pcbnew[0]))


def call(app, _tool, **args):
    result = asyncio.run(app.mcp.call_tool(_tool, args))
    return json.loads(result.content[0].text)


def fp(app, ref):
    return next(f for f in call(app, "pcb_items", types=["footprint"])["items"] if f["ref"] == ref)


def test_reads_are_live(app, pcbnew):
    ov = call(app, "pcb_overview")
    assert ov["source"].startswith("kicad (live") and ov["counts"]["footprints"] == 63
    by_path = call(app, "pcb_overview", board=str(pcbnew[1]))
    assert by_path["source"].startswith("kicad (live")


def test_checks_use_the_live_net_classes(app, monkeypatch):
    from kicad_mcp.tools import pcb_check
    monkeypatch.setattr(pcb_check, "_settings", lambda src: {})  # only KiCad can answer
    r = call(app, "pcb_check_current_capacity", currents={"POWER": "1.5A"})
    assert r["source"].startswith("kicad (live")
    assert {e["net"] for e in r["nets"]} == {"GND", "VCC"}
    assert all(e["from"].startswith("POWER") for e in r["nets"])
    z = call(app, "pcb_check_impedance", nets=["VCC"], target_ohm=50)
    vcc = z["results"][0]
    assert vcc["net_class"] == "POWER" and vcc["segments"][0]["z0_ohm"] > 0


def test_move_rotate_flip_and_undo(app):
    before = fp(app, "C1")
    out = call(app, "pcb_move", refs=["C1"], to=[120, 60], rotation=90)
    item = out["items"][0]
    assert item["at"] == [120, 60] and item["rotation"] == 90 and out["undo_steps"] == 1
    out = call(app, "pcb_move", refs=["C1"], side="bottom")
    assert out["items"][0]["side"] == "bottom" and out["undo_steps"] == 2
    call(app, "pcb_undo", steps=3)
    assert fp(app, "C1")["at"] == before["at"]
    assert fp(app, "C1")["side"] == "top"


def test_group_move_keeps_layout(app):
    a, b = fp(app, "R1"), fp(app, "R2")
    call(app, "pcb_move", refs=["R1", "R2"], by=[1.5, -2])
    a2, b2 = fp(app, "R1"), fp(app, "R2")
    assert a2["at"] == pytest.approx([a["at"][0] + 1.5, a["at"][1] - 2])
    assert b2["at"] == pytest.approx([b["at"][0] + 1.5, b["at"][1] - 2])
    call(app, "pcb_undo")


def test_patterns_and_align(app):
    out = call(app, "pcb_place", refs=["R1", "R2", "R3"], pattern="row", origin=[50, 50], pitch=3)
    assert [i["at"] for i in out["items"]] == [[50, 50], [53, 50], [56, 50]]
    out = call(app, "pcb_place", refs=["R1", "R2", "R3", "R4"], pattern="circle",
               origin=[80, 80], radius=10, rotation=0)
    pts = {i["ref"]: i for i in out["items"]}
    assert pts["R1"]["at"] == pytest.approx([90, 80]) and pts["R2"]["at"] == pytest.approx([80, 70])
    assert pts["R2"]["rotation"] == pytest.approx(90)
    out = call(app, "pcb_align", refs=["R1", "R2", "R3"], edge="left", distribute=True)
    assert len({i["at"][0] for i in out["items"]}) == 1
    call(app, "pcb_undo", steps=3)


def test_place_near_pin(app):
    out = call(app, "pcb_place_near", ref="C2", pin="U1.1", gap=0.5)
    c2 = out["items"][0]
    assert out["anchor_pin"]["net"] == "GND"
    # U1 pin 1 is on the IC's left column: C2 ends up level with it, further left.
    assert c2["at"][1] == pytest.approx(out["anchor_pin"]["at"][1], abs=1)
    assert c2["at"][0] < out["anchor_pin"]["at"][0]
    call(app, "pcb_undo")


def test_locked_parts_need_force(app):
    call(app, "pcb_lock", refs=["C3"])
    with pytest.raises(Exception, match="locked"):
        call(app, "pcb_move", refs=["C3"], by=[1, 0])
    call(app, "pcb_move", refs=["C3"], by=[1, 0], force=True)
    call(app, "pcb_undo", steps=2)
    assert fp(app, "C3")["locked"] is False


def test_tracks_vias_width_delete(app):
    out = call(app, "pcb_add_track", from_pin="U1.1", to_pin="U1.2", layer="F.Cu")
    assert out["net"] == "GND" and out["width"] == 0.8  # the POWER net class width
    uuids = [i["uuid"] for i in out["items"]]
    with pytest.raises(Exception, match="different nets"):
        call(app, "pcb_add_track", from_pin="U1.1", to_pin="C1.1")
    via = call(app, "pcb_add_via", at=[60, 60], net="GND")["items"][0]
    assert via["diameter"] == 1.6 and via["drill"] == 0.6
    out = call(app, "pcb_set_track_width", uuids=uuids, width=0.5)
    assert out["changed"] == len(uuids)
    assert all(i["width"] == 0.5 for i in call(app, "pcb_items", uuids=uuids)["items"])
    hit = call(app, "pcb_items", at=[60, 60], types=["via"])
    assert [i["uuid"] for i in hit["items"]] == [via["uuid"]]
    call(app, "pcb_delete", uuids=[*uuids, via["uuid"]])
    with pytest.raises(Exception, match="not_found"):
        call(app, "pcb_items", uuids=uuids[:1])


def test_zone_outline_text(app):
    z = call(app, "pcb_add_zone", net="GND", layers=["B.Cu"], priority=1, name="gnd")
    assert z["items"][0]["filled"] and len(z["items"][0]["outline"]) == 4
    with pytest.raises(Exception, match="Edge.Cuts"):
        call(app, "pcb_board_outline", size=[50, 40])
    out = call(app, "pcb_board_outline", size=[50, 40], origin=[100, 100], corner_radius=3,
               replace=True)
    assert out["replaced"] >= 1 and len(out["items"]) == 8
    t = call(app, "pcb_add_text", text="REV ${REVISION}", at=[110, 135], layer="B.SilkS")
    assert t["items"][0]["layer"] == "B.SilkS"
    assert call(app, "pcb_refill_zones")["zones"] >= 1
    call(app, "pcb_undo", steps=3)


def test_selection_and_view(app):
    call(app, "pcb_select", refs=["U1", "C1"])
    assert sorted(call(app, "pcb_selection")["refs"]) == ["C1", "U1"]
    call(app, "pcb_select")
    assert call(app, "pcb_selection")["count"] == 0
    v = call(app, "pcb_view", visible_layers=["F.Cu", "Edge.Cuts"], active_layer="B.Cu",
             zoom="fit")
    assert v["active_layer"] == "B.Cu" and set(v["visible_layers"]) >= {"F.Cu", "Edge.Cuts"}


def _local_pads(fp) -> dict[str, tuple[float, float]]:
    return {p.value(0): tuple(round(v, 4) for v in p.find("at").nums()[:2])
            for p in fp.lists("pad")}


def test_add_footprint_from_library(app, pcbnew):
    from kicad_mcp.backends import sexpr
    from kicad_mcp.errors import KicadError
    from kicad_mcp.model.library import find_lib
    try:
        jumper = Path(find_lib("fp", "Jumper", pcbnew[1].parent).path)
        resistor = Path(find_lib("fp", "Resistor_SMD", pcbnew[1].parent).path)
    except KicadError:
        pytest.skip("stock footprint libraries not found")
    out = call(app, "pcb_add_footprint", footprint="Resistor_SMD:R_0603_1608Metric", ref="R100",
               at=[200, 40], rotation=30, nets={"1": "GND", "2": "VCC"})
    item = out["items"][0]
    assert item["at"] == [200, 40] and item["rotation"] == 30 and item["side"] == "top"
    assert out["undo_steps"] == 1
    pads = [p for p in call(app, "pcb_items", types=["pad"], region=[198, 38, 202, 42])["items"]
            if p["parent_uuid"] == item["uuid"]]
    assert sorted(p["net"] for p in pads) == ["GND", "VCC"]

    # A custom-pad footprint on the bottom: flipped, still at the requested angle.
    out = call(app, "pcb_add_footprint", ref="JP100", at=[210, 40], rotation=30, side="bottom",
               footprint="Jumper:SolderJumper-2_P1.3mm_Bridged2Bar_RoundedPad1.0x1.5mm")
    item = out["items"][0]
    assert item["side"] == "bottom" and item["rotation"] == 30 and out["undo_steps"] == 2
    with pytest.raises(Exception, match="already on the board"):
        call(app, "pcb_add_footprint", footprint="Resistor_SMD:R_0603_1608Metric", ref="R100",
             at=[0, 0])
    with pytest.raises(Exception, match="no pad 3"):
        call(app, "pcb_add_footprint", footprint="Resistor_SMD:R_0603_1608Metric", ref="R101",
             at=[0, 0], nets={"3": "GND"})

    # Saved, KiCad stores pads relative to the footprint: they must match the library.
    call(app, "pcb_save")
    saved = {next(p.value(1) for p in f.lists("property") if p.value(0) == "Reference"): f
             for f in sexpr.parse(pcbnew[1].read_text()).root.lists("footprint")}
    lib_r = sexpr.parse((resistor / "R_0603_1608Metric.kicad_mod").read_text()).root
    assert _local_pads(saved["R100"]) == _local_pads(lib_r)
    lib_j = sexpr.parse((jumper / "SolderJumper-2_P1.3mm_Bridged2Bar_RoundedPad1.0x1.5mm"
                                  ".kicad_mod").read_text()).root
    mirrored = {k: (x, -y + 0.0) for k, (x, y) in _local_pads(lib_j).items()}
    assert _local_pads(saved["JP100"]) == mirrored
    assert saved["JP100"].find("pad").find("primitives") is not None


def test_markers(app, pcbnew):
    out = call(app, "pcb_mark", markers=[{"at": [100, 90], "message": "check this", "severity":
                                          "error"}, {"at": [101, 90], "message": "and this"}])
    assert out["added"] == 2
    assert call(app, "pcb_mark", clear=True)["cleared"] == 2
    with pytest.raises(Exception, match="needs at"):
        call(app, "pcb_mark", markers=[{"at": [1], "message": "x"}])
    first = call(app, "pcb_drc_show")
    assert first["marked"] == sum(first["by_type"].values())
    assert call(app, "pcb_drc_show")["cleared"] == first["marked"]


def test_save_writes_the_file(app, pcbnew):
    board = pcbnew[1]
    call(app, "pcb_move", refs=["R5"], to=[33.3, 44.4])
    call(app, "pcb_save")
    assert "33.3 44.4" in board.read_text()


@pytest.mark.skipif(not shutil.which("freerouting"), reason="needs freerouting")
def test_autoroute(app):
    tracks = call(app, "pcb_items", types=["track", "via"], net="/CLOCK-RB6")["items"]
    assert tracks
    before = call(app, "pcb_drc")["counts"]["unconnected"]
    call(app, "pcb_delete", uuids=[t["uuid"] for t in tracks])
    out = call(app, "pcb_autoroute", passes=5)
    assert out["undo_steps"] == 1 and out["tracks"] > 0
    assert out["replaced_items"] > 0 and out["drc"]["unconnected"] <= before
    again = call(app, "pcb_items", types=["track"], net="/CLOCK-RB6")["items"]
    assert again and all(t["layer"] in ("F.Cu", "B.Cu") for t in again)
    call(app, "pcb_undo", steps=2)
    assert len(call(app, "pcb_items", types=["track", "via"], net="/CLOCK-RB6")["items"]) \
        == len(tracks)


def test_update_from_schematic(app, pcbnew):
    board = pcbnew[1]
    sch = str(board.with_suffix(".kicad_sch"))
    first = call(app, "pcb_update_from_schematic", dry_run=True)
    assert first["added"] == [] and first["updated"] == [] and "extra" not in first
    r3 = fp(app, "R3")
    call(app, "sch_set_fields", schematic=sch, refs=["R2"], fields={"Value": "22k"})
    call(app, "sch_set_fields", schematic=sch, refs=["R3"],
         fields={"Footprint": "Resistor_SMD:R_0805_2012Metric"})
    c = call(app, "sch_place_symbol", schematic=sch, lib_id="Device:C", value="1u",
             footprint="Capacitor_SMD:C_0603_1608Metric", fields={"MPN": "CL10A105KB8NNNC"})
    new = c["ref"]
    call(app, "sch_connect", schematic=sch, pins=[f"{new}.1"], net="GND", kind="global")
    call(app, "sch_connect", schematic=sch, pins=[f"{new}.2", "R2.1"], net="VPP_ON")
    call(app, "sch_delete", schematic=sch, refs=["R4"])

    plan = call(app, "pcb_update_from_schematic", dry_run=True)
    assert [a["ref"] for a in plan["added"]] == [new]
    assert plan["replaced"] == [{"ref": "R3", "from": r3_fpid(app, board),
                                 "to": "Resistor_SMD:R_0805_2012Metric"}]
    assert [e["ref"] for e in plan["extra"]] == ["R4"]
    r2 = next(u for u in plan["updated"] if u["ref"] == "R2")
    assert r2["changes"] == {"value": {"from": "10K", "to": "22k"}}

    out = call(app, "pcb_update_from_schematic", delete_extra=True)
    assert out["changed"] and out["deleted"] == ["R4"] and out["parity_issues"] == 0
    assert out["undo_steps"] == 1
    items = {f["ref"]: f for f in call(app, "pcb_items", types=["footprint"])["items"]}
    assert "R4" not in items and items["R2"]["value"] == "22k"
    assert items["R3"]["at"] == r3["at"] and items["R3"]["rotation"] == r3["rotation"]
    assert items[new]["value"] == "1u"
    got = call(app, "pcb_get_footprint", ref=new)
    assert {p["number"]: p["net"] for p in got["pads"]} == {"1": "GND", "2": "/VPP_ON"}
    assert got["fields"]["MPN"] == "CL10A105KB8NNNC"
    assert call(app, "pcb_update_from_schematic", dry_run=True)["updated"] == []

    call(app, "pcb_undo")
    assert "R4" in {f["ref"] for f in call(app, "pcb_items", types=["footprint"])["items"]}


def _ref_text(app, ref):
    from kicad_mcp.services import live
    src = live.require_live(app, None)
    with app.ipc.mapped():
        t = live.footprints(src.board, [ref])[ref].proto.reference_field.text
    return (t.text.position.x_nm, t.text.position.y_nm,
            round(t.text.attributes.angle.value_degrees, 3), t.layer)


def _pads(app, ref):
    return {p["number"]: p["net"] for p in call(app, "pcb_get_footprint", ref=ref)["pads"]}


def test_update_footprint_from_lib(app):
    plan = call(app, "pcb_update_footprint_from_lib", dry_run=True)
    assert plan["updated"] == [] and not plan["changed"]

    r18 = call(app, "pcb_get_footprint", ref="R18")
    text, nets = _ref_text(app, "R18"), _pads(app, "R18")
    new = "Resistor_THT:R_Axial_DIN0207_L6.3mm_D2.5mm_P7.62mm_Horizontal"
    out = call(app, "pcb_update_footprint_from_lib", refs=["R18"], footprint=new)
    assert out["updated"] == [{"ref": "R18", "from": r18["footprint"], "to": new}]
    assert out["undo_steps"] == 1 and "still_differ" not in out and "pads_gone" not in out
    got = call(app, "pcb_get_footprint", ref="R18")
    assert got["footprint"] == new and got["at"] == r18["at"]
    assert _pads(app, "R18") == nets and _ref_text(app, "R18") == text

    # Bottom side: flipped back after the rebuild, text where it was, matching the library.
    steps = out["undo_steps"]
    steps += call(app, "pcb_move", refs=["C1"], side="bottom", rotation=30)["undo_steps"]
    c1 = call(app, "pcb_get_footprint", ref="C1")
    text, nets = _ref_text(app, "C1"), _pads(app, "C1")
    out = call(app, "pcb_update_footprint_from_lib", refs=["C1"], footprint=c1["footprint"])
    steps += out["undo_steps"]
    assert "still_differ" not in out and "problems" not in out
    got = call(app, "pcb_get_footprint", ref="C1")
    assert (got["at"], got["rotation"], got["side"]) == (c1["at"], 30, "bottom")
    assert _pads(app, "C1") == nets and _ref_text(app, "C1") == text
    plan = call(app, "pcb_update_footprint_from_lib", refs=["C1", "R18"], dry_run=True)
    assert plan["up_to_date"] == ["C1", "R18"] and plan["updated"] == []
    with pytest.raises(Exception, match="needs refs"):
        call(app, "pcb_update_footprint_from_lib", footprint=new)
    call(app, "pcb_undo", steps=steps)
    assert call(app, "pcb_get_footprint", ref="R18")["footprint"] == r18["footprint"]


def test_update_footprint_after_library_edit(app, pcbnew):
    proj = pcbnew[1].parent
    pro = str(pcbnew[1].with_suffix(".kicad_pro"))
    call(app, "lib_create", kind="fp", path=str(proj / "Mine.pretty"), project=pro)
    call(app, "fp_copy", source="Resistor_SMD:R_0603_1608Metric", lib="Mine", project=pro)
    steps = 0
    for ref, side in (("R200", "top"), ("R201", "bottom")):
        steps += call(app, "pcb_add_footprint", footprint="Mine:R_0603_1608Metric", ref=ref,
                      at=[220, 40 + len(ref)], rotation=90, side=side,
                      nets={"1": "GND", "2": "VCC"})["undo_steps"]
    assert call(app, "pcb_update_footprint_from_lib", dry_run=True)["updated"] == []
    text = {r: _ref_text(app, r) for r in ("R200", "R201")}

    call(app, "fp_edit_pads", lib_id="Mine:R_0603_1608Metric", project=pro,
         set=[{"number": "1", "size": [1.0, 1.1]}, {"number": "2", "size": [1.0, 1.1]}])
    plan = call(app, "pcb_update_footprint_from_lib", dry_run=True)
    assert [u["ref"] for u in plan["updated"]] == ["R200", "R201"]
    out = call(app, "pcb_update_footprint_from_lib")
    steps += out["undo_steps"]
    assert "still_differ" not in out and "problems" not in out
    for r in ("R200", "R201"):
        got = call(app, "pcb_get_footprint", ref=r)
        assert {p["number"]: p["net"] for p in got["pads"]} == {"1": "GND", "2": "VCC"}
        assert all(p["size"] == [1.0, 1.1] for p in got["pads"])
        assert _ref_text(app, r) == text[r]
    assert call(app, "pcb_update_footprint_from_lib", dry_run=True)["updated"] == []
    call(app, "pcb_undo", steps=steps)


def r3_fpid(app, board):
    return call(app, "pcb_get_footprint", ref="R3")["footprint"]


@pytest.mark.skipif(not (shutil.which("xwininfo") and shutil.which("import")),
                    reason="needs xwininfo and ImageMagick")
def test_window_screenshot(app, pcbnew, monkeypatch):
    # Only the Xvfb display: no compositor, and a session bus that is not there.
    for var in ("WAYLAND_DISPLAY", "XDG_CURRENT_DESKTOP", "XDG_SESSION_TYPE",
                "HYPRLAND_INSTANCE_SIGNATURE", "SWAYSOCK"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("DISPLAY", pcbnew[2])
    monkeypatch.setenv("DBUS_SESSION_BUS_ADDRESS", "unix:path=/nonexistent")
    result = asyncio.run(app.mcp.call_tool("screenshot", {"mode": "window", "width": 800}))
    image, meta = result.content[0], json.loads(result.content[1].text)
    assert image.type == "image"
    assert meta["backend"] == "x11" and "PCB Editor" in meta["window"]
    assert 0 < meta["width_px"] <= 800

    monkeypatch.setenv("DISPLAY", ":9999")  # nothing there: falls back to a rendered view
    result = asyncio.run(app.mcp.call_tool("screenshot", {"mode": "window"}))
    meta = json.loads(result.content[1].text)
    assert meta["mode"] == "view" and "x11" in meta["window_unavailable"]
