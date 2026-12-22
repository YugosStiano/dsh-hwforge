"""Board snapshot and IPC helpers for the HWF PCB plugin.

kiPy speaks protobuf over the named pipe; every geometry value is nanometres, so this
module converts at the boundary and keeps millimetres everywhere above it.
"""

from __future__ import annotations

import re
import sys
from dataclasses import dataclass, field
from typing import Iterable

from kipy.board_types import BoardLayer
from kipy.geometry import Vector2
from kipy.util.units import from_mm, to_mm

_LOGGED: set[str] = set()


def log_once(message: str) -> None:
    """Report a non-fatal IPC surprise once, without spamming the console."""
    if message in _LOGGED:
        return
    _LOGGED.add(message)
    print(f"[HWF] {message}", file=sys.stderr)

COPPER_LAYERS = ("F.Cu", "In1.Cu", "In2.Cu", "B.Cu")


from .boardinfo import BoardInfo  # noqa: F401  (shared with the file-based reader)


def connect(socket_path: str | None = None):
    """Return (KiCad client, Board) for the instance pcbnew exposes over IPC.

    With several KiCad instances running, only the first owns the default ``api.sock``;
    the others create their own under their temp directory. Pass ``socket_path`` (or set
    ``HWF_KICAD_SOCKET``) to target a specific instance.
    """
    import os

    from kipy import KiCad

    path = socket_path or os.environ.get("HWF_KICAD_SOCKET")
    kicad = KiCad(socket_path=f"ipc://{path}") if path else KiCad()
    return kicad, kicad.get_board()


def layer_of(board, name: str) -> int:
    return board.get_layer_by_name(name)


def layer_name(layer: int) -> str:
    """BL_F_Cu -> F.Cu, BL_In1_Cu -> In1.Cu, BL_Edge_Cuts -> Edge.Cuts."""
    raw = BoardLayer.Name(layer) if isinstance(layer, int) else str(layer)
    if raw.startswith("BL_"):
        raw = raw[3:]
    if raw.endswith("_Cu"):
        raw = raw[: -len("_Cu")] + ".Cu"
    elif raw.endswith("_SilkS"):
        raw = raw[: -len("_SilkS")] + ".SilkS"
    return raw.replace("_", ".")


def mm_vec(point: Vector2) -> tuple[float, float]:
    return (round(to_mm(point.x), 4), round(to_mm(point.y), 4))


def _bounds_of(items: Iterable[tuple[float, float]]) -> tuple[float, float, float, float] | None:
    xs = [p[0] for p in items]
    ys = [p[1] for p in items]
    if not xs:
        return None
    return (min(xs), min(ys), max(xs), max(ys))


