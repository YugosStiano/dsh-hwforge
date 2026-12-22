"""Read and write `.kicad_pcb` directly (offline path).

The live path uses IPC (kipy) and is preferred when pcbnew is reachable. This module is
the fallback for batch work: it parses the board into the same `BoardInfo` shape the
router consumes, and appends tracks / vias / region graphics as plain s-expressions.

It never rewrites existing geometry: only inserts new nodes at the end of the board
document, so a failed run cannot corrupt the original items.
"""

from __future__ import annotations

import math
import uuid
from pathlib import Path

from hwforge.sch import Node, parse

from .boardinfo import BoardInfo

NO_BOM = "utf-8"


# --------------------------------------------------------------------------- helpers
def _num(node: Node | None, index: int = 0, default: float = 0.0) -> float:
    if node is None or len(node.children) <= index:
        return default
    try:
        return float(str(node.children[index]))
    except (TypeError, ValueError):
        return default


def _str(node: Node | None, index: int = 0, default: str = "") -> str:
    if node is None or len(node.children) <= index:
        return default
    return str(node.children[index]).strip('"')


def _child(node: Node, head: str) -> Node | None:
    for child in node.children:
        if isinstance(child, Node) and child.head == head:
            return child
    return None


def _net_of(node: Node | None, net_names: dict[str, str]) -> str:
    """Resolve a `(net ...)` reference for both the numbered and the inline-name formats."""
    if node is None:
        return ""
    raw = _str(node, 0)
    if not raw:
        return ""
    return net_names.get(raw, raw)


def _xy(node: Node | None) -> tuple[float, float]:
    if node is None:
        return (0.0, 0.0)
    return (_num(node, 0), _num(node, 1))


def _rotate(x: float, y: float, degrees: float) -> tuple[float, float]:
    if not degrees:
        return (x, y)
    rad = math.radians(degrees)
    cos, sin = math.cos(rad), math.sin(rad)
    return (x * cos + y * sin, -x * sin + y * cos)


