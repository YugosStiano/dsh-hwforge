"""Net and power-pin discovery for a unit sheet.

Two sources, matching the plan (§6.2):
1. `kicad-cli sch export netlist` gives the authoritative net -> pad mapping;
2. the `.kicad_sch` itself carries each symbol's pin types (power_in, input, ...) in
   `lib_symbols`, which the netlist does not repeat.

Everything here is read-only; the companion window writes unit.json, not KiCad files.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

from .sch import Node, parse, run_cli


# ------------------------------------------------------------------ netlist parsing
def parse_netlist(path: str | Path) -> dict:
    """Parse a `kicad-cli sch export netlist --format kicadsexpr` file."""
    root = parse(Path(path).read_text(encoding="utf-8-sig"))

    components: dict[str, dict] = {}
    for comps in root.find_all("components"):
        for comp in comps.find_all("comp"):
            ref = None
            fields: dict[str, str] = {}
            for child in comp.children:
                if isinstance(child, Node) and child.head == "ref" and child.children:
                    ref = str(child.children[0]).strip('"')
                elif isinstance(child, Node) and child.head == "value" and child.children:
                    fields["value"] = str(child.children[0]).strip('"')
                elif isinstance(child, Node) and child.head == "footprint" and child.children:
                    fields["footprint"] = str(child.children[0]).strip('"')
            if ref:
                components[ref] = fields

    nets: dict[str, list[dict]] = {}
    for nets_node in root.find_all("nets"):
        for net in nets_node.find_all("net"):
            name = None
            pads = []
            for child in net.children:
                if isinstance(child, Node) and child.head == "name" and child.children:
                    name = str(child.children[0]).strip('"')
                elif isinstance(child, Node) and child.head == "node":
                    node: dict[str, str] = {}
                    for field in child.children:
                        if not isinstance(field, Node) or not field.children:
                            continue
                        node[field.head] = str(field.children[0]).strip('"')
                    if node.get("ref"):
                        pads.append(node)
            if name:
                nets[name] = pads
    return {"components": components, "nets": nets}


def unit_nets(netlist: dict, refs: set[str]) -> dict[str, list[dict]]:
    """Only the nets that touch at least one pad of the given refs."""
    out: dict[str, list[dict]] = {}
    for name, pads in netlist["nets"].items():
        hitting = [p for p in pads if p.get("ref") in refs]
        if hitting:
            out[name] = hitting
    return out


def classify_nets(nets: dict[str, list[dict]]) -> dict[str, str]:
    """Rough net class: power / ground / signal, by name and pin type."""
    classes: dict[str, str] = {}
    for name, pads in nets.items():
        lower = name.lower()
        if any(k in lower for k in ("gnd", "ground", "agnd", "dgnd", "pgnd", "earth", "chassis")):
            classes[name] = "ground"
        elif any(k in lower for k in ("+", "vdd", "vcc", "vin", "vout", "3v3", "5v", "12v", "24v", "vbus", "vbatt")):
            classes[name] = "power"
        elif any(str(p.get("pintype", "")).startswith("power") for p in pads):
            classes[name] = "power"
        else:
            classes[name] = "signal"
    return classes


# --------------------------------------------------------------- pin types from sch
def _walk_pins(node: Node, out: list[dict]) -> None:
    """Collect pins from a lib symbol, descending into its `_0_1` / `_1_1` unit sub-symbols."""
    for child in node.children:
        if not isinstance(child, Node):
            continue
        if child.head == "pin":
            pin_type = None
            for token in child.children:
                if isinstance(token, str) and not token.startswith('"'):
                    pin_type = token
                    break
            name = None
            number = None
            for field in child.children:
                if not isinstance(field, Node) or not field.children:
                    continue
                if field.head == "name":
                    name = str(field.children[0]).strip('"')
                elif field.head == "number":
                    number = str(field.children[0]).strip('"')
            if number:
                out.append({"pin": number, "name": name, "type": pin_type})
        elif child.head == "symbol":
            _walk_pins(child, out)


def _lib_pin_types(sch: Node) -> dict[str, list[dict]]:
    """Map lib_id -> [{pin, name, type}] from a parsed schematic's lib_symbols."""
    out: dict[str, list[dict]] = {}
    for lib_symbols in sch.find_all("lib_symbols"):
        for symbol in lib_symbols.find_all("symbol"):
            lib_id = None
            if symbol.children and isinstance(symbol.children[0], str):
                lib_id = symbol.children[0].strip('"')
            if not lib_id:
                continue
            pins: list[dict] = []
            _walk_pins(symbol, pins)
            out[lib_id] = pins
    return out


