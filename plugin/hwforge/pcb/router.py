"""Deterministic grid A* router for the HWF PCB plugin (M4).

The agent chooses nets, order, layers, widths and strategies; this module only computes
geometry. Costs are in millimetres: length + turn penalty + via penalty, so a route is a
short, layer-aware path that prefers straight runs.

The router never writes to the board: it returns segments and vias, and `apply.py`
commits them as one transaction.
"""

from __future__ import annotations

import heapq
import math
from dataclasses import dataclass, field

from .model import BoardInfo

DIRECTIONS = (
    (1, 0, 1.0),
    (-1, 0, 1.0),
    (0, 1, 1.0),
    (0, -1, 1.0),
    (1, 1, math.sqrt(2)),
    (1, -1, math.sqrt(2)),
    (-1, 1, math.sqrt(2)),
    (-1, -1, math.sqrt(2)),
)


@dataclass
class Segment:
    layer: str
    x1: float
    y1: float
    x2: float
    y2: float


@dataclass
class RouteResult:
    ok: bool
    segments: list[Segment] = field(default_factory=list)
    vias: list[tuple[float, float]] = field(default_factory=list)
    cells: int = 0
    cost: float = 0.0
    reason: str = ""

    def length_mm(self) -> float:
        return round(sum(math.hypot(s.x2 - s.x1, s.y2 - s.y1) for s in self.segments), 3)

    def as_dict(self) -> dict:
        return {
            "ok": self.ok,
            "cells": self.cells,
            "cost": round(self.cost, 3),
            "lengthMm": self.length_mm(),
            "segments": [s.__dict__ for s in self.segments],
            "vias": [[round(x, 3), round(y, 3)] for x, y in self.vias],
            "reason": self.reason,
        }


class Grid:
    def __init__(self, bounds: tuple[float, float, float, float], step: float, layers: list[str]) -> None:
        x0, y0, x1, y1 = bounds
        self.origin = (x0, y0)
        self.step = step
        self.nx = max(1, int(math.ceil((x1 - x0) / step)) + 1)
        self.ny = max(1, int(math.ceil((y1 - y0) / step)) + 1)
        self.layers = layers
        self.layer_index = {name: i for i, name in enumerate(layers)}
        self.blocked = {name: bytearray(self.nx * self.ny) for name in layers}

    def index(self, ix: int, iy: int) -> int:
        return iy * self.nx + ix

    def cell_of(self, x_mm: float, y_mm: float) -> tuple[int, int]:
        return (
            int(round((x_mm - self.origin[0]) / self.step)),
            int(round((y_mm - self.origin[1]) / self.step)),
        )

    def point_of(self, ix: int, iy: int) -> tuple[float, float]:
        return (round(self.origin[0] + ix * self.step, 4), round(self.origin[1] + iy * self.step, 4))

    def inside(self, ix: int, iy: int) -> bool:
        return 0 <= ix < self.nx and 0 <= iy < self.ny

    def is_free(self, layer: str, ix: int, iy: int) -> bool:
        if not self.inside(ix, iy):
            return False
        return self.blocked[layer][self.index(ix, iy)] == 0

    def block(self, layer: str, ix: int, iy: int) -> None:
        if self.inside(ix, iy):
            self.blocked[layer][self.index(ix, iy)] = 1

    def block_circle(self, layer: str, x_mm: float, y_mm: float, radius_mm: float) -> None:
        cells = int(math.ceil(radius_mm / self.step))
        cx, cy = self.cell_of(x_mm, y_mm)
        for dy in range(-cells, cells + 1):
            for dx in range(-cells, cells + 1):
                ix, iy = cx + dx, cy + dy
                if not self.inside(ix, iy):
                    continue
                px, py = self.point_of(ix, iy)
                if math.hypot(px - x_mm, py - y_mm) <= radius_mm:
                    self.block(layer, ix, iy)

    def block_segment(self, layer: str, x1: float, y1: float, x2: float, y2: float, radius_mm: float) -> None:
        length = math.hypot(x2 - x1, y2 - y1)
        steps = max(1, int(length / (self.step / 2)))
        for i in range(steps + 1):
            t = i / steps
            self.block_circle(layer, x1 + (x2 - x1) * t, y1 + (y2 - y1) * t, radius_mm)


