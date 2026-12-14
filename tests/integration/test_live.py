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
        {"api": {"enable_server": True}, "do_not_show_again": {"data_collection_prompt": True}}))
    tmp = root / "tmp"
    tmp.mkdir()
    env = {**os.environ, "KICAD_CONFIG_HOME": str(root / "cfg"), "TMPDIR": str(tmp)}
    board = proj / "pic_programmer.kicad_pcb"
    proc = subprocess.Popen(["xvfb-run", "-a", "pcbnew", str(board)], env=env,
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
        yield f"ipc://{sock}", board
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


def test_save_writes_the_file(app, pcbnew):
    board = pcbnew[1]
    call(app, "pcb_move", refs=["R5"], to=[33.3, 44.4])
    call(app, "pcb_save")
    assert "33.3 44.4" in board.read_text()
