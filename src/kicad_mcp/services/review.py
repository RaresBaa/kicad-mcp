"""Design review heuristics over KiCad's netlist (and the board for distances).

Every finding is a guess from names, pin types and values, so results say which
rule produced them; nothing here replaces ERC or DRC, which the report runs as well.
"""

from __future__ import annotations

import math
import re
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any

from ..model.board_file import BoardFile
from ..model.netlist import Component, Netlist, Node

PASS, WARN, FAIL, UNVERIFIED = "PASS", "WARN", "FAIL", "UNVERIFIED"
INFO = "INFO"
_RANK = {PASS: 0, INFO: 0, UNVERIFIED: 1, WARN: 2, FAIL: 3}
MAX_ITEMS = 25

# Field names people use for a manufacturer or distributor part number.
PART_NUMBER_FIELDS = (
    "MPN", "Manufacturer_Part_Number", "Manufacturer Part Number", "MFR_PN", "MFN",
    "Mfr. Part #", "Mfr Part Number", "PN", "P/N", "Part Number", "PartNumber", "LCSC",
    "LCSC Part", "LCSC Part #", "LCSC#", "JLCPCB Part", "DigiKey", "Digi-Key_PN",
    "Digikey Part Number", "Mouser", "Mouser Part Number")

PROTECTION_RE = re.compile(
    r"TVS|ESD|PESD|USBLC|RCLAMP|TPD\d|PRTR|SMAJ|SMBJ|SMCJ|SMF\d|P6KE|P4SMA|1\.5KE|SP0\d|"
    r"SRV05|SR05|CDSOT|PUSB|IP4220|NUP\d|ESDA|DT104|LESD|TPD4E|SEMTECH_RCLAMP|Varistor|MOV",
    re.I)
REGULATOR_RE = re.compile(
    r"regulat|LDO|buck|boost|step.?(down|up)|DC.?DC|converter|PMIC|^L?M?78(L|M)?\d\d|"
    r"^L?M?79(L|M)?\d\d|1117|LM317|LM337|LM2596|MP1584|TPS6|TPS5|TLV7|AP21\d\d|AP3\d{3}|"
    r"XC62\d\d|MCP17\d\d|RT9\d{3}|SY8\d{3}|ME6211|HT7[0-9]",
    re.I)
IN_PIN = re.compile(r"^(P?VIN|AVIN|VI|IN|VBUS|VCC_?IN|VBAT|VS|VDD_?IN)\d*[A-Z]?$", re.I)
OUT_PIN = re.compile(r"^(VOUT|VO|OUT|VREG)\d*[A-Z]?$", re.I)
SWITCH_PIN = re.compile(r"^V?(SW|LX|PH|PHASE)\d*$", re.I)
FB_PIN = re.compile(r"^(V?FB|FEEDBACK|SENSE)\d*[+]?$", re.I)
ADJ_PIN = re.compile(r"^ADJ(/GND)?$", re.I)
SHIELD_PIN = re.compile(r"^(SH|SHIELD|SHELL|MP|MH|MOUNT\w*|EP|PAD|CASE|TAB)\d*$", re.I)
POWER_NAME = re.compile(r"^(\+|-)|^(VCC|VDD|VEE|VBUS|VBAT|VSYS|VIN|VMOT|VPP|PWR|V\d)|"
                        r"(VCC|VDD|VBUS|VBAT|VSYS|PWR|_V\d+\w*)$|\dV\d|\d+V$", re.I)
CONTROL_NAME = re.compile(
    r"(^|_)(N?EN|ENABLE|PG|PGOOD|POK|FAULT|FLT|OK|DET|DETECT|SENSE|BUT|BTN|LED|VREF|REF|"
    r"ON|OFF|ALERT|INT|CTRL|SEL)\d*$|^N?(LED|PWR)_", re.I)
# Feedback references (V) common enough to name as the likely one.
COMMON_VREFS = (0.5, 0.6, 0.765, 0.8, 0.9, 1.0, 1.2, 1.22, 1.23, 1.24, 1.25)
# Parts whose reference sits between OUT and ADJ, all 1.25 V.
ADJ_VREF = 1.25

_SI = {"p": 1e-12, "n": 1e-9, "u": 1e-6, "µ": 1e-6, "μ": 1e-6, "m": 1e-3, "k": 1e3,
       "K": 1e3, "M": 1e6, "G": 1e9, "R": 1.0, "r": 1.0}


# --- names and values ------------------------------------------------------------------

def base(net: str) -> str:
    """The net's own name, without sheet path or bus prefix (/sub/USB.D_P -> D_P)."""
    b = net.rsplit("/", 1)[-1]
    m = re.search(r"\.([A-Za-z_~{][^.]*)$", b)
    return m.group(1) if m else b


def is_ground(net: str) -> bool:
    b = base(net).upper().lstrip("+-")
    return (b == "0" or bool(re.match(r"^(A|D|P|S|E|C|SIG|PWR|CHASSIS_?|EARTH_?)?(GND|VSS)", b))
            or b.endswith("GND") or b in ("EARTH", "CHASSIS", "PE"))


def unconnected(net: str) -> bool:
    return net.startswith("unconnected-")


