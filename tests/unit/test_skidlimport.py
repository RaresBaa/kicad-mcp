from kicad_mcp.services import skidlimport as sk


def circuit():
    return {
        "parts": [{"ref": r, "pins": [{"num": "1"}, {"num": "2"}]} for r in ("R1", "R2", "C1")]
        + [{"ref": "U1", "pins": [{"num": str(i)} for i in range(1, 9)]}],
        "nets": [
            {"name": "GND", "pins": [["R1", "2"], ["R2", "2"], ["C1", "2"], ["U1", "4"]]},
            {"name": "N$1", "pins": [["U1", "1"], ["R1", "1"]]},
            {"name": "N$2", "pins": [["R2", "1"], ["C1", "1"]]},
        ],
        "nc": [],
    }


def test_order_follows_small_nets():
    # GND is ignored as a link when it is big; then U1-R1 and R2-C1 are two groups.
    order = sk.order(circuit(), big=4)
    assert order[:2] == ["U1", "R1"] and set(order[2:]) == {"R2", "C1"}


def test_auto_nets_renamed_only_on_clash():
    data = circuit()
    renamed = sk.rename_auto_nets(data, {"GND", "/N$1", "VIN"})
    assert renamed == {"N$1": "N$3"}
    assert [n["name"] for n in data["nets"]] == ["GND", "N$3", "N$2"]
    assert sk.rename_auto_nets(circuit(), {"N$7"}) == {}


def test_lib_id_uses_table_nickname(tmp_path):
    lib = tmp_path / "my_parts.kicad_sym"
    part = {"name": "OPA1", "lib_path": str(lib)}
    assert sk.lib_id_of(part, {str(lib.resolve()): "Mine"}) == "Mine:OPA1"
    assert sk.lib_id_of(part, {}) == "my_parts:OPA1"
    assert sk.lib_id_of({"name": "X", "lib_path": None}, {}) is None


def test_output_drops_startup_noise():
    text = ("WARNING: KICAD6_SYMBOL_DIR environment variable is missing, so …\n"
            "WARNING: fp-lib-table file was not found. Component footprints …\n"
            "\nhello\nWARNING: Merging two named nets\n")
    assert sk.output_lines(text) == ["hello", "WARNING: Merging two named nets"]


def test_paper_grows():
    assert sk._bigger("A4") == "A3" and sk._bigger("A0") is None
    assert sk._bigger("USLetter") == "A4" and sk._bigger("B") == "A3"