def symbol_refs(sch_path: str | Path) -> dict[str, dict]:
    """Map reference designator -> {lib_id, value} for symbols placed in a schematic."""
    root = parse(Path(sch_path).read_text(encoding="utf-8-sig"))
    refs: dict[str, dict] = {}
    for symbol in root.find_all("symbol"):
        lib_id = None
        # A placed symbol is `(symbol (lib_id "...") ...)`; a lib_symbols child is
        # `(symbol "Lib:Name" ...)`, where the first token is the name.
        for child in symbol.children:
            if isinstance(child, Node) and child.head == "lib_id" and child.children:
                lib_id = str(child.children[0]).strip('"')
                break
        if lib_id is None and symbol.children and isinstance(symbol.children[0], str):
            continue  # this is a library definition, not a placed instance
        ref = None
        value = None
        for prop in symbol.find_all("property"):
            if len(prop.children) < 2:
                continue
            key = str(prop.children[0]).strip('"')
            val = str(prop.children[1]).strip('"')
            if key == "Reference":
                ref = val
            elif key == "Value":
                value = val
        if ref and not ref.startswith("#FLG"):
            refs[ref] = {"lib_id": lib_id, "value": value}
    return refs


def power_pins(sch_path: str | Path, netlist: dict | None = None) -> list[dict]:
    """Pins that are power inputs on this sheet, with their nets when a netlist is given."""
    root = parse(Path(sch_path).read_text(encoding="utf-8-sig"))
    lib_pins = _lib_pin_types(root)
    refs = symbol_refs(sch_path)

    pin_to_net: dict[tuple[str, str], str] = {}
    if netlist:
        for name, pads in netlist["nets"].items():
            for pad in pads:
                pin_to_net[(pad.get("ref"), pad.get("pin"))] = name

    out = []
    for ref, meta in refs.items():
        for pin in lib_pins.get(meta["lib_id"] or "", []):
            if pin["type"] != "power_in":
                continue
            out.append(
                {
                    "ref": ref,
                    "value": meta.get("value"),
                    "pin": pin["pin"],
                    "pinName": pin["name"],
                    "net": pin_to_net.get((ref, pin["pin"])),
                }
            )
    return out


# -------------------------------------------------------------------- one-shot helper
def discover(cli: str, sch_path: str | Path, out_dir: str | Path, refs: set[str] | None = None) -> dict:
    """Export a netlist, then return the unit's nets, classes and power pins."""
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    net_file = out / "unit.net"
    proc = run_cli(cli, ["sch", "export", "netlist", "--format", "kicadsexpr", "-o", str(net_file), str(sch_path)])
    if not net_file.exists():
        return {"ok": False, "code": proc.returncode, "stderr": (proc.stderr or "")[-600:]}

    netlist = parse_netlist(net_file)
    if refs is None:
        refs = set(symbol_refs(sch_path))
    nets = unit_nets(netlist, refs)
    return {
        "ok": True,
        "refs": sorted(refs),
        "components": {r: netlist["components"][r] for r in refs if r in netlist["components"]},
        "nets": nets,
        "classes": classify_nets(nets),
        "powerPins": power_pins(sch_path, netlist),
        "file": str(net_file),
    }


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(prog="hwforge.nets", description="单元网络/电源脚识别")
    parser.add_argument("sch")
    parser.add_argument("--cli", required=True)
    parser.add_argument("--out", default="hw/backup")
    parser.add_argument("--refs", default="", help="逗号分隔的位号，省略则用本页全部符号")
    args = parser.parse_args()

    refs = {r.strip() for r in args.refs.split(",") if r.strip()} or None
    print(json.dumps(discover(args.cli, args.sch, args.out, refs), ensure_ascii=False, indent=2))