def rail_voltage(net: str) -> float | None:
    """Nominal voltage from a rail's name: +3V3, 3.3V, VCC_1V8, +12V, HDMI_+5V."""
    b = base(net)
    if re.fullmatch(r"(?i)V?BUS|VBUS\w*|USB_?VBUS", b):
        return 5.0
    m = re.search(r"(?<![A-Za-z0-9.])[+-]?(\d+)V(\d+)(?![0-9])", b)
    if m:
        return float(f"{m.group(1)}.{m.group(2)}") * (-1 if "-" + m.group(1) in b else 1)
    m = re.search(r"(?<![A-Za-z0-9.])([+-]?)(\d+(?:\.\d+)?)V(?![A-Za-z0-9])", b)
    if m:
        return float(m.group(2)) * (-1 if m.group(1) == "-" else 1)
    return None


def parse_value(text: str) -> float | None:
    """'4k7', '10K', '2.2uF', '100µF/25V', '0R1', '5,1K', '1M' -> number (no unit)."""
    t = text.strip().split("/")[0].split(" ")[0].replace(",", ".")
    t = re.sub(r"(?i)(ohms?|Ω|F|H)$", "", t)
    m = re.fullmatch(r"(\d+(?:\.\d+)?)([pnuµμmkKMGRr]?)(\d*)", t)
    if not m:
        m2 = re.fullmatch(r"(\d*\.?\d+(?:[eE][-+]?\d+)?)", t)
        return float(m2.group(1)) if m2 else None
    whole, prefix, frac = m.groups()
    if frac and "." in whole:
        return None
    num = float(f"{whole}.{frac}" if frac else whole)
    if prefix == "m" and text.strip().endswith(("Ω", "R", "ohm")):
        return num * 1e-3
    return num * _SI.get(prefix, 1.0)


def pin_name(node: Node) -> str:
    """kicad-cli writes pinfunction as NAME_NUMBER; the name alone."""
    f = node.pin_function
    suffix = "_" + node.pin
    return f[: -len(suffix)] if f.endswith(suffix) else f


def no_connect(node: Node) -> bool:
    return "no_connect" in node.pin_type


def prefix(ref: str) -> str:
    m = re.match(r"[A-Za-z_#]+", ref)
    return m.group(0).upper() if m else ""


def describe(c: Component) -> str:
    return " ".join([c.value, c.part, c.lib, c.fields.get("Description", ""),
                     c.fields.get("ki_keywords", "")])


# --- the design as the checks see it ---------------------------------------------------

@dataclass
class Design:
    nl: Netlist
    pins: dict[str, list[tuple[Node, str]]] = field(default_factory=dict)
    power_nets: set[str] = field(default_factory=set)

    @classmethod
    def of(cls, nl: Netlist) -> Design:
        d = cls(nl)
        pins: dict[str, list[tuple[Node, str]]] = defaultdict(list)
        typed: set[str] = set()
        for net in nl.nets.values():
            for n in net.nodes:
                pins[n.ref].append((n, net.name))
                if n.pin_type.split("+")[0] in ("power_in", "power_out"):
                    typed.add(net.name)
        d.pins = dict(pins)
        switch = {net.name for net in nl.nets.values()
                  if any(SWITCH_PIN.match(pin_name(n)) for n in net.nodes)}
        d.power_nets = {
            n for n in nl.nets
            if not is_ground(n) and not unconnected(n) and n not in switch
            and len(nl.nets[n].nodes) > 1 and not CONTROL_NAME.search(base(n))
            and (n in typed or (POWER_NAME.search(base(n)) and not n.startswith("Net-(")))}
        return d

    def kind(self, ref: str) -> str:
        c = self.nl.components[ref]
        p = prefix(ref)
        text = describe(c)
        npins = len(self.pins.get(ref, []))
        fp_name = c.footprint.split(":")[-1]
        if (npins == 0 or re.match(r"(?i)(MountingHole|Fiducial|TestPoint|Logo)", fp_name)
                or re.search(r"(?i)mounting.?hole|fiducial|test.?point|logo", c.part)):
            return "mechanical"
        if p in ("C", "CP", "CE") and npins == 2:
            return "capacitor"
        if p in ("R", "RN") and npins == 2:
            return "resistor"
        if p in ("L", "FB", "FL") and npins == 2:
            return "inductor"
        if p in ("JP", "SJ"):
            return "jumper"
        if PROTECTION_RE.search(text):
            return "protection"
        if (p in ("J", "P", "CN", "CON", "USB", "X") and not re.match(r"(?i)crystal|xtal", text)
                or re.match(r"(?i)connector", c.lib)) and p not in ("PS",):
            return "connector"
        if p in ("D", "LED"):
            return "diode"
        if p in ("Q", "T"):
            return "transistor"
        if p in ("Y", "X", "XTAL"):
            return "crystal"
        return "ic"

    def other_side(self, ref: str, net: str) -> str | None:
        """The net on a two-pin part's other pin."""
        nets = [n for _, n in self.pins.get(ref, [])]
        if len(nets) != 2 or net not in nets:
            return None
        return nets[1] if nets[0] == net else nets[0]

    def on_net(self, net: str) -> list[Node]:
        return self.nl.nets[net].nodes if net in self.nl.nets else []

    def series_hop(self, net: str) -> str | None:
        """A rail reached from ``net`` through one inductor, ferrite, jumper or 0 Ω link."""
        for n in self.on_net(net):
            k = self.kind(n.ref)
            c = self.nl.components[n.ref]
            if k in ("inductor", "jumper") or (k == "resistor" and parse_value(c.value) == 0):
                other = self.other_side(n.ref, net)
                if other and other in self.power_nets:
                    return other
        return None

    def rail_of(self, net: str) -> str | None:
        """The rail an output pin feeds: its own net, unless that is an unnamed net
        that reaches a named rail through a series part."""
        hop = self.series_hop(net)
        if net.startswith("Net-(") and hop and not hop.startswith("Net-("):
            return hop
        if net in self.power_nets:
            return net
        return hop

    def switch_node(self, net: str) -> tuple[str | None, str | None]:
        """(rail through the inductor, rail through a diode's cathode) on a switch node:
        a buck has only the first, a boost both (the inductor then is its input)."""
        via_l = via_d = None
        for n in self.on_net(net):
            k = self.kind(n.ref)
            other = self.other_side(n.ref, net)
            if not other or is_ground(other):
                continue
            if k == "inductor":
                via_l = other
            elif k == "diode":
                name = pin_name(n).upper()
                # Device:D numbers the anode 2.
                if name in ("A", "ANODE") or (not name.isalpha() and n.pin == "2"):
                    via_d = other
        return via_l, via_d