def build_grid(info: BoardInfo, layers: list[str], width_mm: float, clearance_mm: float, step_mm: float, net: str) -> Grid:
    grid = Grid(info.bounds, step_mm, layers)
    half = width_mm / 2 + clearance_mm

    # keep the outline clear
    edge = int(math.ceil(half / step_mm))
    for layer in layers:
        for ix in range(grid.nx):
            for iy in range(grid.ny):
                if ix < edge or iy < edge or ix >= grid.nx - edge or iy >= grid.ny - edge:
                    grid.block(layer, ix, iy)

    for pad in info.pads:
        if pad.get("net") == net:
            continue
        size = pad.get("size") or 0.8
        for layer in layers:
            grid.block_circle(layer, pad["x"], pad["y"], size / 2 + half)
    for track in info.tracks:
        if track.get("net") == net:
            continue
        layer = track["layer"]
        if layer not in layers:
            continue
        grid.block_segment(layer, track["x1"], track["y1"], track["x2"], track["y2"], track["width"] / 2 + half)
    for via in info.vias:
        if via.get("net") == net:
            continue
        for layer in layers:
            grid.block_circle(layer, via["x"], via["y"], 0.3 + half)
    return grid


def _octile(dx: int, dy: int) -> float:
    ax, ay = abs(dx), abs(dy)
    return (ax + ay) + (math.sqrt(2) - 2) * min(ax, ay)