# ----------------------------------------------------------------------------- read
def read_board(path: str | Path) -> tuple[BoardInfo, Node, str]:
    text = Path(path).read_text(encoding=NO_BOM)
    root = parse(text)
    info = BoardInfo(name=Path(path).name)

    layers: list[str] = []
    layers_node = _child(root, "layers")
    if layers_node:
        for entry in layers_node.children:
            # each entry is `(0 "F.Cu" signal)`: the head is the layer number
            if isinstance(entry, Node) and entry.children:
                layers.append(_str(entry, 0))
    info.layers = [name for name in layers if name in ("F.Cu", "In1.Cu", "In2.Cu", "In3.Cu", "In4.Cu", "B.Cu")]

    # KiCad <=7 keeps a numeric net table `(net 3 "GND")` and refers to nets by code;
    # KiCad 8+ writes the name inline `(net "GND")` and has no table at all.
    net_names: dict[str, str] = {}
    for net in root.find_all("net"):
        code = _str(net, 0)
        if code.lstrip("-").isdigit():
            net_names[code] = _str(net, 1)

    for session in root.find_all("segment"):
        start = _xy(_child(session, "start"))
        end = _xy(_child(session, "end"))
        info.tracks.append(
            {
                "x1": round(start[0], 4), "y1": round(start[1], 4),
                "x2": round(end[0], 4), "y2": round(end[1], 4),
                "width": _num(_child(session, "width"), 0, 0.25),
                "layer": _str(_child(session, "layer")),
                "net": _net_of(_child(session, "net"), net_names),
            }
        )

    for via in root.find_all("via"):
        x, y = _xy(_child(via, "at"))
        info.vias.append({"x": round(x, 4), "y": round(y, 4), "net": _net_of(_child(via, "net"), net_names)})

    # Copper pours: keep both the outline polygons and the last fill (the fill is what DRC
    # really sees, and it is what the preview should draw).
    def _points(node) -> list[tuple[float, float]]:
        out: list[tuple[float, float]] = []
        for child in node.children:
            if isinstance(child, Node) and child.head in ("xy", "xy1"):
                out.append((_num(child, 0), _num(child, 1)))
        return out

    for zone in root.find_all("zone"):
        net = _net_of(_child(zone, "net"), net_names) or _str(_child(zone, "net_name"))
        layer_node = _child(zone, "layer")
        base_layer = _str(layer_node, 0) if layer_node is not None else ""
        polygons: list[dict] = []
        for filled in zone.find_all("filled_polygon"):
            pts_node = _child(filled, "pts")
            points = _points(pts_node) if pts_node is not None else []
            if len(points) >= 3:
                polygons.append({"layer": _str(_child(filled, "layer")) or base_layer, "points": points})
        if not polygons:
            for poly in zone.find_all("polygon"):
                pts_node = _child(poly, "pts")
                points = _points(pts_node) if pts_node is not None else []
                if len(points) >= 3:
                    polygons.append({"layer": base_layer, "points": points})
        if polygons:
            info.zones.append({"net": net, "layer": base_layer, "polygons": polygons})

    for footprint in root.find_all("footprint"):
        fx, fy = _xy(_child(footprint, "at"))
        angle = _num(_child(footprint, "at"), 2, 0.0)
        ref = ""
        for prop in footprint.find_all("property"):
            if _str(prop, 0) == "Reference":
                ref = _str(prop, 1)
        for fp_text in footprint.find_all("fp_text"):
            if _str(fp_text, 0) == "reference":
                ref = _str(fp_text, 1)
        silk = []
        for fp_line in footprint.find_all("fp_line"):
            layer = _str(_child(fp_line, "layer"))
            if "SilkS" not in layer:
                continue
            sx, sy = _xy(_child(fp_line, "start"))
            ex, ey = _xy(_child(fp_line, "end"))
            silk.append({"layer": layer, "points": [[round(sx, 2), round(sy, 2)], [round(ex, 2), round(ey, 2)]]})
        for fp_rect in footprint.find_all("fp_rect"):
            layer = _str(_child(fp_rect, "layer"))
            if "SilkS" not in layer:
                continue
            sx, sy = _xy(_child(fp_rect, "start"))
            ex, ey = _xy(_child(fp_rect, "end"))
            silk.append({"layer": layer, "points": [
                [round(sx, 2), round(sy, 2)], [round(ex, 2), round(sy, 2)],
                [round(ex, 2), round(ey, 2)], [round(sx, 2), round(ey, 2)], [round(sx, 2), round(sy, 2)],
            ]})
        info.footprints.append({"ref": ref, "x": round(fx, 3), "y": round(fy, 3), "silk": silk})
        for pad in footprint.find_all("pad"):
            px, py = _xy(_child(pad, "at"))
            dx, dy = _rotate(px, py, angle)
            size = _child(pad, "size")
            w = _num(size, 0, 0.8)
            h = _num(size, 1, w)
            net_code = ""
            net_node = _child(pad, "net")
            if net_node is not None:
                net_code = _str(net_node, 0)
            pad_angle = _num(_child(pad, "at"), 2, 0.0)
            layers_node = _child(pad, "layers")
            layers = []
            if layers_node is not None:
                layers = [_str(layers_node, index) for index in range(len(layers_node.children))]
            shape_node = _child(pad, "shape")
            if shape_node is not None:
                shape = _str(shape_node, 0).lower()
            else:
                # KiCad omits the default shape: SMD pads are rectangular, TH pads round.
                shape = "roundrect" if (layers and not all(name.startswith("B.") for name in layers)) else "circle"
            front = any(name.startswith("F.") for name in layers)
            back = any(name.startswith("B.") for name in layers)
            side = "TH" if (front and back) else ("F" if front else ("B" if back else "TH"))
            info.pads.append(
                {
                    "x": round(fx + dx, 4), "y": round(fy + dy, 4),
                    "size": round(max(w, h), 3),
                    "w": round(w, 3), "h": round(h, 3),
                    "shape": shape,
                    "angle": round((pad_angle + angle) % 360, 1),
                    "side": side,
                    "number": _str(pad, 0),
                    "net": _net_of(net_node, net_names),
                    "footprint": ref,
                }
            )

    # outline
    xs: list[float] = []
    ys: list[float] = []
    for head in ("gr_rect", "gr_line", "gr_arc", "gr_poly"):
        for shape in root.find_all(head):
            layer = _str(_child(shape, "layer"))
            if layer != "Edge.Cuts":
                continue
            if head == "gr_rect":
                x0, y0 = _xy(_child(shape, "start"))
                x1, y1 = _xy(_child(shape, "end"))
                xs += [x0, x1]
                ys += [y0, y1]
            else:
                for point in (_child(shape, "start"), _child(shape, "end"), _child(shape, "mid")):
                    if point is not None:
                        px, py = _xy(point)
                        xs.append(px)
                        ys.append(py)
    if xs:
        info.bounds = (min(xs), min(ys), max(xs), max(ys))
    elif info.tracks or info.pads:
        tx = [t["x1"] for t in info.tracks] + [t["x2"] for t in info.tracks] + [p["x"] for p in info.pads]
        ty = [t["y1"] for t in info.tracks] + [t["y2"] for t in info.tracks] + [p["y"] for p in info.pads]
        info.bounds = (min(tx) - 5, min(ty) - 5, max(tx) + 5, max(ty) + 5)
    else:
        info.bounds = (0.0, 0.0, 100.0, 80.0)

    return info, root, text


