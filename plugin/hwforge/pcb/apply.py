"""Apply HWF geometry to the live board: regions, guides, routed tracks and zones.

Every public function mutates kiPy objects only; the caller decides when to commit, so a
whole batch (all regions, or one routed net) lands as a single undo step.
"""

from __future__ import annotations

from . import model
from .router import RouteResult


def _layer(board, name: str) -> int:
    return board.get_layer_by_name(name)


def region_items(board, regions: list[dict], layer_name: str = "User.Drawings") -> list:
    """Region outlines (polygon or rectangle) + notes label on a user layer."""
    layer = _layer(board, layer_name)
    items = []
    for region in regions:
        points = region.get("polygon") or []
        if points:
            item = polygon(board, layer, [(float(x), float(y)) for x, y in points])
            if item is not None:
                items.append(item)
            label_at = (float(points[0][0]), float(points[0][1]))
        else:
            rect = region.get("rect") or {}
            if not rect:
                continue
            x, y, w, h = rect.get("x", 0), rect.get("y", 0), rect.get("w", 0), rect.get("h", 0)
            items.append(model.rect(None, board, layer, (x, y), (x + w, y + h)))
            label_at = (x, max(0.0, y - 1.2))
        label = f"HWF:{region.get('unitId') or region.get('id')}"
        if region.get("notes"):
            label += f" {str(region['notes'])[:40]}"
        items.append(model.text(None, board, layer, label_at, label))
    return items


def polygon(board, layer: int, points: list[tuple[float, float]]):
    """BoardPolygon from a closed outline; None when the kiPy build has no polygon type."""
    try:
        from kipy.board_types import BoardPolygon
        from kipy.geometry import PolygonWithHoles, PolyLine, PolyLineNode, Vector2
    except Exception:  # noqa: BLE001
        return None
    item = BoardPolygon()
    item.layer = layer
    line = PolyLine()
    for x, y in points:
        vector = Vector2.from_xy_mm(x, y)
        line.append(PolyLineNode.from_xy(vector.x, vector.y))
    container = PolygonWithHoles()
    container.outline = line
    item.outline = container
    return item


def guide_items(board, guides: list[dict], layer_name: str = "User.Drawings") -> list:
    """Polyline guides (one per segment) + a label with net/width/priority."""
    layer = _layer(board, layer_name)
    items = []
    for guide in guides:
        points = guide.get("points") or []
        for start, end in zip(points, points[1:]):
            item = model.track(None, board, None, layer, tuple(start), tuple(end), 0.1)
            items.append(item)
        if points:
            label = f"HWF:{guide.get('net', '?')} {guide.get('widthMm', '?')}mm {guide.get('layer', '')}"
            items.append(model.text(None, board, layer, (points[0][0], points[0][1] - 1.2), label))
    return items


def route_items(board, net_name: str, result: RouteResult, width_mm: float) -> list:
    net = model.name_of_net(board, net_name)
    items = []
    for segment in result.segments:
        items.append(
            model.track(
                None, board, net, _layer(board, segment.layer),
                (segment.x1, segment.y1), (segment.x2, segment.y2), width_mm,
            )
        )
    for x, y in result.vias:
        items.append(model.via(None, board, net, (x, y)))
    return items


def zone_item(board, net_name: str, layers: list[str], outline_mm: list[tuple[float, float]], clearance_mm: float = 0.3):
    """Copper zone from a closed outline (mm)."""
    from kipy.board_types import Zone
    from kipy.geometry import PolygonWithHoles, PolyLine, PolyLineNode, Vector2

    zone = Zone()
    zone.net = model.name_of_net(board, net_name)
    zone.layers = [_layer(board, name) for name in layers]

    polygon = PolygonWithHoles()
    line = PolyLine()
    for x, y in outline_mm:
        line.append(PolyLineNode.from_xy(Vector2.from_xy_mm(x, y).x, Vector2.from_xy_mm(x, y).y))
    polygon.outline = line
    zone.outline = polygon
    return zone


def commit(board, message: str, items: list):
    if not items:
        return []
    c = board.begin_commit()
    created = board.create_items(items)
    board.push_commit(c, message)
    return created


def save(board) -> bool:
    try:
        board.save()
        return True
    except Exception:  # noqa: BLE001
        return False
