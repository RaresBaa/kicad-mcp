"""Parse kicad-cli's KiCad S-expression netlist: the authoritative schematic connectivity."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from ..backends import sexpr


@dataclass
class Node:
    ref: str
    pin: str
    pin_function: str
    pin_type: str


@dataclass
class Net:
    code: str
    name: str
    nodes: list[Node] = field(default_factory=list)


@dataclass
class Component:
    ref: str
    value: str
    footprint: str
    lib: str
    part: str
    fields: dict[str, str]
    sheet: str
    dnp: bool
    exclude_from_board: bool
    exclude_from_bom: bool = False
    # Board footprint path: sheet UUIDs then the symbol's (first unit) UUID.
    path: list[str] = field(default_factory=list)
    unit_uuids: list[str] = field(default_factory=list)
    sheet_file: str = ""
    # Only the symbol's own fields; `fields` also holds netlist properties.
    symbol_fields: dict[str, str] = field(default_factory=dict)


@dataclass
class Netlist:
    components: dict[str, Component]
    nets: dict[str, Net]

    def pin_net(self, ref: str, pin: str) -> Net | None:
        for net in self.nets.values():
            if any(n.ref == ref and n.pin == pin for n in net.nodes):
                return net
        return None

    def pins_of(self, ref: str) -> dict[str, str]:
        """pin number -> net name for one component."""
        out = {}
        for net in self.nets.values():
            for n in net.nodes:
                if n.ref == ref:
                    out[n.pin] = net.name
        return out

    def net_summary(self, net: Net) -> dict[str, Any]:
        return {"name": net.name, "pins": [f"{n.ref}.{n.pin}" for n in net.nodes]}


def parse_netlist(text: str) -> Netlist:
    root = sexpr.parse(text).root
    comps: dict[str, Component] = {}
    comp_list = root.find("components")
    for c in comp_list.lists("comp") if comp_list else []:
        libsource = c.find("libsource")
        fields: dict[str, str] = {}
        own: dict[str, str] = {}
        fl = c.find("fields")
        if fl:
            fields = {f.get("name", "") or "": f.value(0, "") or "" for f in fl.lists("field")}
        own = dict(fields)
        for prop in c.lists("property"):
            fields.setdefault(prop.get("name", "") or "", prop.get("value", "") or "")
        sheet = c.find("sheetpath")
        props = {p.get("name"): p.get("value") for p in c.lists("property")}
        sheet_ids = [x for x in (sheet.get("tstamps", "/") if sheet else "/").split("/") if x]
        ts = c.find("tstamps")
        units = [v for v in ts.values() if v] if ts else []
        comps[c.get("ref", "") or ""] = Component(
            ref=c.get("ref", "") or "", value=c.get("value", "") or "",
            footprint=c.get("footprint", "") or "",
            lib=libsource.get("lib", "") if libsource else "",
            part=libsource.get("part", "") if libsource else "",
            fields=fields, sheet=sheet.get("names", "/") if sheet else "/",
            dnp="dnp" in props, exclude_from_board="exclude_from_board" in props,
            exclude_from_bom="exclude_from_bom" in props,
            path=sheet_ids + units[:1], unit_uuids=units,
            sheet_file=props.get("Sheetfile") or "", symbol_fields=own,
        )
    nets: dict[str, Net] = {}
    net_list = root.find("nets")
    for n in net_list.lists("net") if net_list else []:
        net = Net(code=n.get("code", "") or "", name=n.get("name", "") or "")
        for node in n.lists("node"):
            net.nodes.append(Node(node.get("ref", "") or "", node.get("pin", "") or "",
                                  node.get("pinfunction", "") or "",
                                  node.get("pintype", "") or ""))
        nets[net.name] = net
    return Netlist(comps, nets)