def route(
    info: BoardInfo,
    start: tuple[float, float],
    goal: tuple[float, float],
    net: str,
    width_mm: float = 0.25,
    layers: list[str] | None = None,
    clearance_mm: float = 0.45,
    step_mm: float = 0.25,
    via_cost_mm: float = 8.0,
    turn_penalty: float = 0.4,
    max_cells: int = 400_000,
) -> RouteResult:
    layers = layers or [layer for layer in ("F.Cu", "B.Cu") if layer in info.layers] or ["F.Cu"]
    layers = [layer for layer in layers if layer in info.layers]
    if not layers:
        return RouteResult(ok=False, reason="板上没有可用铜层")

    grid = build_grid(info, layers, width_mm, clearance_mm, step_mm, net)
    start_cell = grid.cell_of(*start)
    goal_cell = grid.cell_of(*goal)
    start_layer, goal_layer = layers[0], layers[0]

    if not grid.is_free(start_layer, *start_cell):
        start_cell = _nearest_free(grid, start_layer, start_cell)
    if not grid.is_free(goal_layer, *goal_cell):
        goal_cell = _nearest_free(grid, goal_layer, goal_cell)
    if start_cell is None or goal_cell is None:
        return RouteResult(ok=False, reason="起点或终点被阻挡，找不到空闲格点")

    start_state = (start_cell[0], start_cell[1], grid.layer_index[start_layer], 8)  # 8 = no direction yet
    goal_xy = goal_cell

    open_heap: list[tuple[float, float, tuple]] = []
    heapq.heappush(open_heap, (0.0, 0.0, start_state))
    came: dict[tuple, tuple | None] = {start_state: None}
    cost_so_far: dict[tuple, float] = {start_state: 0.0}
    goal_state: tuple | None = None
    expanded = 0

    while open_heap:
        _, _, state = heapq.heappop(open_heap)
        ix, iy, li, direction = state
        if (ix, iy) == (goal_xy[0], goal_xy[1]):
            goal_state = state
            break
        expanded += 1
        if expanded > max_cells:
            return RouteResult(ok=False, reason=f"搜索超过 {max_cells} 格，建议缩小范围或放宽网格")

        layer = layers[li]
        for index, (dx, dy, dist) in enumerate(DIRECTIONS):
            nx_, ny_ = ix + dx, iy + dy
            if not grid.is_free(layer, nx_, ny_):
                continue
            if dx and dy and not (grid.is_free(layer, ix + dx, iy) and grid.is_free(layer, ix, iy + dy)):
                continue  # no corner cutting through blocked cells
            turn = 0.0 if direction == 8 or direction == index else turn_penalty * step_mm
            new_cost = cost_so_far[state] + dist * step_mm + turn
            new_state = (nx_, ny_, li, index)
            if new_cost < cost_so_far.get(new_state, float("inf")):
                cost_so_far[new_state] = new_cost
                came[new_state] = state
                h = _octile(nx_ - goal_xy[0], ny_ - goal_xy[1]) * step_mm
                heapq.heappush(open_heap, (new_cost + h, h, new_state))

        # layer change through a via
        for other in range(len(layers)):
            if other == li:
                continue
            if not grid.is_free(layers[other], ix, iy):
                continue
            new_cost = cost_so_far[state] + via_cost_mm
            new_state = (ix, iy, other, 8)
            if new_cost < cost_so_far.get(new_state, float("inf")):
                cost_so_far[new_state] = new_cost
                came[new_state] = state
                h = _octile(ix - goal_xy[0], iy - goal_xy[1]) * step_mm
                heapq.heappush(open_heap, (new_cost + h, h, new_state))

    if goal_state is None:
        return RouteResult(ok=False, reason="没有找到路径（目标不可达）")

    # rebuild
    path: list[tuple] = []
    state = goal_state
    while state is not None:
        path.append(state)
        state = came[state]
    path.reverse()

    segments: list[Segment] = []
    vias: list[tuple[float, float]] = []
    run_start = path[0]
    run_dir: tuple[int, int] | None = None
    for prev, current in zip(path, path[1:]):
        if current[2] != prev[2]:
            # close the run, insert a via at the junction
            if run_dir is not None:
                segments.append(_segment(grid, run_start, prev))
            x, y = grid.point_of(prev[0], prev[1])
            vias.append((x, y))
            run_start, run_dir = current, None
            continue
        dx, dy = current[0] - prev[0], current[1] - prev[1]
        if run_dir is None:
            run_dir = (dx, dy)
        elif (dx, dy) != run_dir:
            segments.append(_segment(grid, run_start, prev))
            run_start, run_dir = prev, (dx, dy)
    if run_dir is not None:
        segments.append(_segment(grid, run_start, path[-1]))

    # Snap the ends onto the real pad/via centres: grid rounding leaves a sub-step gap
    # that would otherwise show up as an almost-connected track.
    if segments:
        segments[0] = Segment(segments[0].layer, start[0], start[1], segments[0].x2, segments[0].y2)
        segments[-1] = Segment(segments[-1].layer, segments[-1].x1, segments[-1].y1, goal[0], goal[1])
        if len(segments) == 1:
            segments[0] = Segment(segments[0].layer, start[0], start[1], goal[0], goal[1])

    return RouteResult(ok=True, segments=segments, vias=vias, cells=len(path), cost=cost_so_far[goal_state])


def _segment(grid: Grid, a: tuple, b: tuple) -> Segment:
    x1, y1 = grid.point_of(a[0], a[1])
    x2, y2 = grid.point_of(b[0], b[1])
    return Segment(layer=grid.layers[a[2]], x1=x1, y1=y1, x2=x2, y2=y2)


def _nearest_free(grid: Grid, layer: str, cell: tuple[int, int], radius: int = 6) -> tuple[int, int] | None:
    if grid.is_free(layer, *cell):
        return cell
    cx, cy = cell
    for r in range(1, radius + 1):
        for dy in range(-r, r + 1):
            for dx in range(-r, r + 1):
                if max(abs(dx), abs(dy)) != r:
                    continue
                if grid.is_free(layer, cx + dx, cy + dy):
                    return (cx + dx, cy + dy)
    return None
