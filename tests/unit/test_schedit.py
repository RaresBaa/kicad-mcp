import itertools
import math

import pytest

from kicad_mcp import errors
from kicad_mcp.backends import sexpr
from kicad_mcp.services.schedit import (SchematicEdit, dir_to_lib, dir_to_sheet, on_segment,
                                        step, to_lib, to_sheet)

LIB_R = """		(symbol "Device:R"
			(property "Reference" "R"
				(at 2.032 0 90)
				(effects
					(font
						(size 1.27 1.27)
					)
				)
			)
			(property "Value" "R"
				(at 0 0 90)
				(effects
					(font
						(size 1.27 1.27)
					)
				)
			)
			(symbol "R_1_1"
				(pin passive line
					(at 0 3.81 270)
					(length 1.27)
					(name "~")
					(number "1")
				)
				(pin passive line
					(at 0 -3.81 90)
					(length 1.27)
					(name "~")
					(number "2")
				)
			)
		)
"""

SCH = """(kicad_sch
	(version 20260101)
	(generator "eeschema")
	(generator_version "10.0")
	(uuid "11111111-1111-1111-1111-111111111111")
	(paper "A4")
	(lib_symbols
LIB
	)
	(wire
		(pts
			(xy 50 50) (xy 60 50)
		)
		(stroke
			(width 0)
			(type default)
		)
		(uuid "22222222-2222-2222-2222-222222222222")
	)
	(sheet_instances
		(path "/"
			(page "1")
		)
	)
	(embedded_fonts no)
)
""".replace("LIB\n", LIB_R)


@pytest.fixture
def sch(tmp_path):
    f = tmp_path / "t.kicad_sch"
    f.write_text(SCH)
    return f


def test_transform_round_trip():
    for rot, mirror in itertools.product((0, 90, 180, 270), (None, "x", "y")):
        at = [10, 20, rot]
        x, y = to_sheet(at, mirror, 1.5, -2.5)
        back = to_lib(at, mirror, x, y)
        assert back == pytest.approx((1.5, -2.5), abs=1e-6)
        for a in (0, 90, 180, 270):
            d = dir_to_sheet(at, mirror, a)
            assert dir_to_lib(at, mirror, d) == a
            # a direction maps like the difference of two points
            p0 = to_sheet(at, mirror, 0, 0)
            p1 = to_sheet(at, mirror, math.cos(math.radians(a)), math.sin(math.radians(a)))
            assert step(*p0, d, 1) == pytest.approx(p1, abs=1e-4)


def test_library_y_is_up():
    # a pin 3.81 above the anchor of an unrotated part is 3.81 above it on the sheet
    assert to_sheet([100, 100, 0], None, 0, 3.81) == (100, 96.19)
    assert to_sheet([100, 100, 90], None, 0, 3.81) == (96.19, 100)
    assert to_sheet([100, 100, 0], "x", 0, 3.81) == (100, 103.81)


def test_on_segment():
    assert on_segment((5, 0), (0, 0), (10, 0))
    assert not on_segment((0, 0), (0, 0), (10, 0))
    assert not on_segment((5, 1), (0, 0), (10, 0))
    assert on_segment((5, 5), (0, 0), (10, 10))


def test_copy_reindents():
    doc = sexpr.parse(SCH)
    sym = doc.root.find("lib_symbols").find("symbol")
    c = sexpr.copy(sym)
    text = c.to_str()
    assert text.startswith('(symbol "Device:R"\n\t(property')
    assert text.endswith("\n)")
    assert sexpr.parse_one(text).to_str() == text


def test_wire_end_on_a_wire_splits_it_with_a_junction(sch):
    ed = SchematicEdit(sch)
    sh = ed.sheet(None)
    ed.add_wire(sh, (55, 50), (55, 60))
    wires = sorted((a, b) for _, a, b in ed.wires(sh.root))
    assert wires == [((50, 50), (55, 50)), ((55, 50), (55, 60)), ((55, 50), (60, 50))]
    assert [j.find("at").nums() for j in sh.root.lists("junction")] == [[55, 50]]
    # a wire across an existing end is split there instead
    ed.add_wire(sh, (60, 40), (60, 60))
    ends = sorted((a, b) for _, a, b in ed.wires(sh.root) if a[0] == 60 == b[0])
    assert ends == [((60, 40), (60, 50)), ((60, 50), (60, 60))]
    ed.save()
    text = sch.read_text()
    assert sexpr.parse(text).to_str() == text
    assert text.index("(junction") < text.index("(wire") < text.index("(sheet_instances")


def test_place_connect_and_move_keeps_stubs(sch):
    ed = SchematicEdit(sch)
    sh = ed.sheet(None)
    node, ref = ed.place_symbol(sh, "Device:R", [101.6, 101.6], 0, None, 1, None, {"MPN": "X"})
    assert ref == "R1"
    _, _, p1 = ed.pin("R1.1")
    assert (p1.x, p1.y, p1.out) == (101.6, 97.79, 90)
    uid, end = ed.label_pin(sh, p1, "label", "A", 2.54)
    assert end == (101.6, 95.25)
    ed.transform_symbol(sh, node, [121.92, 101.6], None, False)
    lab = next(sh.root.lists("label"))
    assert lab.find("at").nums()[:2] == [121.92, 95.25]
    ed.transform_symbol(sh, node, None, 90, False)
    _, _, p1 = ed.pin("R1.1")
    lab = next(sh.root.lists("label"))
    assert p1.out == 180 and lab.find("at").nums() == [p1.x - 2.54, p1.y, 180]
    assert lab.find("effects").find("justify").values()[0] == "right"
    assert len(list(sh.root.lists("wire"))) == 2  # the old stub went, a new one came
    ed.save()


def test_refuses_locked_file(sch):
    sch.with_name("~t.kicad_sch.lck").write_text("{}")
    with pytest.raises(errors.KicadError) as e:
        SchematicEdit(sch)
    assert e.value.code == errors.FILE_OPEN_IN_EDITOR
