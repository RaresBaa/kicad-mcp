import pytest

from kicad_mcp.errors import KicadError
from kicad_mcp.model.board_file import BoardFile
from kicad_mcp.services.boardedit import BoardEdit, anchor, is_locked

BOARD = '''(kicad_pcb
\t(version 20241229)
\t(generator "pcbnew")
\t(footprint "R:R"
\t\t(layer "F.Cu")
\t\t(uuid "fp-1")
\t\t(at 10 20 90)
\t\t(property "Reference" "R1"
\t\t\t(at 0 -1.5 90)
\t\t\t(layer "F.SilkS")
\t\t)
\t\t(pad "1" smd rect
\t\t\t(at -1 0 90)
\t\t\t(size 1 1)
\t\t\t(layers "F.Cu")
\t\t)
\t\t(pad "2" smd rect
\t\t\t(at 1 0 180)
\t\t\t(size 1 1)
\t\t\t(layers "F.Cu")
\t\t)
\t\t(zone
\t\t\t(polygon
\t\t\t\t(pts
\t\t\t\t\t(xy 9 19) (xy 11 19) (xy 11 21)
\t\t\t\t)
\t\t\t)
\t\t)
\t)
\t(segment
\t\t(start 0 0)
\t\t(end 1 1)
\t\t(uuid "seg-1")
\t)
)
'''


@pytest.fixture
def board(tmp_path):
    p = tmp_path / "b.kicad_pcb"
    p.write_text(BOARD)
    return p


def pads(path):
    return {p.number: p.at for p in BoardFile.load(path).footprint("R1").pads}


def test_rotation_keeps_pads_and_zones_in_place_relative_to_the_part(board):
    before = pads(board)
    ed = BoardEdit(board)
    fp = ed.footprints(["R1"])["R1"]
    ed.place(fp, [20, 20], 0)
    ed.save()
    text = board.read_text()
    assert "(at 20 20 0)" in text
    assert '(pad "1" smd rect\n\t\t\t(at -1 0 0)' in text
    assert '(pad "2" smd rect\n\t\t\t(at 1 0 90)' in text
    assert "(at 0 -1.5 0)" in text  # the reference text turns with the part
    assert "(xy 21 19) (xy 21 21) (xy 19 21)" in text  # footprint zones are absolute
    after = pads(board)
    # pad 1 sat 1 mm below the anchor at 90°; at 0° it is 1 mm left of it
    assert before["1"] == [10, 21] and after["1"] == [19, 20]
    assert anchor(BoardEdit(board).footprints(["R1"])["R1"]) == (20, 20, 0)


def test_untouched_text_is_unchanged(board):
    ed = BoardEdit(board)
    ed.place(ed.footprints(["R1"])["R1"], [10, 20], None)
    ed.save()
    assert board.read_text() == BOARD


def test_lock_unlock_and_delete(board):
    ed = BoardEdit(board)
    fp = ed.footprints(["R1"])["R1"]
    seg = ed.items_by_uuid(["seg-1"])[0]
    ed.set_locked(fp, True)
    ed.set_locked(seg, True)
    ed.save()
    text = board.read_text()
    assert '\t\t(locked yes)\n\t\t(layer "F.Cu")' in text
    ed = BoardEdit(board)
    assert is_locked(ed.footprints(["R1"])["R1"]) and is_locked(ed.items_by_uuid(["seg-1"])[0])
    ed.set_locked(ed.footprints(["R1"])["R1"], False)
    ed.set_locked(ed.items_by_uuid(["seg-1"])[0], False)
    ed.save()
    assert board.read_text() == BOARD
    ed = BoardEdit(board)
    ed.delete(ed.items_by_uuid(["seg-1"])[0])
    ed.save()
    assert "segment" not in board.read_text() and "R1" in board.read_text()
    with pytest.raises(KicadError, match="no footprint R9"):
        BoardEdit(board).footprints(["R9"])


def test_refuses_a_locked_file(board):
    (board.parent / f"~{board.name}.lck").write_text("{}")
    with pytest.raises(KicadError) as e:
        BoardEdit(board)
    assert e.value.code == "file_open_in_editor"