# ---------------------------------------------------------------------------- write
def _net_code(root: Node, net_name: str) -> tuple[int, str]:
    """Return (code, name) for a net, appending a `(net ...)` declaration when new."""
    for net in root.find_all("net"):
        if _str(net, 1) == net_name:
            return (int(_num(net, 0)), net_name)
    codes = [int(_num(net, 0)) for net in root.find_all("net") if str(net.children[0]).lstrip("-").isdigit()]
    code = (max(codes) if codes else 0) + 1
    return (code, net_name)


def _insert_blocks(text: str, blocks: list[str]) -> str:
    if not blocks:
        return text
    idx = text.rstrip().rfind(")")
    return text[:idx] + "\n".join(blocks) + "\n" + text[idx:]


def segment_block(net_name: str, layer: str, x1: float, y1: float, x2: float, y2: float, width: float) -> str:
    return (
        f"\t(segment\n\t\t(start {x1:g} {y1:g})\n\t\t(end {x2:g} {y2:g})\n"
        f"\t\t(width {width:g})\n\t\t(layer \"{layer}\")\n\t\t(net \"{net_name}\")\n"
        f'\t\t(uuid "{uuid.uuid4()}")\n\t)'
    )


def via_block(net_name: str, x: float, y: float, size: float = 0.6, drill: float = 0.3, layers: tuple[str, str] = ("F.Cu", "B.Cu")) -> str:
    return (
        f"\t(via\n\t\t(at {x:g} {y:g})\n\t\t(size {size:g})\n\t\t(drill {drill:g})\n"
        f"\t\t(layers \"{layers[0]}\" \"{layers[1]}\")\n\t\t(net \"{net_name}\")\n"
        f'\t\t(uuid "{uuid.uuid4()}")\n\t)'
    )


def rect_block(layer: str, x0: float, y0: float, x1: float, y1: float, width: float = 0.1) -> str:
    return (
        f"\t(gr_rect\n\t\t(start {x0:g} {y0:g})\n\t\t(end {x1:g} {y1:g})\n"
        f"\t\t(stroke\n\t\t\t(width {width:g})\n\t\t\t(type solid)\n\t\t)\n"
        f"\t\t(fill none)\n\t\t(layer \"{layer}\")\n\t\t(uuid \"{uuid.uuid4()}\")\n\t)"
    )


def polygon_block(layer: str, points: list[tuple[float, float]], width: float = 0.1) -> str:
    pts = "\n".join(f"\t\t\t(xy {x:g} {y:g})" for x, y in points)
    return (
        "\t(gr_poly\n\t\t(pts\n"
        f"{pts}\n"
        "\t\t)\n"
        f"\t\t(stroke\n\t\t\t(width {width:g})\n\t\t\t(type solid)\n\t\t)\n"
        "\t\t(fill none)\n"
        f"\t\t(layer \"{layer}\")\n\t\t(uuid \"{uuid.uuid4()}\")\n\t)"
    )


def text_block(layer: str, x: float, y: float, value: str, size: float = 1.0) -> str:
    escaped = value.replace('"', '\\"')
    return (
        f'\t(gr_text "{escaped}"\n\t\t(at {x:g} {y:g})\n\t\t(layer "{layer}")\n'
        f'\t\t(uuid "{uuid.uuid4()}")\n\t\t(effects\n\t\t\t(font\n\t\t\t\t(size {size:g} {size:g})\n'
        f"\t\t\t\t(thickness {size / 8:g})\n\t\t\t)\n\t\t)\n\t)"
    )


def apply_tracks(path: str | Path, net_name: str, segments: list[dict], vias: list[tuple[float, float]], width: float) -> dict:
    """Append routed tracks/vias to the board file; returns what was written."""
    board_path = Path(path)
    info, root, text = read_board(board_path)

    blocks: list[str] = []
    for segment in segments:
        blocks.append(
            segment_block(
                net_name, segment["layer"], segment["x1"], segment["y1"], segment["x2"], segment["y2"],
                segment.get("width", width),
            )
        )
    for x, y in vias:
        blocks.append(via_block(net_name, x, y))

    new_text = _insert_blocks(text, blocks)
    board_path.write_text(new_text, encoding=NO_BOM)
    return {"net": net_name, "segments": len(segments), "vias": len(vias), "file": str(board_path)}