def verdict(findings: list[dict[str, Any]], unverified: bool = False) -> str:
    worst = max((_RANK[f["severity"]] for f in findings), default=0)
    v = next(k for k, r in _RANK.items() if r == worst)
    return UNVERIFIED if v == PASS and unverified else v


def finding(severity: str, message: str, **extra: Any) -> dict[str, Any]:
    return {"severity": severity, "message": message, **extra}


def result(check: str, source: str, findings: list[dict[str, Any]], *,
           unverified: bool = False, **extra: Any) -> dict[str, Any]:
    order = sorted(findings, key=lambda f: -_RANK[f["severity"]])
    out: dict[str, Any] = {"check": check, "verdict": verdict(findings, unverified),
                           "source": source,
                           "counts": {k: sum(1 for f in findings if f["severity"] == k)
                                      for k in (FAIL, WARN) if any(f["severity"] == k
                                                                   for f in findings)},
                           "findings": order[:MAX_ITEMS], **extra}
    if len(order) > MAX_ITEMS:
        out["truncated"] = len(order) - MAX_ITEMS
    return out


# --- missing data ----------------------------------------------------------------------

def missing(d: Design, has_board: bool = True) -> dict[str, Any]:
    nl = d.nl
    f: list[dict[str, Any]] = []
    comps = [c for c in nl.components.values() if not c.ref.startswith("#")]
    for c in comps:
        if c.ref.endswith("?"):
            f.append(finding(FAIL, f"{c.ref} is not annotated", ref=c.ref))
    no_fp = sorted((c.ref for c in comps if not c.footprint and not c.exclude_from_board
                    and d.kind(c.ref) != "mechanical" and c.lib != "Simulation_SPICE"),
                   key=_natural)
    if no_fp:
        f.append(finding(FAIL if has_board else INFO, "no footprint: " + ", ".join(no_fp)
                         + ("" if has_board else " (the project has no board yet)"),
                         refs=no_fp))
    no_val = sorted((c.ref for c in comps if c.value.strip() in ("", "~")
                     and d.kind(c.ref) != "mechanical" and not c.exclude_from_bom), key=_natural)
    if no_val:
        f.append(finding(FAIL, "no value: " + ", ".join(no_val), refs=no_val))
    default = sorted((c.ref for c in comps if prefix(c.ref) in ("R", "C", "L")
                      and c.value.strip() in ("R", "C", "L", "C_Small", "R_Small", "L_Small",
                                              c.part) and parse_value(c.value) is None),
                     key=_natural)
    if default:
        f.append(finding(WARN, "value is the library default, not a part value: "
                         + ", ".join(default), refs=default))

    bom = [c for c in comps if not c.dnp and not c.exclude_from_bom
           and d.kind(c.ref) != "mechanical"]
    with_pn = [c for c in bom if part_number(c)]
    if bom and with_pn:
        lacking = sorted((c.ref for c in bom if not part_number(c)), key=_natural)
        if lacking:
            f.append(finding(WARN, f"{len(lacking)} of {len(bom)} BOM parts have no part "
                             "number: " + ", ".join(lacking[:40])
                             + (" …" if len(lacking) > 40 else ""), refs=lacking))
    pn_note = (None if with_pn else
               "no part has a part number field (MPN, LCSC, …); fine for a prototype, "
               "needed for assembly")

    loose: dict[str, list[str]] = defaultdict(list)
    single: list[dict[str, Any]] = []
    for net in nl.nets.values():
        nodes = net.nodes
        if unconnected(net.name):
            for n in nodes:
                if not no_connect(n) and not SHIELD_PIN.match(pin_name(n)):
                    loose[n.ref].append(n.pin + (f" ({pin_name(n)})" if pin_name(n) else ""))
        elif len(nodes) == 1 and not no_connect(nodes[0]):
            n = nodes[0]
            single.append({"net": net.name, "pin": f"{n.ref}.{n.pin}"})
    for ref in sorted(loose, key=_natural):
        sev = WARN if d.kind(ref) != "connector" else INFO
        if sev == WARN:
            f.append(finding(WARN, f"{ref}: unconnected pins without a no-connect flag: "
                             + ", ".join(loose[ref]), ref=ref, pins=loose[ref]))
    conn_loose = {r: v for r, v in loose.items() if d.kind(r) == "connector"}
    for s in single:
        named = not s["net"].startswith("Net-(")
        f.append(finding(WARN, f"net {s['net']} reaches only {s['pin']}"
                         + (" (a label with a typo, or a missing connection?)" if named else ""),
                         **s))
    out = result("missing", "netlist (kicad-cli)", f)
    if conn_loose:
        out["unused_connector_pins"] = {r: len(v) for r, v in sorted(conn_loose.items())}
    if pn_note:
        out["note"] = pn_note
    return out


