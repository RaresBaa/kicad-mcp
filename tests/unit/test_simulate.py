import cmath
import math

import pytest

from kicad_mcp import errors
from kicad_mcp.services import simulate as sim

DECK = """.title KiCad schematic
.include "/models/opamp.lib"
.tran 1u 10m
.control
shell echo hi
.endc
R1 /in /out 1k
XU1 /out /fb VDD VSS /fb AD8051
J1 __J1
Q1 __Q1
V1 /in GND DC 0 SIN( 0 1 1k ) AC 1
.meas tran vmax MAX v(/out)
.end
"""


def test_parse_deck():
    d = sim.parse_deck(DECK, refs={"R1", "U1", "J1", "Q1", "V1"})
    assert d.analyses == [".tran 1u 10m"]
    assert d.dropped_control == 1
    assert not any("shell" in ln for ln in d.lines)
    assert d.unmodelled == ["J1", "Q1"]
    assert d.includes[0].as_posix() == "/models/opamp.lib"
    assert d.subckts == {"xu1"}
    assert d.nets["/out"] == "/out" and d.nets["vdd"] == "VDD"
    assert d.has_meas
    assert sim.has_ac_source(d)


def test_skip_by_reference_and_subcircuit_prefix():
    d = sim.parse_deck(DECK, refs={"R1", "U1", "J1", "Q1", "V1"}, skip=["J*", "U1"])
    assert d.skipped == ["J1", "U1"]
    assert d.unmodelled == ["Q1"]
    assert "xu1" not in d.elements


def test_directive_checked():
    d = sim.parse_deck(DECK)
    assert sim.directive(".tran 1u 10m 0 1u uic", d) == ("tran", "tran 1u 10m 0 1u uic")
    assert sim.directive(".dc V1 0 5 0.1", d) == ("dc", "dc V1 0 5 0.1")
    with pytest.raises(errors.KicadError):
        sim.directive(".tran 1u $(rm)", d)
    with pytest.raises(errors.KicadError):
        sim.directive(".noise v(out) V1 dec 10 1 1k", d)


def test_values():
    assert sim.spice_value(0.001, "x") == "0.001"
    assert sim.spice_value("1Meg", "x") == "1Meg"
    with pytest.raises(errors.KicadError):
        sim.spice_value("1m\nshell ls", "x")
    assert sim.suffix_warning({"stop": "1M"})
    assert not sim.suffix_warning({"stop": "1Meg"})


def test_control_command():
    d = sim.parse_deck(DECK)
    assert sim.control_command("tran", None, "10m", None, None, 20, d) == "tran 1e-05 10m"
    assert sim.control_command("ac", None, None, None, None, 20, d) == "ac dec 20 1 1Meg"
    assert sim.control_command("dc", 0, 5, 0.1, "v1", 20, d) == "dc V1 0 5 0.1"
    with pytest.raises(errors.KicadError):
        sim.control_command("dc", 0, 5, 0.1, "R1", 20, d)


def test_current_probes():
    d = sim.parse_deck(DECK)
    saves, vecs = sim.probe_saves(["I(R1)", "V(/out)"], d)
    assert saves == ["@r1[i]"] and vecs == {"I(R1)": "i(@r1[i])"}
    with pytest.raises(errors.KicadError) as e:
        sim.probe_saves(["I(U1)"], d)
    assert e.value.code == errors.UNSUPPORTED


def test_unsafe_includes(tmp_path):
    good = tmp_path / "good.lib"
    good.write_text(".model D1 D(Is=1e-14)\n")
    bad = tmp_path / "bad.lib"
    bad.write_text(".control\nshell touch x\n.endc\n")
    outer = tmp_path / "outer.lib"
    outer.write_text('.include "bad.lib"\n')
    assert sim.unsafe_includes([good]) == []
    assert sim.unsafe_includes([outer]) == [str(bad)]


RAW = """Title: t
Plotname: AC Analysis
Flags: complex
No. Variables: 2
No. Points: 2
Variables:
\t0\tfrequency\tfrequency grid=3
\t1\tv(/out)\tvoltage
Values:
 0\t1.0e+00,0.0e+00
\t1.0e+00,0.0e+00
 1\t1.0e+03,0.0e+00
\t5.0e-01,-5.0e-01
"""


def test_parse_raw():
    (p,) = sim.parse_raw(RAW)
    assert p.complex and p.names == ["frequency", "v(/out)"]
    assert p.columns[1][1] == complex(0.5, -0.5)


def test_ac_stats_first_order_lowpass():
    fs = [10 ** (k / 20) for k in range(0, 121)]
    zs = [1 / (1 + 1j * f / 1000) for f in fs]
    st = sim.ac_stats(fs, zs)
    assert st["minus_3db_hz"][0] == pytest.approx(1000, rel=0.01)
    assert st["end_phase_deg"] == pytest.approx(-90, abs=0.1)
    assert sim.unwrap([cmath.exp(1j * math.radians(a)) for a in (170, -170, -150)]) == \
        pytest.approx([170, 190, 210])


def test_tran_stats_and_envelope():
    xs = [k / 1000 for k in range(1001)]
    ys = [math.sin(2 * math.pi * 50 * x) for x in xs]
    st = sim.tran_stats(xs, ys)
    assert st["rms"] == pytest.approx(1 / math.sqrt(2), rel=1e-3)
    assert st["pk_pk"] == pytest.approx(2, rel=1e-2)
    env = sim.envelope(xs, ys, 4)
    assert len(env) == 4 and all(lo < -0.9 and hi > 0.9 for _, lo, hi in env)


def test_plot_svg():
    xs = [10 ** (k / 10) for k in range(61)]
    svg = sim.plot_svg("t", "frequency (Hz)", "Hz", True,
                       [{"label": "gain (dB)", "unit": "", "series": [("V(/out)", xs, [-k for k in range(61)])]}])
    assert svg.startswith("<svg") and "<polyline" in svg and "1kHz" in svg