def zone_block(net_name: str, layer: str, x0: float, y0: float, x1: float, y1: float,
               clearance: float = 0.3, priority: int = 1) -> str:
    return (
        "\t(zone\n"
        f"\t\t(net \"{net_name}\")\n"
        f"\t\t(layer \"{layer}\")\n\t\t(priority {priority})\n\t\t(uuid \"{uuid.uuid4()}\")\n"
        "\t\t(hatch edge 0.5)\n"
        "\t\t(min_thickness 0.25)\n"
        f"\t\t(connect_pads yes\n\t\t\t(clearance {clearance:g})\n\t\t)\n"
        "\t\t(fill yes\n\t\t\t(thermal_gap 0.5)\n\t\t\t(thermal_bridge_width 0.5)\n\t\t)\n"
        "\t\t(polygon\n\t\t\t(pts\n"
        f"\t\t\t\t(xy {x0:g} {y0:g})\n\t\t\t\t(xy {x1:g} {y0:g})\n"
        f"\t\t\t\t(xy {x1:g} {y1:g})\n\t\t\t\t(xy {x0:g} {y1:g})\n"
        "\t\t\t)\n\t\t)\n\t)"
    )


def apply_pour(path: str | Path, net_name: str, layers: list[str], x0: float, y0: float, x1: float, y1: float) -> dict:
    board_path = Path(path)
    info, root, text = read_board(board_path)

    # Skip layers that already carry a zone for this net; KiCad rejects two fills with
    # the same priority on one layer (zones_intersect).
    existing: set[tuple[str, str]] = set()
    for zone in root.find_all("zone"):
        layer_node = _child(zone, "layer")
        name_node = _child(zone, "net") or _child(zone, "net_name")
        if layer_node is not None and name_node is not None:
            existing.add((_str(layer_node, 0), _str(name_node, 0)))

    blocks: list[str] = []
    added = [layer for layer in layers if (layer, net_name) not in existing]
    for index, layer in enumerate(added):
        blocks.append(zone_block(net_name, layer, x0, y0, x1, y1, priority=index + 1))
    if blocks:
        board_path.write_text(_insert_blocks(text, blocks), encoding=NO_BOM)
    return {
        "net": net_name,
        "added": added,
        "skipped": [layer for layer in layers if (layer, net_name) in existing],
        "zones": len(added),
        "file": str(board_path),
    }


def line_block(layer: str, x1: float, y1: float, x2: float, y2: float, width: float = 0.1) -> str:
    return (
        f"\t(gr_line\n\t\t(start {x1:g} {y1:g})\n\t\t(end {x2:g} {y2:g})\n"
        f"\t\t(stroke\n\t\t\t(width {width:g})\n\t\t\t(type solid)\n\t\t)\n"
        f"\t\t(layer \"{layer}\")\n\t\t(uuid \"{uuid.uuid4()}\")\n\t)"
    )


def apply_guides(path: str | Path, guides: list[dict], layer: str = "Dwgs.User") -> dict:
    """Draw guide polylines + a label with net/width/notes."""
    board_path = Path(path)
    info, root, text = read_board(board_path)
    blocks: list[str] = []
    drawn = 0
    for guide in guides:
        points = guide.get("points") or []
        for start, end in zip(points, points[1:]):
            blocks.append(line_block(layer, float(start[0]), float(start[1]), float(end[0]), float(end[1])))
        drawn += 1
        if points:
            label = f"HWF:{guide.get('net', '?')} {guide.get('widthMm', '?')}mm"
            if guide.get("notes"):
                label += f" {str(guide['notes'])[:32]}"
            blocks.append(text_block(layer, float(points[0][0]), float(points[0][1]) - 1.2, label))
    board_path.write_text(_insert_blocks(text, blocks), encoding=NO_BOM)
    return {"guides": drawn, "layer": layer, "file": str(board_path)}


def apply_regions(path: str | Path, regions: list[dict], layer: str = "Dwgs.User") -> dict:
    board_path = Path(path)
    info, root, text = read_board(board_path)
    blocks: list[str] = []
    polygons = 0
    rects = 0
    for region in regions:
        points = region.get("polygon") or []
        if points:
            blocks.append(polygon_block(layer, [(float(x), float(y)) for x, y in points]))
            polygons += 1
            label_at = points[0]
        else:
            rect = region.get("rect") or {}
            if not rect:
                continue
            x, y, w, h = rect.get("x", 0), rect.get("y", 0), rect.get("w", 0), rect.get("h", 0)
            blocks.append(rect_block(layer, x, y, x + w, y + h))
            rects += 1
            label_at = (x, y)
        label = f"HWF:{region.get('unitId') or region.get('id')}"
        if region.get("notes"):
            label += f" {str(region['notes'])[:40]}"
        blocks.append(text_block(layer, float(label_at[0]), float(label_at[1]) - 1.2, label))
    board_path.write_text(_insert_blocks(text, blocks), encoding=NO_BOM)
    return {"polygons": polygons, "rects": rects, "layer": layer, "file": str(board_path)}