def part_number(c: Component) -> str | None:
    for k in PART_NUMBER_FIELDS:
        v = c.fields.get(k, "").strip()
        if v and v not in ("~", "-"):
            return v
    return None


# --- power tree ------------------------------------------------------------------------

def fixed_vout(c: Component) -> float | None:
    for text in (c.value, c.part):
        t = text.strip()
        if m := re.match(r"(?i)^(?:L|LM|MC|UA|KA)?78(?:L|M|S)?(\d\d)", t):
            return float(int(m.group(1)))
        if m := re.match(r"(?i)^(?:L|LM|MC|UA|KA)?79(?:L|M|S)?(\d\d)", t):
            return -float(int(m.group(1)))
        if m := re.search(r"[-_ ](\d{1,2})[V.](\d{1,2})V?$", t):
            return float(f"{m.group(1)}.{m.group(2)}")
        if m := re.search(r"[-_ ](\d{1,2})V$", t):
            return float(m.group(1))
    return None


def _divider(d: Design, fb_net: str, out_net: str | None) -> tuple[str, float, str, float] | None:
    """(top ref, ohms, bottom ref, ohms) of the resistors on a feedback node: top to
    the output (or any non-ground net), bottom to ground."""
    top = bottom = None
    for n in d.on_net(fb_net):
        if d.kind(n.ref) != "resistor":
            continue
        other = d.other_side(n.ref, fb_net)
        ohms = parse_value(d.nl.components[n.ref].value)
        if other is None or ohms is None:
            continue
        if is_ground(other):
            bottom = bottom or (n.ref, ohms)
        elif other == out_net or top is None:
            top = (n.ref, ohms)
    if top and bottom and top[1] > 0 and bottom[1] > 0:
        return top[0], top[1], bottom[0], bottom[1]
    return None


