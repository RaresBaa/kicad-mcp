"""calc_ tools: engineering calculators. Units: mm, µm for copper, °C, A, V, Ω, Hz."""

from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import Field

from .. import errors
from ..calc import bad, circuits, copper_um, eseries, impedance, spacing, tables, trace, via
from ..services.sources import board_model, resolve_board

Oz = Annotated[float | None, Field(description="Copper weight, oz/ft² (1 oz = 34.79 µm)")]
Um = Annotated[float | None, Field(description="Copper thickness in µm (overrides copper_oz)")]
Rise = Annotated[float, Field(description="Allowed temperature rise, °C")]
Layer = Annotated[Literal["external", "internal"], Field(
    description="Outer or inner layer (only IPC-2221 distinguishes them)")]
Standard = Annotated[Literal["ipc2152", "ipc2221"], Field(
    description="ipc2152 (current, generic chart) or ipc2221 (legacy; KiCad's calculator)")]
Modifier = Annotated[float, Field(description="IPC-2152 only: actual/chart temperature-rise "
                                              "ratio; < 1 when a copper plane is near (≈0.6–0.8)")]
Series = Annotated[Literal["E3", "E6", "E12", "E24", "E48", "E96", "E192"],
                   Field(description="IEC 60063 preferred-value series")]


