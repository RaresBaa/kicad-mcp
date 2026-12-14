import pytest

from kicad_mcp.backends.sexpr import Sym, build, fmt_num, parse, parse_one, quote

SAMPLE = '''(kicad_sch
\t(version 20250114)
\t(generator "eeschema")
\t(symbol
\t\t(lib_id "Device:R")
\t\t(at 10.16 20.32 0)
\t\t(property "Reference" "R1"
\t\t\t(at 0 0 0)
\t\t)
\t\t(property "Value" "10k \\"x\\""
\t\t\t(at 0 0 0)
\t\t)
\t)
)
'''


def test_round_trip_is_byte_identical():
    assert parse(SAMPLE).to_str() == SAMPLE


def test_reading():
    root = parse(SAMPLE).root
    sym = root.find("symbol")
    assert root.head == "kicad_sch"
    assert sym.get("lib_id") == "Device:R"
    assert sym.find("at").nums() == [10.16, 20.32, 0]
    props = {p.value(0): p.value(1) for p in sym.lists("property")}
    assert props == {"Reference": "R1", "Value": '10k "x"'}


def test_edit_only_touches_changed_atoms():
    doc = parse(SAMPLE)
    at = doc.root.find("symbol").find("at")
    at.atoms()[0].set(12.7)
    out = doc.to_str()
    assert out == SAMPLE.replace("(at 10.16 20.32 0)", "(at 12.7 20.32 0)")


def test_append_uses_sibling_indentation():
    doc = parse(SAMPLE)
    sym = doc.root.find("symbol")
    sym.append(build(["property", "MPN", "RC0603", ["at", 1, 2, 0]]))
    out = doc.to_str()
    assert '\t\t(property "MPN" "RC0603"\n\t\t\t(at 1 2 0)\n\t\t)\n\t)' in out
    assert parse(out).root.find("symbol").lists("property").__next__().value(1) == "R1"


def test_set_creates_or_updates():
    node = parse_one("(pad (at 1 2) (size 1 1))")
    node.set("size", 0.5, 0.6)
    node.set("drill", 0.3)
    assert node.to_str() == "(pad (at 1 2) (size 0.5 0.6) (drill 0.3))"


def test_build_formats_like_kicad():
    assert build(["at", 10.5, 20, 0]).to_str() == "(at 10.5 20 0)"
    assert build(["hide", Sym("yes")]).to_str() == "(hide yes)"
    assert build(["name", "a b"]).to_str() == '(name "a b")'


def test_fmt_num():
    assert fmt_num(1.0) == "1"
    assert fmt_num(0.1 + 0.2) == "0.3"
    assert fmt_num(-0.0000001) == "0"
    assert fmt_num(1.2345678) == "1.234568"


def test_quote_escapes():
    assert quote('a"b\\c\nd') == '"a\\"b\\\\c\\nd"'


def test_stray_text_after_root_is_kept():
    # A demo footprint shipped with KiCad 10 has junk after its root list; KiCad
    # ignores it, and so must we, without losing it.
    text = "(footprint \"x\" (layer F.Cu))filter 0.9)\n(pad 1)\n)\n"
    doc = parse(text)
    assert doc.root.head == "footprint"
    assert doc.to_str() == text


@pytest.mark.parametrize("bad", ["(a (b)", "(a \"unterminated)"])
def test_errors(bad):
    from kicad_mcp.backends.sexpr import SexprError
    with pytest.raises(SexprError):
        parse(bad)