def power_tree(d: Design, vref: dict[str, float] | None = None) -> dict[str, Any]:
    nl = d.nl
    vref = vref or {}
    f: list[dict[str, Any]] = []
    converters: list[dict[str, Any]] = []
    produced: dict[str, str] = {}
    unverified = False

    for ref, pins in sorted(d.pins.items(), key=lambda kv: _natural(kv[0])):
        c = nl.components[ref]
        if d.kind(ref) not in ("ic", "transistor") or c.dnp:
            continue
        ins, outs, fb, adj, sw = [], [], None, None, None
        for n, net in pins:
            name, typ = pin_name(n), n.pin_type.split("+")[0]
            if unconnected(net) or is_ground(net):
                continue
            if FB_PIN.match(name):
                fb = net
            elif ADJ_PIN.match(name):
                adj = net
            elif SWITCH_PIN.match(name):
                sw = net
            elif OUT_PIN.match(name) or typ == "power_out":
                outs.append(net)
            elif IN_PIN.match(name) or (typ == "power_in" and net in d.power_nets):
                ins.append(net)
        looks = bool(REGULATOR_RE.search(describe(c))) or fb is not None or adj is not None
        # Modules and MCUs have power pins both ways; a load switch is a small part.
        if not looks and len(pins) > 10:
            continue
        out_rails: list[str] = []
        boost_from = None
        for net in outs:
            rail = d.rail_of(net)
            if rail and rail not in out_rails:
                out_rails.append(rail)
        if sw:
            via_l, via_d = (d.rail_of(x) or x if x else None for x in d.switch_node(sw))
            if via_d:
                boost_from = via_l
                out_rails.insert(0, via_d)
            elif via_l and via_l not in out_rails:
                out_rails.insert(0, via_l)
        in_rails = [n for n in dict.fromkeys(ins) if n not in out_rails]
        if boost_from and boost_from not in in_rails:
            in_rails.insert(0, boost_from)
        if not out_rails or not (looks or in_rails):
            continue
        for net in in_rails + out_rails:
            d.power_nets.add(net)
        out_rail = out_rails[0]
        entry: dict[str, Any] = {
            "ref": ref, "value": c.value, "input": in_rails[0] if in_rails else None,
            "output": out_rail,
            "type": ("boost" if boost_from else "switching" if sw
                     else "regulator" if looks else "power switch")}
        if len(in_rails) > 1:
            entry["other_inputs"] = in_rails[1:]
        if len(out_rails) > 1:
            entry["other_outputs"] = out_rails[1:]
        vout, how = None, None
        node = fb or adj
        div = _divider(d, node, out_rail) if node else None
        nominal = rail_voltage(out_rail)
        if div:
            top, rt, bot, rb = div
            ratio = (1 + rb / rt) if adj and not fb else (1 + rt / rb)
            entry["divider"] = {"top": f"{top} {_eng(rt)}Ω", "bottom": f"{bot} {_eng(rb)}Ω",
                                "ratio": round(ratio, 4)}
            ref_v = vref.get(ref) or (ADJ_VREF if adj and not fb else None)
            if ref_v:
                vout, how = ref_v * ratio, f"Vref {ref_v} V × {ratio:.4g}"
            elif nominal:
                implied = nominal / ratio
                near = min(COMMON_VREFS, key=lambda v: abs(v - implied))
                entry["implied_vref"] = round(implied, 4)
                if abs(near - implied) / near < 0.03:
                    entry["note"] = (f"matches the rail name if Vref is {near} V; "
                                     f"check the datasheet (vref={{'{ref}': …}})")
                else:
                    f.append(finding(WARN, f"{ref}: divider gives {nominal} V on {out_rail} "
                                     f"only with Vref {implied:.3g} V, not a usual value",
                                     ref=ref))
                unverified = True
            else:
                entry["note"] = "Vout = Vref × ratio; pass vref to compute it"
                unverified = True
        elif node:
            entry["note"] = f"feedback on {node} has no recognisable two-resistor divider"
            if fb and fb == out_rail:
                vout, how = None, "fixed (FB tied to output)"
            unverified = True
        elif (fv := fixed_vout(c)) is not None:
            vout, how = fv, "from the part name"
        elif entry["type"] != "power switch":
            unverified = True
        if entry["type"] == "power switch" and entry["input"]:
            vout, how = rail_voltage(entry["input"]), "passes its input through"
        if vout is not None:
            entry["vout"] = round(vout, 3)
            entry["vout_from"] = how
            if nominal is not None and abs(vout - nominal) > 0.05 * abs(nominal):
                f.append(finding(FAIL, f"{ref} makes {vout:.3g} V but its output rail "
                                 f"{out_rail} is named for {nominal:g} V", ref=ref))
        vin = rail_voltage(entry["input"]) if entry["input"] else None
        v = entry.get("vout", nominal)
        if vin is not None and v is not None and entry["type"] == "regulator" \
                and v > 0 and vin < v:
            f.append(finding(WARN, f"{ref}: linear output {v:g} V above input {vin:g} V "
                             f"({entry['input']})", ref=ref))
        elif vin is not None and v is not None and entry["type"] == "regulator" \
                and 0 < vin - v < 0.3:
            f.append(finding(WARN, f"{ref}: only {vin - v:.2g} V headroom from "
                             f"{entry['input']} to {out_rail}; check the dropout", ref=ref))
        if not entry["input"]:
            f.append(finding(INFO, f"{ref}: input rail not found", ref=ref))
        converters.append(entry)
        for r in out_rails:
            produced.setdefault(r, ref)

    rails = []
    for net in sorted(d.power_nets):
        nodes = d.on_net(net)
        loads = sorted({n.ref for n in nodes if d.kind(n.ref) in ("ic",)
                        and n.ref != produced.get(net)
                        and not any(cv["ref"] == n.ref and cv["input"] != net
                                    for cv in converters if cv["output"] == net)}, key=_natural)
        caps = [n.ref for n in nodes if d.kind(n.ref) == "capacitor"
                and is_ground(d.other_side(n.ref, net) or "")]
        conns = sorted({n.ref for n in nodes if d.kind(n.ref) == "connector"}, key=_natural)
        source = produced.get(net)
        if not source and conns:
            source = f"connector {', '.join(conns)}"
        if not source:
            outs = sorted({n.ref for n in nodes if n.pin_type.split("+")[0] == "power_out"},
                          key=_natural)
            if outs:
                source = f"power output of {', '.join(outs)}"
        if not source:
            source = _fed_through(d, net)
        rails.append({"net": net, "nominal_v": rail_voltage(net), "source": source,
                      "loads": loads, "capacitors": len(caps)})
        if not source and loads:
            f.append(finding(INFO, f"{net}: no regulator or connector found feeding it",
                             net=net))
    tree = _tree_lines(rails, converters)
    return result("power_tree", "netlist (kicad-cli), names and pin types", f,
                  unverified=unverified, tree=tree, converters=converters, rails=rails)


def _fed_through(d: Design, net: str) -> str | None:
    """'connector P1 (via D1)': a supply that enters through a diode, fuse or filter."""
    for n in d.on_net(net):
        if d.kind(n.ref) not in ("diode", "inductor", "resistor", "jumper", "ic") \
                or len(d.pins.get(n.ref, [])) != 2:
            continue
        other = d.other_side(n.ref, net)
        if not other:
            continue
        conns = sorted({x.ref for x in d.on_net(other) if d.kind(x.ref) == "connector"},
                       key=_natural)
        if conns:
            return f"connector {', '.join(conns)} (via {n.ref})"
    return None


