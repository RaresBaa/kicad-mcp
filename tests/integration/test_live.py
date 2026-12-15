"""Live PCB tools against a headless pcbnew (Xvfb) with the IPC API enabled.

pcbnew gets its own config folder (API on) and TMPDIR (its socket), so a KiCad the
user is running is never touched.
"""

import asyncio
import json
import os
import shutil
import subprocess
import time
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
    cfg = root / "cfg" / "10.0"
    cfg.mkdir(parents=True)
    (cfg / "kicad_common.json").write_text(json.dumps(
        {"api": {"enable_server": True},
         "do_not_show_again": {"data_collection_prompt": True, "update_check_prompt": True}}))
    # Without both prompts answered and the library tables, KiCad opens its setup wizard.
    from kicad_mcp import paths
    template = paths.path_vars(None).get(f"KICAD{paths.KICAD_MAJOR}_TEMPLATE_DIR")
    for table in ("sym-lib-table", "fp-lib-table", "design-block-lib-table"):
        src = Path(template or "") / table
        name = table.split("-lib")[0].replace("-", "_")
        (cfg / table).write_text(src.read_text() if src.is_file() else
                                 f"({name}_lib_table\n  (version 7)\n)\n")
    tmp = root / "tmp"
    tmp.mkdir()
    env = {**os.environ, "KICAD_CONFIG_HOME": str(root / "cfg"), "TMPDIR": str(tmp),
           "GDK_BACKEND": "x11"}  # on Wayland, stay inside Xvfb instead of the user's desktop
    env.pop("WAYLAND_DISPLAY", None)
    board = proj / "pic_programmer.kicad_pcb"
    display = root / "display"
    proc = subprocess.Popen(["xvfb-run", "-a", "-s", "-screen 0 1600x1000x24", "sh", "-c",
                             'echo "$DISPLAY" > "$0"; exec pcbnew "$1"', str(display), str(board)],
                            env=env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            start_new_session=True)
    sock = tmp / "kicad" / "api.sock"
    try:
        from kipy import KiCad
        deadline = time.monotonic() + 90
        while time.monotonic() < deadline:
            if sock.exists():
                try:
                    KiCad(socket_path=f"ipc://{sock}", client_name="t", timeout_ms=3000).get_board()
                    break
                except Exception:  # noqa: BLE001 - still starting
                    pass
            time.sleep(0.5)
        else:
            pytest.skip("headless pcbnew did not start")
        yield f"ipc://{sock}", board, display.read_text().strip()
    finally:
        os.killpg(proc.pid, 15)
        proc.wait(10)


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