def _robust_bounds(
    items: Iterable[tuple[float, float]], limit_mm: float = 400.0
) -> tuple[float, float, float, float] | None:
    """Bounds that ignore stray graphics: clip the tails when the raw span explodes."""
    points = list(items)
    if not points:
        return None
    raw = _bounds_of(points)
    assert raw is not None
    if raw[2] - raw[0] <= limit_mm and raw[3] - raw[1] <= limit_mm:
        return raw
    xs = sorted(p[0] for p in points)
    ys = sorted(p[1] for p in points)
    cut = max(1, len(points) // 50)
    return (xs[cut], ys[cut], xs[-1 - cut], ys[-1 - cut])


def board_bounds(board, info: "BoardInfo | None" = None) -> tuple[float, float, float, float]:
    """Prefer the Edge.Cuts outline; fall back to everything on the board."""
    edge = board.get_layer_by_name("Edge.Cuts")
    points: list[tuple[float, float]] = []
    try:
        for shape in board.get_shapes():
            if shape.layer != edge:
                continue
            for attr in ("start", "end", "center", "top_left", "bottom_right"):
                value = getattr(shape, attr, None)
                if value is not None:
                    points.append(mm_vec(value))
    except Exception:  # noqa: BLE001
        pass
    bounds = _robust_bounds(points)
    if bounds:
        return bounds

    # No outline: union of pads/tracks with a margin.
    points = []
    for pad in info.pads if info else []:
        points.append((pad["x"], pad["y"]))
    for track in info.tracks if info else []:
        points.append((track["x1"], track["y1"]))
        points.append((track["x2"], track["y2"]))
    bounds = _robust_bounds(points)
    if bounds:
        x0, y0, x1, y1 = bounds
        return (x0 - 5, y0 - 5, x1 + 5, y1 + 5)
    return (0.0, 0.0, 100.0, 80.0)


def _side_of(pad) -> str:
    """F / B / TH from the pad stack layer list."""
    try:
        names = [layer_name(layer) for layer in getattr(pad.padstack, "layers", []) or []]
    except Exception:  # noqa: BLE001
        return "TH"
    front = any(name.startswith("F.") for name in names)
    back = any(name.startswith("B.") for name in names)
    if front and back:
        return "TH"
    if front:
        return "F"
    if back:
        return "B"
    return "TH"


def _pad_angle(pad) -> float:
    """Pad rotation in degrees from the pad stack proto."""
    try:
        value = pad.padstack.proto.angle.value_degrees
        return float(value) % 360.0
    except Exception:  # noqa: BLE001
        return 0.0


def _ref_of(item) -> str:
    """Reference designator across kipy versions (BoardText carries .value)."""
    try:
        field = getattr(item, "reference_field", None)
        if field is not None:
            value = getattr(field, "value", None)
            if isinstance(value, str) and value:
                return value
            match = re.search(r"value=([^,\)]+)", str(field))
            if match:
                return match.group(1).strip()
    except Exception:  # noqa: BLE001
        pass
    return ""


def _shape_polylines(shape) -> list[list[tuple[float, float]]]:
    """Best-effort outline polylines (mm) for any kipy board shape."""
    out: list[list[tuple[float, float]]] = []

    def point(value):
        return mm_vec(value)

    start = getattr(shape, "start", None)
    end = getattr(shape, "end", None)
    if start is not None and end is not None:
        return [[point(start), point(end)]]

    corners = getattr(shape, "corners", None)
    if corners:
        try:
            points = [point(corner) for corner in corners]
            if len(points) >= 2:
                out.append(points + [points[0]])
                return out
        except Exception:  # noqa: BLE001
            pass

    for attr in ("outline", "polygon", "points", "polyline"):
        value = getattr(shape, attr, None)
        if value is None:
            continue
        nodes = getattr(value, "nodes", None)
        if nodes:
            try:
                points = [point(getattr(node, "point", node)) for node in nodes]
                if len(points) >= 2:
                    out.append(points)
                    return out
            except Exception:  # noqa: BLE001
                pass
        try:
            points = [point(item) for item in value]
            if len(points) >= 2:
                out.append(points)
                return out
        except Exception:  # noqa: BLE001
            continue

    center = getattr(shape, "center", None)
    radius = getattr(shape, "radius", None)
    if center is not None and radius is not None:
        cx, cy = point(center)
        r = to_mm(radius)
        out.append([(cx - r, cy - r), (cx + r, cy - r), (cx + r, cy + r), (cx - r, cy + r), (cx - r, cy - r)])
    return out


def _shape_layer(shape) -> str:
    try:
        return layer_name(shape.layer)
    except Exception:  # noqa: BLE001
        return ""


def snapshot(board, with_geometry: bool = True) -> BoardInfo:
    info = BoardInfo(name=board.name)
    try:
        info.layers = [layer_name(layer) for layer in board.get_enabled_layers()]
    except Exception:  # noqa: BLE001
        info.layers = ["F.Cu", "B.Cu"]

    def each(getter, handler, label: str) -> None:
        try:
            items = getter()
        except Exception as exc:  # noqa: BLE001
            log_once(f"读取 {label} 失败：{exc}")
            return
        for item in items:
            try:
                handler(item)
            except Exception as exc:  # noqa: BLE001
                log_once(f"处理 {label} 项失败：{exc}")

    if with_geometry:
        def on_track(track):
            x1, y1 = mm_vec(track.start)
            x2, y2 = mm_vec(track.end)
            info.tracks.append(
                {
                    "x1": x1, "y1": y1, "x2": x2, "y2": y2,
                    "width": round(to_mm(track.width), 3),
                    "layer": layer_name(track.layer),
                    "net": track.net.name if track.net else "",
                }
            )

        def on_via(via):
            x, y = mm_vec(via.position)
            info.vias.append({"x": x, "y": y, "net": via.net.name if via.net else ""})

        def on_pad(pad):
            x, y = mm_vec(pad.position)
            width = height = None
            shape = None
            rounding = None
            try:
                copper = list(getattr(pad.padstack, "copper_layers", []) or [])
                first = copper[0] if copper else None
                if first is not None:
                    box = getattr(first, "size", None)
                    if box is not None:
                        width, height = round(to_mm(box.x), 3), round(to_mm(box.y), 3)
                    raw = getattr(first, "shape", None)
                    if raw is not None:
                        try:
                            from kipy.board_types import PadStackShape

                            shape = PadStackShape.Name(raw) if isinstance(raw, int) else str(raw)
                        except Exception:  # noqa: BLE001
                            shape = str(raw)
                    rounding = getattr(first, "corner_rounding_ratio", None)
            except Exception as exc:  # noqa: BLE001
                log_once(f"读取焊盘尺寸失败：{exc}")
            info.pads.append(
                {
                    "x": x, "y": y, "w": width, "h": height, "shape": shape, "rounding": rounding,
                    "side": _side_of(pad),
                    "angle": _pad_angle(pad),
                    "number": getattr(pad, "number", ""),
                    "net": pad.net.name if getattr(pad, "net", None) else "",
                    "footprint": _ref_of(getattr(pad, "parent", None)),
                }
            )

        def on_footprint(fp):
            x, y = mm_vec(fp.position)
            side, silk = "F", []
            try:
                side = "B" if _shape_layer(fp).startswith("B.") else "F"
                shapes = list(getattr(getattr(fp, "definition", None), "shapes", []) or [])
                for shape in shapes:
                    layer = _shape_layer(shape)
                    if "SilkS" not in layer:
                        continue
                    for polyline in _shape_polylines(shape):
                        silk.append({"layer": layer, "points": polyline})
            except Exception as exc:  # noqa: BLE001
                # 丝印只是预览用；拿不到就画个位置，别让整块板读不出来
                log_once(f"读取封装丝印失败：{exc}")
                silk = []
            info.footprints.append({"ref": _ref_of(fp), "x": x, "y": y, "side": side, "silk": silk})

        def on_zone(zone):
            net = ""
            try:
                if getattr(zone, "net", None) is not None:
                    net = zone.net.name
            except Exception:  # noqa: BLE001
                net = ""
            layers = []
            try:
                layers = [layer_name(l) for l in zone.layers]
            except Exception:  # noqa: BLE001
                layers = []
            polygons: list[dict] = []
            try:
                fills = zone.filled_polygons
                entries = fills.items() if hasattr(fills, "items") else []
                for layer_code, outlines in entries:
                    try:
                        layer = layer_name(layer_code)
                    except Exception:  # noqa: BLE001
                        layer = ""
                    group = outlines if isinstance(outlines, (list, tuple)) else [outlines]
                    for item in group:
                        nodes = getattr(item, "nodes", None)
                        if not nodes:
                            inner = getattr(item, "outline", None)
                            nodes = getattr(inner, "nodes", None) if inner is not None else None
                        if not nodes:
                            continue
                        step = max(1, len(nodes) // 600)
                        points = [
                            mm_vec(getattr(node, "point", node))
                            for node in nodes[::step]
                        ]
                        if len(points) >= 3:
                            polygons.append({"layer": layer, "points": points})
                        if len(polygons) >= 3:
                            break
            except Exception as exc:  # noqa: BLE001
                log_once(f"读取铺铜失败：{exc}")
            info.zones.append({"net": net, "layers": layers, "polygons": polygons})

        def on_shape(shape):
            layer = _shape_layer(shape)
            if layer != "Edge.Cuts":
                return
            for polyline in _shape_polylines(shape):
                info.outline.append(polyline)

        each(board.get_tracks, on_track, "tracks")
        each(board.get_vias, on_via, "vias")
        each(board.get_pads, on_pad, "pads")
        each(board.get_footprints, on_footprint, "footprints")
        each(board.get_zones, on_zone, "zones")
        each(board.get_shapes, on_shape, "shapes")

    info.bounds = board_bounds(board, info)
    return info


def apply_and_commit(kicad, board, items, message: str) -> list:
    """Create items inside one transaction so a single undo reverts the batch."""
    commit = board.begin_commit()
    created = board.create_items(list(items)) if items else []
    board.push_commit(commit, message)
    return created


def track(kicad, board, net, layer: int, start_mm: tuple[float, float], end_mm: tuple[float, float], width_mm: float):
    from kipy.board_types import Track

    item = Track()
    item.start = Vector2.from_xy_mm(*start_mm)
    item.end = Vector2.from_xy_mm(*end_mm)
    item.width = from_mm(width_mm)
    item.layer = layer
    item.net = net
    return item


def via(kicad, board, net, position_mm: tuple[float, float], diameter_mm: float = 0.6, drill_mm: float = 0.3):
    from kipy.board_types import Via

    item = Via()
    item.position = Vector2.from_xy_mm(*position_mm)
    item.net = net
    try:
        stack = item.padstack
        if stack is not None and stack.diameter is not None:
            stack.diameter = Vector2.from_xy_mm(diameter_mm, diameter_mm)
            stack.drill = Vector2.from_xy_mm(drill_mm, drill_mm)
    except Exception:  # noqa: BLE001
        pass
    return item


def rect(kicad, board, layer: int, top_left_mm: tuple[float, float], bottom_right_mm: tuple[float, float]):
    from kipy.board_types import BoardRectangle

    item = BoardRectangle()
    item.top_left = Vector2.from_xy_mm(*top_left_mm)
    item.bottom_right = Vector2.from_xy_mm(*bottom_right_mm)
    item.layer = layer
    return item


def text(kicad, board, layer: int, position_mm: tuple[float, float], value: str):
    from kipy.board_types import BoardText

    item = BoardText()
    item.value = value
    item.position = Vector2.from_xy_mm(*position_mm)
    item.layer = layer
    return item


def name_of_net(board, name: str):
    """Resolve a net by name; kipy creates one when the name is unknown."""
    for net in board.get_nets():
        if net.name == name:
            return net
    from kipy.board_types import Net

    net = Net()
    net.name = name
    return net