def register(app) -> None:
    @app.tool(title="Trace width for a current")
    def calc_trace_width(current: Annotated[float, Field(description="Current, A (RMS)")],
                         temp_rise: Rise = 10.0, copper_oz: Oz = None, thickness_um: Um = None,
                         layer: Layer = "external", standard: Standard = "ipc2152",
                         modifier: Modifier = 1.0,
                         length_mm: Annotated[float | None, Field(
                             description="Trace length, for resistance, drop and loss")] = None,
                         ambient_c: float = 25.0) -> dict[str, Any]:
        """Minimum trace width (mm and mil) for a current and temperature rise, with the
        other standard's width for comparison and, given a length, R / voltage drop /
        power. For a board's stackup thickness, read it with pcb_stackup."""
        return trace.trace_width(current, temp_rise, copper_um(copper_oz, thickness_um),
                                 layer, standard, modifier, length_mm, ambient_c)

    @app.tool(title="Current capacity of a trace")
    def calc_trace_current(width_mm: float, temp_rise: Rise = 10.0, copper_oz: Oz = None,
                           thickness_um: Um = None, layer: Layer = "external",
                           standard: Standard = "ipc2152", modifier: Modifier = 1.0,
                           length_mm: float | None = None,
                           ambient_c: float = 25.0) -> dict[str, Any]:
        """Current a trace of the given width carries at a temperature rise."""
        return trace.trace_current(width_mm, temp_rise, copper_um(copper_oz, thickness_um),
                                   layer, standard, modifier, length_mm, ambient_c)

    @app.tool(title="Trace resistance")
    def calc_trace_resistance(width_mm: float, length_mm: float, copper_oz: Oz = None,
                              thickness_um: Um = None,
                              temp_c: Annotated[float, Field(description="Copper temperature")] = 25.0,
                              current: Annotated[float | None, Field(
                                  description="A, for voltage drop and loss")] = None,
                              ) -> dict[str, Any]:
        """DC resistance of a trace, with voltage drop and power loss at a current."""
        return trace.trace_resistance(width_mm, length_mm, copper_um(copper_oz, thickness_um),
                                      temp_c, current)

    @app.tool(title="Fusing current")
    def calc_fusing_current(width_mm: float, copper_oz: Oz = None, thickness_um: Um = None,
                            time_s: Annotated[float, Field(description="Pulse length, s")] = 1.0,
                            ambient_c: float = 25.0,
                            melt_c: Annotated[float, Field(
                                description="Failure temperature (1083 = copper melts)")] = 1083.0,
                            ) -> dict[str, Any]:
        """Current that fuses a trace within time_s (Onderdonk, adiabatic): for fault
        currents and deliberate PCB fuses."""
        return trace.fusing_current(width_mm, copper_um(copper_oz, thickness_um), time_s,
                                    ambient_c, melt_c)

    @app.tool(title="Via calculator")
    def calc_via(drill_mm: Annotated[float, Field(description="Finished hole diameter")],
                 length_mm: Annotated[float, Field(description="Barrel length (board "
                                                               "thickness for a through via)")] = 1.6,
                 plating_um: float = 25.0,
                 pad_mm: Annotated[float | None, Field(description="Pad diameter")] = None,
                 antipad_mm: Annotated[float | None, Field(
                     description="Clearance hole in the planes")] = None,
                 er: float = 4.5, temp_rise: Rise = 10.0, ambient_c: float = 25.0,
                 current: Annotated[float | None, Field(
                     description="A: adds drop, loss and vias needed")] = None,
                 power_w: Annotated[float | None, Field(
                     description="Heat to move through vias: adds vias needed for temp_rise")] = None,
                 z0_ohm: Annotated[float, Field(description="Line impedance for the rise-time "
                                                            "estimate")] = 50.0) -> dict[str, Any]:
        """Via resistance, current capacity, thermal resistance, inductance and (with pad
        and antipad) capacitance, impedance and rise-time degradation; how many vias a
        current or a heat load needs."""
        return via.via(drill_mm, length_mm, plating_um, pad_mm, antipad_mm, er, temp_rise,
                       ambient_c, current, z0_ohm, power_w)

    @app.tool(title="Transmission line impedance")
    def calc_impedance(
            kind: Annotated[Literal[
                "microstrip", "embedded_microstrip", "stripline", "cpw", "gcpw",
                "diff_microstrip", "diff_stripline", "coax", "twisted_pair"] | None, Field(
                description="Line type; with board+layer, defaults to microstrip on outer "
                            "layers and stripline on inner ones")] = None,
            w: Annotated[float | None, Field(description="Trace width; omit with target to "
                                                         "solve for it")] = None,
            target: Annotated[float | None, Field(description="Target Z0 (Zdiff for diff "
                                                              "pairs), Ω: solves for w")] = None,
            h: Annotated[float | None, Field(description="Dielectric height to the plane "
                                                         "(microstrip, cpw)")] = None,
            h1: Annotated[float | None, Field(description="Stripline: trace to one plane")] = None,
            h2: Annotated[float | None, Field(description="Stripline: trace to the other "
                                                          "plane (default h1)")] = None,
            s: Annotated[float | None, Field(description="Gap: pair spacing, or cpw gap to "
                                                         "ground")] = None,
            t: Annotated[float | None, Field(description="Copper thickness, mm")] = None,
            er: Annotated[float | None, Field(description="Dielectric constant (default 4.5, "
                                                          "or from the board)")] = None,
            cover: Annotated[float | None, Field(description="Embedded microstrip: dielectric "
                                                             "over the trace")] = None,
            d_inner: Annotated[float | None, Field(description="Coax centre / twisted-pair "
                                                               "wire diameter")] = None,
            d_outer: Annotated[float | None, Field(description="Coax shield inner "
                                                               "diameter")] = None,
            spacing: Annotated[float | None, Field(description="Twisted pair: centre to "
                                                               "centre")] = None,
            twists_per_m: float | None = None,
            board: Annotated[str | None, Field(description="Board path (or None for the "
                                                           "board open in KiCad) to take "
                                                           "h/h1/h2, εr and t from")] = None,
            layer: Annotated[str | None, Field(description="Copper layer for board, "
                                                           "e.g. F.Cu or In2.Cu")] = None,
    ) -> dict[str, Any]:
        """Characteristic (or differential) impedance, εeff and delay of PCB lines and
        cables (quasi-static). Give target without w to get the width for an impedance.
        Pass layer (and board) to use the board's stackup: neighbouring copper layers
        are taken as reference planes."""
        geo: dict[str, Any] = {}
        from_board = None
        if layer is not None:
            src = resolve_board(app.ipc, board)
            geo = impedance.geometry_from_stackup(board_model(app.ipc, src).stackup(), layer)
            from_board = {**geo, **src.describe()}
            stack_kind = geo.pop("kind")
            if kind is None:
                kind = stack_kind
            switched = None
            if kind in ("stripline", "diff_stripline") and stack_kind == "microstrip":
                switched, kind = kind, kind.replace("stripline", "microstrip")
            if kind in ("microstrip", "embedded_microstrip", "cpw", "gcpw",
                        "diff_microstrip") and "h" not in geo:
                geo = {"h": geo["h1"], "er": geo["er"], "t": geo["t"]}
        if kind is None:
            kind = "microstrip"
        given = {"w": w, "target": target, "h": h, "h1": h1, "h2": h2, "s": s, "t": t,
                 "er": er, "cover": cover, "d_inner": d_inner, "d_outer": d_outer,
                 "spacing": spacing, "twists_per_m": twists_per_m}
        geo |= {k: v for k, v in given.items() if v is not None}
        out = impedance.impedance(kind, geo)
        out["kind"] = kind
        if from_board:
            out["from_board"] = from_board
            if switched:
                out["warnings"].append(f"{layer} is an outer layer: {kind}, not {switched}")
            if "microstrip" in kind or "cpw" in kind:
                out.setdefault("assumptions", []).append(
                    "solder mask ignored (lowers outer-layer Z by ~1–3 Ω)")
        return out

    @app.tool(title="Clearance for a voltage")
    def calc_clearance(voltage: Annotated[float, Field(description="Peak V between conductors")],
                       condition: Annotated[Literal["B1", "B2", "B3", "B4", "A5", "A6", "A7"]
                                            | None, Field(
                           description="B1 internal, B2 external uncoated, B3 same above "
                                       "3050 m, B4 external coated, A5 conformal coated "
                                       "assembly, A6/A7 component leads uncoated/coated; "
                                       "omit for all")] = None) -> dict[str, Any]:
        """Minimum conductor spacing for a voltage (IPC-2221 Table 6-1)."""
        return spacing.clearance(voltage, condition)

    @app.tool(title="Preferred values and colour codes")
    def calc_eseries(value: Annotated[float | None, Field(
                         description="Value (any unit) to round to the series")] = None,
                     series: Series = "E24",
                     bands: Annotated[list[str] | None, Field(
                         description="Resistor colour bands to decode")] = None,
                     ) -> dict[str, Any]:
        """Nearest preferred values (below, above, nearest with error) and the resistor
        colour code for value; or decode colour bands."""
        if bands:
            return eseries.decode_bands(bands)
        if value is None:
            raise bad("give value or bands")
        out = eseries.nearest(value, series)
        try:  # only meaningful for resistor values
            out["colour_bands"] = eseries.colour_bands(out["nearest"])["bands"]
        except errors.KicadError:
            pass
        return out

    @app.tool(title="Resistor divider / feedback")
    def calc_divider(vout: float | None = None,
                     vref: Annotated[float | None, Field(
                         description="Regulator feedback reference: vout = vref·(1 + Rtop/Rbottom)")] = None,
                     vin: Annotated[float | None, Field(description="Plain divider input")] = None,
                     ratio: Annotated[float | None, Field(
                         description="Rbottom/(Rtop + Rbottom) directly")] = None,
                     series: Series = "E96", r_min: float = 1e3, r_max: float = 1e6,
                     count: int = 5) -> dict[str, Any]:
        """Best preferred-value resistor pairs for a regulator feedback network or a
        voltage divider, with the resulting output and error."""
        return eseries.divider(series, ratio, vout, vref, vin, r_min, r_max, count)

    @app.tool(title="LED series resistor")
    def calc_led_resistor(supply_v: float, forward_v: float,
                          current_a: Annotated[float, Field(description="LED current, A")],
                          leds_in_series: int = 1, series: Series = "E24") -> dict[str, Any]:
        """Series resistor (rounded up to the series), actual current and dissipation."""
        return circuits.led_resistor(supply_v, forward_v, current_a, leds_in_series, series)

    @app.tool(title="RC / RL / LC filter")
    def calc_filter(r_ohm: float | None = None, c_f: Annotated[float | None, Field(
                        description="Capacitance in farads (100 nF = 1e-7)")] = None,
                    l_h: Annotated[float | None, Field(description="Inductance, H")] = None,
                    cutoff_hz: float | None = None) -> dict[str, Any]:
        """Give two of R, C, L and frequency: RC/RL -3 dB corner or LC resonance (and
        impedance), or the missing part for a target frequency."""
        return circuits.filter_rc(r_ohm, c_f, l_h, cutoff_hz)

    @app.tool(title="Crystal load capacitors")
    def calc_crystal_caps(load_pf: Annotated[float, Field(description="Crystal CL from its datasheet")],
                          stray_pf: float = 3.0, series: Series = "E12") -> dict[str, Any]:
        """Load capacitor value for a Pierce oscillator crystal."""
        return circuits.crystal_caps(load_pf, stray_pf, series)

    @app.tool(title="I²C pull-up range")
    def calc_i2c_pullup(bus_capacitance_pf: float, vdd: float = 3.3,
                        mode: Literal["standard", "fast", "fast_plus"] = "fast",
                        series: Series = "E24") -> dict[str, Any]:
        """Allowed pull-up range for an I²C bus and a suggested value."""
        return circuits.i2c_pullup(bus_capacitance_pf, vdd, mode, series)

    @app.tool(title="Resistive attenuator")
    def calc_attenuator(db: float, z_ohm: float = 50.0,
                        topology: Literal["pi", "tee", "bridged_tee"] = "pi") -> dict[str, Any]:
        """Resistor values for a matched pi, tee or bridged-tee attenuator."""
        return circuits.attenuator(db, z_ohm, topology)

    @app.tool(title="Wavelength, delay and length matching")
    def calc_electrical_length(eeff: Annotated[float, Field(
                                   description="Effective εr (calc_impedance gives it; 1 = air)")] = 1.0,
                               frequency_hz: float | None = None, length_mm: float | None = None,
                               skew_ps: Annotated[float | None, Field(
                                   description="Allowed skew: gives the matching tolerance")] = None,
                               ) -> dict[str, Any]:
        """Velocity, wavelength, delay, electrical length in degrees, and the length
        difference that a skew budget allows."""
        return circuits.electrical_length(eeff, frequency_hz, length_mm, skew_ps)

    @app.tool(title="Junction temperature")
    def calc_junction_temp(power_w: float, theta_ja: float | None = None,
                           ambient_c: float = 25.0, theta_jc: float | None = None,
                           theta_ca: float | None = None,
                           tj_max_c: float | None = None) -> dict[str, Any]:
        """Junction temperature from dissipation and thermal resistance (°C/W), and the
        maximum power for a junction limit."""
        return circuits.junction_temp(power_w, theta_ja, ambient_c, theta_jc, theta_ca, tj_max_c)

    @app.tool(title="Galvanic compatibility")
    def calc_galvanic(metal_a: str, metal_b: str) -> dict[str, Any]:
        """Whether two metals in contact corrode (anodic index difference against the
        harsh / normal / controlled environment limits)."""
        return tables.galvanic(metal_a, metal_b)