def _tree_lines(rails: list[dict[str, Any]], converters: list[dict[str, Any]]) -> list[str]:
    by_input: dict[str | None, list[dict[str, Any]]] = defaultdict(list)
    for cv in converters:
        by_input[cv["input"]].append(cv)
    rail_of = {r["net"]: r for r in rails}
    produced = {o for cv in converters for o in [cv["output"], *cv.get("other_outputs", [])]}
    roots = [r["net"] for r in rails if r["net"] not in produced and by_input.get(r["net"])]
    roots += [None] if by_input.get(None) else []
    lines: list[str] = []
    seen: set[str] = set()

    def rail_text(net: str) -> str:
        r = rail_of.get(net, {})
        loads = r.get("loads", [])
        shown = ", ".join(loads[:8]) + (" …" if len(loads) > 8 else "")
        return f"{net}" + (f" → {shown}" if loads else "")

    def walk(net: str | None, depth: int) -> None:
        if net is not None:
            if net in seen:
                return
            seen.add(net)
            src = rail_of.get(net, {}).get("source")
            lines.append("  " * depth + rail_text(net)
                         + (f"  [{src}]" if depth == 0 and src else ""))
        for cv in by_input.get(net, []):
            v = f" {cv['vout']:g} V" if "vout" in cv else ""
            lines.append("  " * (depth + 1) + f"{cv['ref']} {cv['value']} ({cv['type']}{v})")
            for out in [cv["output"], *cv.get("other_outputs", [])]:
                walk(out, depth + 2)

    for root in roots:
        walk(root, 0)
    return lines


# --- decoupling ------------------------------------------------------------------------

def _supply_pins(d: Design, ref: str) -> list[tuple[Node, str]]:
    out = []
    for n, net in d.pins.get(ref, []):
        if unconnected(net) or is_ground(net) or net not in d.power_nets:
            continue
        typ = n.pin_type.split("+")[0]
        name = pin_name(n)
        if typ == "power_in" or re.match(r"(?i)^(A|D|P)?V(CC|DD)\w*$|^VIO|^VDDIO", name):
            out.append((n, net))
    return out


def decoupling(d: Design, board: BoardFile | None = None, max_distance_mm: float = 5.0,
               source: str = "netlist (kicad-cli)") -> dict[str, Any]:
    nl = d.nl
    f: list[dict[str, Any]] = []
    caps_on: dict[str, list[str]] = defaultdict(list)
    for ref, c in nl.components.items():
        if d.kind(ref) != "capacitor" or c.dnp:
            continue
        nets = [net for _, net in d.pins.get(ref, [])]
        if len(nets) == 2 and is_ground(nets[0]) != is_ground(nets[1]):
            rail = nets[1] if is_ground(nets[0]) else nets[0]
            caps_on[rail].append(ref)

    pads: dict[tuple[str, str], tuple[float, float]] = {}
    if board is not None:
        for fp in board.footprints():
            for p in fp.pads:
                pads.setdefault((fp.reference, p.number), (p.at[0], p.at[1]))

    ics = []
    for ref in sorted(d.pins, key=_natural):
        c = nl.components[ref]
        if d.kind(ref) != "ic" or c.dnp or c.exclude_from_board:
            continue
        sp = _supply_pins(d, ref)
        if not sp:
            continue
        by_rail: dict[str, list[str]] = defaultdict(list)
        for n, net in sp:
            by_rail[net].append(n.pin)
        entry: dict[str, Any] = {"ref": ref, "value": c.value, "rails": []}
        for rail, pin_nums in by_rail.items():
            caps = caps_on.get(rail, [])
            r: dict[str, Any] = {"net": rail, "pins": pin_nums, "caps_on_rail": len(caps)}
            if not caps:
                f.append(finding(WARN, f"{ref} ({c.value}): no capacitor to ground on "
                                 f"{rail}", ref=ref, net=rail))
            if pads and caps:
                near = []
                for pin in pin_nums:
                    at = pads.get((ref, pin))
                    if at is None:
                        continue
                    best = None
                    for cap in caps:
                        cap_pin = next((n.pin for n, net in d.pins[cap] if net == rail), None)
                        cat = pads.get((cap, cap_pin)) if cap_pin else None
                        if cat is None:
                            continue
                        dist = math.dist(at, cat)
                        if best is None or dist < best[1]:
                            best = (cap, dist)
                    if best:
                        near.append({"pin": pin, "cap": best[0],
                                     "distance_mm": round(best[1], 2)})
                r["nearest"] = near
                far = [x for x in near if x["distance_mm"] > max_distance_mm]
                if far:
                    f.append(finding(WARN, f"{ref} ({c.value}) on {rail}: nearest capacitor "
                                     + ", ".join(f"pin {x['pin']} {x['distance_mm']} mm ({x['cap']})"
                                                 for x in far)
                                     + f" (over {max_distance_mm} mm)", ref=ref, net=rail))
            r["capacitors"] = [f"{x} {nl.components[x].value}" for x in caps[:12]] \
                + (["…"] if len(caps) > 12 else [])
            entry["rails"].append(r)
        ics.append(entry)

    for rail, caps in sorted(caps_on.items()):
        values = [parse_value(nl.components[c].value) for c in caps]
        known = [v for v in values if v is not None]
        users = sum(1 for e in ics for r in e["rails"] if r["net"] == rail)
        if users and known and max(known) < 1e-6:
            f.append(finding(INFO, f"{rail}: no bulk capacitor (largest is "
                             f"{_eng(max(known))}F)", net=rail))
        if users > len(caps):
            f.append(finding(INFO, f"{rail}: {users} ICs share {len(caps)} capacitor(s)",
                             net=rail))
    src = source + (" + board pad positions" if pads else "")
    return result("decoupling", src, f, unverified=board is None and bool(ics), ics=ics,
                  **({} if pads else {"note": "no board: distances not checked"}))


