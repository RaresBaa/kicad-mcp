"""Calculators against published values and exact solutions."""

import math

import pytest

from kicad_mcp import errors
from kicad_mcp.calc import circuits, eseries, impedance as im, spacing, tables, trace, via


def close(a, b, rel=0.01):
    return math.isclose(a, b, rel_tol=rel)


def test_ipc2221_one_amp_one_ounce():
    # 1 A, 10 °C, 1 oz external: 0.30 mm (KiCad's calculator agrees)
    assert close(trace.trace_width(1, 10, standard="ipc2221")["width_mm"], 0.302)


def test_ipc2152_fit_reference_point():
    # the fit's own check: 10 A, ΔT 20 °C -> 513 mil² (chart: 500)
    assert close(trace.area_for_current(10, 20, "ipc2152", "external"), 513.1, 0.001)


def test_trace_current_inverts_width():
    for std in ("ipc2152", "ipc2221"):
        w = trace.trace_width(3, 20, standard=std)["width_mm"]
        assert close(trace.trace_current(w, 20, standard=std)["current_a"], 3, 0.002)


def test_trace_resistance():
    # 1 mm x 35 µm x 100 mm at 20 °C: 1.72e-8·0.1/(1e-3·35e-6) = 49.1 mΩ
    r = trace.trace_resistance(1, 100, 35, temp_c=20)["resistance_ohm"]
    assert close(r, 0.04914)


def test_range_warning():
    assert trace.trace_width(40, 10, standard="ipc2221")["warnings"]


def test_microstrip_pozar():
    # Pozar ex. 3.7: εr 2.2, W/d 3.081 -> 50 Ω, εeff 1.87
    z, eeff = im.microstrip(3.081, 1, 2.2)
    assert close(z, 50) and close(eeff, 1.87)


def test_stripline_wheeler_matches_cohn():
    for wb in (0.1, 0.5, 1, 2):
        assert close(im.stripline(wb, 1, 1)[0], im.stripline_cohn(wb, 1, 1), 0.005)


def test_asym_stripline_reduces_to_symmetric():
    assert close(im.asym_stripline(0.2, 0.3, 0.3, 4, 0.035)[0],
                 im.stripline(0.2, 0.635, 4, 0.035)[0], 1e-9)


def test_cpw_air_square():
    # k0 = 1/√2 in air: K(k)=K(k'), Z = 30π
    z, eeff = im.cpw(1, (math.sqrt(2) - 1) / 2, 1e3, 1.0)
    assert close(z, 30 * math.pi, 1e-6) and close(eeff, 1, 1e-9)


def test_coax_rg58():
    assert close(im.coax(0.81, 2.95, 2.25)[0], 51.7, 0.005)


def test_width_solve_hits_target():
    out = im.impedance("microstrip", {"h": 1.6, "er": 4.4, "t": 0.035, "target": 50})
    assert close(out["z0_ohm"], 50, 1e-3) and 2.9 < out["w_mm"] < 3.1
    out = im.impedance("diff_stripline", {"h1": 0.2, "s": 0.2, "er": 4.2, "target": 90})
    assert close(out["zdiff_ohm"], 90, 1e-3)


def test_impedance_missing_geometry():
    with pytest.raises(errors.KicadError) as e:
        im.impedance("stripline", {"w": 0.2})
    assert e.value.code == errors.INVALID_ARGUMENT


def test_geometry_from_stackup():
    stack = [{"name": "F.Mask", "type": "Top Solder Mask"},
             {"name": "F.Cu", "type": "copper", "thickness_mm": 0.035},
             {"name": "dielectric 1", "type": "prepreg", "thickness_mm": 0.2, "epsilon_r": 4.0},
             {"name": "In1.Cu", "type": "copper", "thickness_mm": 0.035},
             {"name": "dielectric 2", "type": "core", "thickness_mm": 1.0, "epsilon_r": 4.6},
             {"name": "B.Cu", "type": "copper", "thickness_mm": 0.035}]
    assert im.geometry_from_stackup(stack, "F.Cu") == {
        "kind": "microstrip", "h": 0.2, "er": 4.0, "t": 0.035}
    g = im.geometry_from_stackup(stack, "In1.Cu")
    assert g["kind"] == "stripline" and g["h1"] == 0.2 and g["h2"] == 1.0
    assert close(g["er"], 4.5)


def test_clearance():
    assert spacing.clearance(48, "B2")["spacing"]["B2"]["clearance_mm"] == 0.6
    assert spacing.clearance(600, "B1")["spacing"]["B1"]["clearance_mm"] == 0.5
    assert len(spacing.clearance(12)["spacing"]) == 7


def test_eseries():
    assert len(eseries.E192) == 192 and 9.2 in eseries.E192
    assert eseries.SERIES["E96"][-4:] == (9.09, 9.31, 9.53, 9.76)
    assert eseries.nearest(4800)["nearest"] == 4700
    assert eseries.nearest(0.00012, "E12")["nearest"] == pytest.approx(0.00012)


def test_colour_code_roundtrip():
    assert eseries.colour_bands(4700)["bands"] == ["yellow", "violet", "red", "gold"]
    assert eseries.colour_bands(10.2e3)["bands"] == ["brown", "black", "red", "red", "brown"]
    assert eseries.decode_bands(["brown", "black", "red", "red", "brown"])["value_ohm"] == 10200
    assert eseries.colour_bands(4.7)["bands"][2] == "gold"


def test_divider_feedback():
    pairs = eseries.divider(vout=3.3, vref=0.8, r_min=1e4, r_max=1e6)["pairs"]
    assert abs(pairs[0]["error_pct"]) < 0.6
    assert len({p["ratio"] for p in pairs}) == len(pairs)


def test_attenuator_3db_50ohm():
    pi = circuits.attenuator(3)
    assert close(pi["r_shunt_ohm"], 292.4) and close(pi["r_series_ohm"], 17.61)
    tee = circuits.attenuator(3, topology="tee")
    assert close(tee["r_series_ohm"], 8.55) and close(tee["r_shunt_ohm"], 141.9)


def test_fusing_onderdonk():
    # 1 mm², 1 s, 25 °C ambient -> 289 A
    assert close(trace.fusing_current(1 / 0.03479, 34.79, 1)["current_a"], 288.7)


def test_via():
    v = via.via(0.3, 1.6, pad_mm=0.6, antipad_mm=1.0, current=1)
    assert close(v["barrel_area_mm2"], math.pi * 0.325 * 0.025)
    assert 0.4 < v["capacitance_pf"] < 0.8 and 1 < v["inductance_nh"] < 1.6


def test_small_circuits():
    assert circuits.led_resistor(5, 2, 0.01)["chosen_ohm"] == 300
    assert close(circuits.filter_rc(r_ohm=1e3, c_f=1e-6)["frequency_hz"], 159.15)
    assert circuits.crystal_caps(12, 3)["capacitor_pf"] == 18
    p = circuits.i2c_pullup(200, 3.3, "fast")
    assert p["r_min_ohm"] < p["suggested_ohm"] < p["r_max_ohm"]
    assert close(circuits.electrical_length(4, 1e9)["wavelength_mm"], 149.9)
    assert circuits.junction_temp(1, 50)["junction_c"] == 75


def test_galvanic():
    g = tables.galvanic("gold", "aluminum")
    assert g["corrodes"] == "aluminium" and not g["ok"]["controlled"]
    assert tables.galvanic("tin", "solder_snpb")["ok"]["harsh"]
