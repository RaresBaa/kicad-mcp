from kicad_mcp.backends import sexpr
from kicad_mcp.model.netlist import Component, Net, Netlist, Node
from kicad_mcp.services import pcbsync


def comp(ref, fp="Lib:R", value="10k", uuid=None, **kw):
    u = uuid or f"u-{ref}"
    return Component(ref=ref, value=value, footprint=fp, lib="Device", part="R",
                     fields={"Datasheet": "~", **kw.pop("fields", {})}, sheet="/",
                     dnp=kw.pop("dnp", False), exclude_from_board=kw.pop("board", False),
                     path=[u], unit_uuids=[u], symbol_fields=kw.pop("own", {}))


def have(ref, fp="Lib:R", value="10k", uuid=None, pads=(("1", "A"), ("2", "B")), **kw):
    return pcbsync.Have(uuid="x", ref=ref, fpid=fp, value=value, datasheet="", description="",
                        path=[uuid or f"u-{ref}"] if uuid != "" else [], dnp=False,
                        exclude_bom=False, board_only=kw.get("board_only", False),
                        locked=kw.get("locked", False), pads=list(pads),
                        fields=kw.get("fields", {}))


def netlist(*comps, nets=None):
    nets = nets or {"A": [("R1", "1")], "B": [("R1", "2")]}
    return Netlist({c.ref: c for c in comps},
                   {n: Net("1", n, [Node(r, p, "", "") for r, p in nodes])
                    for n, nodes in nets.items()})


def test_in_sync_is_empty():
    p = pcbsync.plan(netlist(comp("R1")), [have("R1")])
    assert p.empty and not p.problems and not p.relinked


def test_add_update_replace_extra():
    nl = netlist(comp("R1", value="22k"), comp("R2", fp="Lib:R_big"), comp("R3"),
                 nets={"A": [("R1", "1")], "C": [("R1", "2")]})
    board = [have("R1"), have("R2", pads=()), have("R9", uuid="gone"),
             have("H1", uuid="", board_only=True)]
    p = pcbsync.plan(nl, board)
    assert [c.ref for c in p.add] == ["R3"]
    assert [(h.ref, c.footprint) for h, c in p.replace] == [("R2", "Lib:R_big")]
    (u,) = p.update
    assert u.changes == {"value": ["10k", "22k"]} and u.pad_nets == {"2": "C"}
    assert [h.ref for h in p.extra] == ["R9"]


def test_matching_by_symbol_then_reference():
    # Renumbered in the schematic: the same symbol, so the board reference follows.
    p = pcbsync.plan(netlist(comp("R5", uuid="u-R1")), [have("R1")])
    (u,) = p.update
    assert u.changes == {"ref": ["R1", "R5"]}
    # No symbol link on the board: matched by reference and linked.
    p = pcbsync.plan(netlist(comp("R1")), [have("R1", uuid="")])
    assert p.relinked == ["R1"] and p.update[0].changes == {"path": [[], ["u-R1"]]}
    assert pcbsync.describe(p)["updated"] == [{"ref": "R1", "relinked": True}]


def test_locked_missing_footprint_and_board_exclusion():
    nl = netlist(comp("R1", fp="Lib:Other"), comp("R2", fp=""), comp("R3", board=True))
    p = pcbsync.plan(nl, [have("R1", locked=True)])
    assert not p.replace and not p.add
    assert any("locked" in x for x in p.problems)
    assert any("R2 has no footprint" in x for x in p.problems)


def test_pins_without_pads_and_fields():
    nl = netlist(comp("R1", own={"MPN": "X1", "ki_keywords": "r", "Datasheet": "~"}),
                 nets={"A": [("R1", "1")], "B": [("R1", "3")]})
    p = pcbsync.plan(nl, [have("R1", pads=(("1", "A"), ("2", "")))])
    assert any("no pad 3" in x for x in p.problems)
    assert p.fields == [{"ref": "R1", "fields": {"MPN": [None, "X1"]}}]


def test_extent_and_shelf():
    root = sexpr.parse('(footprint "x" (fp_line (start -2 -1) (end 2 -1) (layer "F.CrtYd"))'
                       '(fp_line (start 2 1) (end -2 1) (layer "F.CrtYd"))'
                       '(fp_line (start -9 0) (end 9 0) (layer "F.SilkS"))'
                       '(pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu")))').root
    assert pcbsync.extent(root) == (-2, -1, 2, 1)
    no_court = sexpr.parse('(footprint "y" (pad "1" thru_hole circle (at 1 0) (size 2 2)'
                           ' (drill 1) (layers "*.Cu")))').root
    assert pcbsync.extent(no_court) == (0, -1, 2, 1)
    spots = pcbsync.shelf([(-2, -1, 2, 1)] * 3, (0, 0), width=9)
    assert spots == [(2, 1), (7, 1), (2, 4)]