# --- ESD -------------------------------------------------------------------------------

def esd(d: Design, connectors: list[str] | None = None) -> dict[str, Any]:
    nl = d.nl
    f: list[dict[str, Any]] = []
    protected_nets: dict[str, list[str]] = defaultdict(list)
    for ref in d.pins:
        if d.kind(ref) == "protection" and not nl.components[ref].dnp:
            for _, net in d.pins[ref]:
                if not is_ground(net) and not unconnected(net):
                    protected_nets[net].append(ref)
    chosen = connectors or [r for r in d.pins if d.kind(r) == "connector"]
    report = []
    for ref in sorted(chosen, key=_natural):
        if ref not in nl.components:
            continue
        c = nl.components[ref]
        rows = []
        unprotected_signal, unprotected_power = [], []
        for n, net in d.pins.get(ref, []):
            if unconnected(net) or is_ground(net) or SHIELD_PIN.match(pin_name(n)):
                continue
            others = [x for x in d.on_net(net) if x.ref != ref]
            if not others:
                continue
            via = protected_nets.get(net) or _protected_through_series(d, net, protected_nets)
            power = net in d.power_nets
            rows.append({"pin": n.pin, "net": net, "power": power,
                         "protected_by": sorted(set(via)) if via else None})
            if not via:
                (unprotected_power if power else unprotected_signal).append(net)
        if not rows:
            continue
        unprotected_signal = sorted(set(unprotected_signal))
        unprotected_power = sorted(set(unprotected_power))
        entry = {"ref": ref, "value": c.value, "dnp": c.dnp, "nets": len(rows),
                 "unprotected": unprotected_signal + unprotected_power}
        report.append(entry)
        if unprotected_signal or unprotected_power:
            sev = INFO if c.dnp else WARN
            parts = []
            if unprotected_signal:
                parts.append("signals " + ", ".join(unprotected_signal[:12])
                             + (" …" if len(unprotected_signal) > 12 else ""))
            if unprotected_power:
                parts.append("power " + ", ".join(unprotected_power))
            f.append(finding(sev, f"{ref} ({c.value}): no TVS/ESD part on "
                             + "; ".join(parts), ref=ref))
    return result("esd", "netlist (kicad-cli), part names", f, connectors=report,
                  protection_parts=sorted({r for v in protected_nets.values() for r in v},
                                          key=_natural),
                  note="internal headers (programming, board-to-board) rarely need TVS; "
                       "pass connectors=[...] to review only the ones that leave the box")


def _protected_through_series(d: Design, net: str, protected: dict[str, list[str]]) -> list[str]:
    """Protection behind one series resistor or ferrite (common on USB and I/O lines)."""
    for n in d.on_net(net):
        if d.kind(n.ref) in ("resistor", "inductor"):
            other = d.other_side(n.ref, net)
            if other and protected.get(other):
                return [f"{p} (via {n.ref})" for p in protected[other]]
    return []


# --- silkscreen ------------------------------------------------------------------------

SILK_DRC = ("silk_over_copper", "silk_overlap", "silk_edge_clearance", "text_height",
            "text_thickness", "silk_mask_clearance")


