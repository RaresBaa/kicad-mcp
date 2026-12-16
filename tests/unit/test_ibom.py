import json

import pytest

from kicad_mcp import errors
from kicad_mcp.services import ibom


def test_board_fields_and_part_numbers():
    text = '(footprint "R" (property "Reference" "R1") (property "LCSC" "C1") ' \
           '(property "MPN" "RC0603") (property "Say \\"hi\\"" "x"))'
    names = ibom.board_fields(text)
    assert {"Reference", "LCSC", "MPN", 'Say \\"hi\\"'} == names
    assert ibom.part_number_fields(names) == ["MPN", "LCSC"]
    assert ibom.part_number_fields({"Value"}) == []


def test_summary(tmp_path):
    data = {"footprints": [{"ref": "R1"}, {"ref": "R2"}, {"ref": "H1"}, {"ref": "R10"},
                           {"ref": "C1"}],
            "bom": {"both": [[["R1", 0], ["R2", 1]], [["C1", 4]]],
                    "F": [[["R1", 0], ["R2", 1]]], "B": [[["C1", 4]]], "skipped": [3, 2]},
            "nets": ["", "GND", "VCC"], "metadata": {"title": "T"}, "ibom_version": "v2"}
    page = tmp_path / "x.html"
    page.write_text("<script>var pcbdata = " + json.dumps(data) + "\nvar config = {};</script>")
    s = ibom.summary(page)
    assert (s["bom_lines"], s["parts"], s["top"], s["bottom"]) == (2, 3, 2, 1)
    assert s["left_out"] == ["H1", "R10"] and s["nets"] == 2 and s["title"] == "T"
    page.write_text('var pcbdata = JSON.parse(LZString.decompressFromBase64("x"))')
    with pytest.raises(errors.KicadError):
        ibom.summary(page)


def test_missing_ibom(monkeypatch, tmp_path):
    monkeypatch.delenv("KICAD_MCP_IBOM", raising=False)
    monkeypatch.setattr(ibom.shutil, "which", lambda _n: None)
    monkeypatch.setattr(ibom, "_plugin_dirs", lambda: [tmp_path / "none.py"])
    with pytest.raises(errors.KicadError) as e:
        ibom.command()
    assert e.value.code == errors.CLI_MISSING
    monkeypatch.setenv("KICAD_MCP_IBOM", "/opt/ibom/run")
    assert ibom.command() == (["/opt/ibom/run"], {})