def silkscreen(board: BoardFile, drc: dict[str, Any] | None, min_height_mm: float,
               min_thickness_mm: float, source: str) -> dict[str, Any]:
    f: list[dict[str, Any]] = []
    hidden, small = [], []
    for fp in board.footprints():
        if not fp.reference or fp.reference.startswith("#"):
            continue
        prop = next((p for p in fp.node.lists("property") if p.value(0) == "Reference"), None)
        if prop is None:
            prop = next((t for t in fp.node.lists("fp_text") if t.value(0) == "reference"), None)
        if prop is None:
            continue
        layer = prop.get("layer", "") or ""
        if _hidden(prop) or not layer.endswith("SilkS"):
            if re.fullmatch(r"[A-Za-z_]+\d+[A-Za-z]?", fp.reference):
                hidden.append(fp.reference)
            continue
        size, thick = _font(prop)
        # Graphics footprints (logos, kibuzzard labels) shrink their reference away.
        if not re.fullmatch(r"[A-Za-z_]+\d+[A-Za-z]?", fp.reference) or (size or 1) < 0.1:
            continue
        if size is not None and (size < min_height_mm - 1e-6
                                 or (thick is not None and thick < min_thickness_mm - 1e-6)):
            small.append(f"{fp.reference} {size:g}/{thick:g} mm" if thick is not None
                         else f"{fp.reference} {size:g} mm")
    texts = []
    for t in board.root.lists("gr_text"):
        if (t.get("layer", "") or "").endswith("SilkS") and not _hidden(t):
            size, thick = _font(t)
            if size is not None and (size < min_height_mm - 1e-6
                                     or (thick is not None and thick < min_thickness_mm - 1e-6)):
                texts.append(f"'{(t.value(0) or '')[:30]}' {size:g} mm")
    if small:
        f.append(finding(WARN, f"{len(small)} reference(s) below {min_height_mm} mm high or "
                         f"{min_thickness_mm} mm stroke: " + ", ".join(small[:30]),
                         refs=[s.split()[0] for s in small]))
    if texts:
        f.append(finding(WARN, "board text below the minimum: " + "; ".join(texts[:10])))
    if hidden:
        f.append(finding(INFO, f"{len(hidden)} footprint(s) without a reference on silk: "
                         + ", ".join(sorted(hidden, key=_natural)[:40]),
                         refs=sorted(hidden, key=_natural)))
    groups: dict[str, int] = {}
    if drc is not None:
        for v in drc.get("violations", []):
            t = v.get("type", "")
            if t in SILK_DRC or t.startswith("silk"):
                groups[t] = groups.get(t, 0) + 1
        for t, n in sorted(groups.items()):
            f.append(finding(WARN, f"DRC {t}: {n}", type=t, count=n))
    return result("silkscreen", source, f, drc_silk=groups,
                  minimums={"height_mm": min_height_mm, "thickness_mm": min_thickness_mm},
                  **({} if drc is not None else {"note": "DRC not run"}))


def _hidden(node) -> bool:
    if node.get("hide") == "yes" or any(getattr(a, "raw", None) == "hide" for a in node.items):
        return True
    eff = node.find("effects")
    if eff is None:
        return False
    return eff.get("hide") == "yes" or any(getattr(a, "raw", None) == "hide" for a in eff.items)


def _font(node) -> tuple[float | None, float | None]:
    font = node.find_path("effects", "font")
    if font is None:
        return None, None
    size = font.find("size")
    nums = size.nums() if size else []
    thick = font.get_num("thickness")
    return (min(nums) if nums else None), thick


# --- ERC / DRC summaries for the report ------------------------------------------------

def erc_check(report: dict[str, Any]) -> dict[str, Any]:
    counts: dict[tuple[str, str], int] = defaultdict(int)
    for sheet in report.get("sheets", []):
        for v in sheet.get("violations", []):
            counts[(v.get("severity", ""), v.get("type", "?"))] += 1
    f = [finding(FAIL if sev == "error" else WARN, f"ERC {typ}: {n}", type=typ, count=n)
         for (sev, typ), n in sorted(counts.items()) if sev in ("error", "warning")]
    return result("erc", "kicad-cli erc", f)


def drc_check(report: dict[str, Any], source: str) -> tuple[dict[str, Any], dict[str, Any]]:
    counts: dict[tuple[str, str], int] = defaultdict(int)
    for v in report.get("violations", []):
        t = v.get("type", "?")
        if t in SILK_DRC or t.startswith("silk"):
            continue
        counts[(v.get("severity", ""), t)] += 1
    f = [finding(FAIL if sev == "error" else WARN, f"DRC {typ}: {n}", type=typ, count=n)
         for (sev, typ), n in sorted(counts.items()) if sev in ("error", "warning")]
    unrouted = len(report.get("unconnected_items", []))
    if unrouted:
        f.append(finding(FAIL, f"{unrouted} unrouted connection(s)", count=unrouted))
    parity = report.get("schematic_parity", [])
    pf = []
    for v in parity[:MAX_ITEMS]:
        items = "; ".join(i.get("description", "") for i in v.get("items", []))
        pf.append(finding(FAIL if v.get("severity") == "error" else WARN,
                          f"{v.get('description', v.get('type', ''))}: {items}"))
    if len(parity) > MAX_ITEMS:
        pf.append(finding(FAIL, f"… {len(parity) - MAX_ITEMS} more parity issues"))
    return result("drc", source, f), result("parity", source + " --schematic-parity", pf)


def worst(checks: list[dict[str, Any]]) -> str:
    ranks = [_RANK[c["verdict"]] for c in checks]
    if not ranks:
        return UNVERIFIED
    w = max(ranks)
    v = next(k for k, r in _RANK.items() if r == w)
    return v


# --- small helpers ---------------------------------------------------------------------

def _natural(ref: str) -> tuple:
    m = re.match(r"([^\d]*)(\d*)(.*)", ref)
    p, n, rest = m.groups() if m else (ref, "", "")
    return (p, int(n) if n else -1, rest)


def _eng(v: float) -> str:
    for p, s in ((1e6, "M"), (1e3, "k"), (1, ""), (1e-3, "m"), (1e-6, "µ"), (1e-9, "n"),
                 (1e-12, "p")):
        if abs(v) >= p:
            return f"{v / p:.3g}{s}"
    return f"{v:.3g}"
