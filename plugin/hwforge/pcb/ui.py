"""HWF PCB 助手窗口（M3）：板图预览、区域/指引绘制、布线预览与应用。

两种后端：
- **IPC（优先）**：插件从 pcbnew 工具栏启动时，KICAD_API_SOCKET 可用，改动走 kipy 事务，面板里可一次撤销；
- **文件（回退）**：独立启动或 IPC 不可用时，直接读写 `.kicad_pcb`，改完提示在 KiCad 里重载。

界面本身只做三件事：画（区域/指引）、布（调用 A* 引擎）、应用（写回并报告）。
几何计算在 `router.py`，落盘在 `apply.py` / `pcb_file.py`。
"""

from __future__ import annotations

import json
import math
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

try:  # the plugin venv has no wx; KiCad ships one under its own site-packages
    import wx
except ModuleNotFoundError:  # pragma: no cover - depends on the interpreter
    _base = getattr(sys, "base_prefix", None) or os.path.dirname(os.path.dirname(sys.executable))
    _candidate = os.path.abspath(os.path.join(_base, "Lib", "site-packages"))
    if os.path.isdir(_candidate) and _candidate not in sys.path:
        sys.path.append(_candidate)
    import wx

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from hwforge import audit as auditlib  # noqa: E402
from hwforge import refill as refillib  # noqa: E402
from hwforge.pcb import apply as applylib  # noqa: E402
from hwforge.pcb import model, pcb_file  # noqa: E402
from hwforge.pcb import patch as patchlib  # noqa: E402
from hwforge.pcb import prefs as preflib  # noqa: E402
from hwforge.pcb import prompt as promptlib  # noqa: E402
from hwforge.pcb import router as routerlib  # noqa: E402

LAYER_COLOURS = {
    "F.Cu": wx.Colour(200, 60, 60),
    "In1.Cu": wx.Colour(180, 180, 60),
    "In2.Cu": wx.Colour(80, 160, 200),
    "B.Cu": wx.Colour(60, 90, 200),
}


def now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S")


class BoardView(wx.Panel):
    """板图预览：把 mm 坐标映射到屏幕，支持滚轮缩放与中键平移。"""

    def __init__(self, parent) -> None:
        super().__init__(parent, style=wx.FULL_REPAINT_ON_RESIZE)
        self.info: model.BoardInfo | None = None
        self.scale = 4.0          # px per mm
        self.offset = (40.0, 40.0)  # px
        self.mode = "select"      # select | region | guide
        self.regions: list[dict] = []
        self.guides: list[dict] = []
        self.patch_preview: dict = {}
        self.preview_segments: list[dict] = []
        self.pending: list[tuple[float, float]] = []
        self.pending_region: list[tuple[float, float]] = []
        self.drag_start: tuple[float, float] | None = None
        self.drag_now: tuple[float, float] | None = None
        self.selected: tuple[str, int] | None = None
        self.on_change = None
        self.on_finish = None
        self.on_select = None
        self.on_edit = None
        # layer / object visibility toggles driven by the toolbar above the canvas
        self.show_front = True
        self.show_back = True
        self.show_silk = True
        self.show_zones = True

        self.Bind(wx.EVT_PAINT, self.on_paint)
        self.Bind(wx.EVT_SIZE, lambda _e: self.Refresh())
        self.Bind(wx.EVT_MOUSEWHEEL, self.on_wheel)
        self.Bind(wx.EVT_MIDDLE_DOWN, self.on_pan_start)
        self.Bind(wx.EVT_MOTION, self.on_motion)
        self.Bind(wx.EVT_MIDDLE_UP, self.on_pan_end)
        self.Bind(wx.EVT_LEFT_DOWN, self.on_left_down)
        self.Bind(wx.EVT_LEFT_UP, self.on_left_up)
        self.Bind(wx.EVT_RIGHT_UP, self.on_right_up)
        self.Bind(wx.EVT_LEFT_DCLICK, self.on_left_dclick)

    def on_right_up(self, _evt) -> None:
        if self.on_finish:
            self.on_finish()

    def on_left_dclick(self, evt) -> None:
        """In select mode a double-click opens the note editor for that object."""
        if self.mode != "select":
            evt.Skip()
            return
        hit = self.hit_test(*self.to_mm(*evt.GetPosition()))
        if hit and self.on_edit:
            self.on_edit(*hit)
        else:
            evt.Skip()

    # ---- transforms
    def to_mm(self, sx: float, sy: float) -> tuple[float, float]:
        return ((sx - self.offset[0]) / self.scale, (sy - self.offset[1]) / self.scale)

    def to_screen(self, x: float, y: float) -> tuple[int, int]:
        return (int(self.offset[0] + x * self.scale), int(self.offset[1] + y * self.scale))

    def fit(self) -> None:
        if not self.info:
            return
        x0, y0, x1, y1 = self.info.bounds
        width, height = self.GetSize()
        if width < 50 or height < 50:
            return
        self.scale = min((width - 40) / max(1.0, x1 - x0), (height - 40) / max(1.0, y1 - y0))
        self.offset = (20 - x0 * self.scale, 20 - y0 * self.scale)
        self.Refresh()

    def set_board(self, info: model.BoardInfo) -> None:
        self.info = info
        self.fit()

    # ---- painting
    def on_paint(self, _evt) -> None:
        dc = wx.PaintDC(self)
        dc.SetBackground(wx.Brush(wx.Colour(24, 26, 30)))
        dc.Clear()
        if not self.info:
            dc.SetTextForeground(wx.Colour(200, 200, 200))
            dc.DrawText("没有打开板文件", 20, 20)
            return
        try:
            self._paint_board(dc)
        except Exception as exc:  # noqa: BLE001
            dc.SetTextForeground(wx.Colour(255, 120, 120))
            dc.DrawText(f"绘制失败：{type(exc).__name__}: {exc}", 10, 10)

    @staticmethod
    def _colour(value: str) -> wx.Colour:
        value = (value or "#e07a5f").lstrip("#")
        if len(value) == 6:
            try:
                return wx.Colour(int(value[0:2], 16), int(value[2:4], 16), int(value[4:6], 16))
            except ValueError:
                pass
        return wx.Colour(224, 122, 95)

    def _layer_visible(self, layer: str) -> bool:
        if layer.startswith("F."):
            return self.show_front
        if layer.startswith("B."):
            return self.show_back
        return True

    def _layer_visible(self, layer: str) -> bool:
        if layer.startswith("F."):
            return self.show_front
        if layer.startswith("B."):
            return self.show_back
        return True

    def _side_visible(self, side: str) -> bool:
        if side == "F":
            return self.show_front
        if side == "B":
            return self.show_back
        return self.show_front or self.show_back  # through-hole

    def _draw_polyline(self, dc, points, colour, width: int = 1, dashed: bool = False) -> None:
        if len(points) < 2:
            return
        style = wx.PENSTYLE_SHORT_DASH if dashed else wx.PENSTYLE_SOLID
        dc.SetPen(wx.Pen(colour, width, style))
        dc.SetBrush(wx.TRANSPARENT_BRUSH)
        screen = [self.to_screen(float(x), float(y)) for x, y in points]
        for a, b in zip(screen, screen[1:]):
            dc.DrawLine(int(a[0]), int(a[1]), int(b[0]), int(b[1]))

    def _paint_board(self, dc) -> None:
        x0, y0, x1, y1 = self.info.bounds

        # board outline (real Edge.Cuts when available)
        if self.info.outline:
            for polyline in self.info.outline:
                self._draw_polyline(dc, polyline, wx.Colour(230, 230, 120), 2)
        else:
            dc.SetPen(wx.Pen(wx.Colour(230, 230, 120), 2))
            dc.SetBrush(wx.Brush(wx.Colour(18, 22, 26)))
            p0 = self.to_screen(x0, y0)
            dc.DrawRectangle(p0[0], p0[1], int((x1 - x0) * self.scale), int((y1 - y0) * self.scale))

        # copper pours
        if self.show_zones:
            for zone in self.info.zones:
                for polygon in zone.get("polygons") or []:
                    layer = polygon.get("layer") or ""
                    if layer and not self._layer_visible(layer):
                        continue
                    points = polygon.get("points") or []
                    if len(points) < 3:
                        continue
                    front = layer.startswith("F.")
                    fill = wx.Colour(150, 95, 65) if front else wx.Colour(70, 105, 165)
                    dc.SetPen(wx.Pen(fill, 1))
                    dc.SetBrush(wx.Brush(fill))
                    dc.DrawPolygon([wx.Point(*self.to_screen(float(px), float(py))) for px, py in points])

        # tracks
        for track in self.info.tracks:
            if not self._layer_visible(track["layer"]):
                continue
            colour = LAYER_COLOURS.get(track["layer"], wx.Colour(160, 160, 160))
            dc.SetPen(wx.Pen(colour, max(1, int(track.get("width", 0.25) * self.scale))))
            a = self.to_screen(track["x1"], track["y1"])
            b = self.to_screen(track["x2"], track["y2"])
            dc.DrawLine(int(a[0]), int(a[1]), int(b[0]), int(b[1]))

        # 补丁预览：橙色高亮，画在最上层，让用户一眼看出智能体想改哪里
        preview = getattr(self, "patch_preview", None) or {}
        if preview:
            for zone in preview.get("zones") or []:
                rect = zone.get("rect") or {}
                p0 = self.to_screen(rect.get("x", 0), rect.get("y", 0))
                dc.SetPen(wx.Pen(wx.Colour(255, 140, 0), 2, wx.PENSTYLE_DOT))
                dc.SetBrush(wx.Brush(wx.Colour(255, 200, 120)))
                for _layer in zone.get("layers") or ["F.Cu"]:
                    dc.DrawRectangle(p0[0], p0[1], int(rect.get("w", 0) * self.scale), int(rect.get("h", 0) * self.scale))
                dc.SetBrush(wx.TRANSPARENT_BRUSH)
            for track in preview.get("tracks") or []:
                dc.SetPen(wx.Pen(wx.Colour(255, 120, 0), max(2, int(track.get("width", 0.25) * self.scale * 1.6))))
                a = self.to_screen(track["x1"], track["y1"])
                b = self.to_screen(track["x2"], track["y2"])
                dc.DrawLine(int(a[0]), int(a[1]), int(b[0]), int(b[1]))
            for via in preview.get("vias") or []:
                p = self.to_screen(via["x"], via["y"])
                r = max(3, int((via.get("size") or 0.6) * self.scale))
                dc.SetPen(wx.Pen(wx.Colour(255, 120, 0), 2))
                dc.SetBrush(wx.Brush(wx.Colour(255, 240, 210)))
                dc.DrawCircle(int(p[0]), int(p[1]), r)
                dc.SetBrush(wx.TRANSPARENT_BRUSH)

        # vias
        dc.SetPen(wx.Pen(wx.Colour(200, 200, 120), 1))
        dc.SetBrush(wx.Brush(wx.Colour(200, 200, 120)))
        for via in self.info.vias:
            centre = self.to_screen(via["x"], via["y"])
            dc.DrawCircle(int(centre[0]), int(centre[1]), max(2, int(0.4 * self.scale)))

        # pads, filtered by side
        for pad in self.info.pads:
            side = pad.get("side") or "TH"
            if not self._side_visible(side):
                continue
            centre = self.to_screen(pad["x"], pad["y"])
            width = pad.get("w") or pad.get("size") or 0.8
            height = pad.get("h") or pad.get("size") or 0.8
            shape = str(pad.get("shape") or "").upper()
            pad_colour = (
                wx.Colour(210, 175, 90) if side == "F"
                else wx.Colour(110, 170, 235) if side == "B"
                else wx.Colour(150, 200, 140)
            )
            dc.SetPen(wx.Pen(pad_colour, 1))
            dc.SetBrush(wx.Brush(pad_colour))
            shape = str(pad.get("shape") or "").upper()
            angle = float(pad.get("angle") or 0.0)
            if angle in (90.0, 270.0):
                width, height = height, width
                angle = 0.0
            rotated = angle % 180.0 > 0.5
            if ("RECT" in shape or "OVAL" in shape) and rotated:
                half_w, half_h = width / 2, height / 2
                rad = math.radians(angle)
                cos_a, sin_a = math.cos(rad), math.sin(rad)
                corners = []
                for dx, dy in ((-half_w, -half_h), (half_w, -half_h), (half_w, half_h), (-half_w, half_h)):
                    px = pad["x"] + dx * cos_a - dy * sin_a
                    py = pad["y"] + dx * sin_a + dy * cos_a
                    corners.append(wx.Point(*self.to_screen(px, py)))
                dc.DrawPolygon(corners)
            elif "RECT" in shape or "OVAL" in shape:
                w_px = max(2, int(width * self.scale))
                h_px = max(2, int(height * self.scale))
                if "OVAL" in shape:
                    dc.DrawEllipse(int(centre[0]) - w_px // 2, int(centre[1]) - h_px // 2, w_px, h_px)
                else:
                    dc.DrawRectangle(int(centre[0]) - w_px // 2, int(centre[1]) - h_px // 2, w_px, h_px)
            else:
                radius = max(2, int(max(width, height) * self.scale / 2))
                dc.DrawCircle(int(centre[0]), int(centre[1]), radius)

        # silkscreen outlines (no text)
        if self.show_silk:
            for footprint in self.info.footprints:
                for entry in footprint.get("silk") or []:
                    layer = entry.get("layer") or ""
                    if layer and not self._layer_visible(layer):
                        continue
                    silk_colour = wx.Colour(225, 225, 225) if layer.startswith("F.") else wx.Colour(130, 180, 240)
                    self._draw_polyline(dc, entry.get("points") or [], silk_colour, 2)

        # regions (polygon or rectangle); the selected one is drawn heavier
        for index, region in enumerate(self.regions):
            selected = self.selected == ("region", index)
            colour = self._colour(region.get("color", "#e07a5f"))
            dc.SetPen(wx.Pen(colour, 4 if selected else 2, wx.PENSTYLE_SOLID if selected else wx.PENSTYLE_SHORT_DASH))
            dc.SetBrush(wx.TRANSPARENT_BRUSH)
            points = region.get("polygon") or []
            if points:
                polygon_points = [wx.Point(*self.to_screen(float(x), float(y))) for x, y in points]
                dc.DrawPolygon(polygon_points)
                anchor_point = polygon_points[0]
            else:
                rect = region.get("rect") or {}
                if not rect:
                    continue
                left, top = self.to_screen(rect["x"], rect["y"])
                dc.DrawRectangle(int(left), int(top), int(rect["w"] * self.scale), int(rect["h"] * self.scale))
                anchor_point = wx.Point(int(left), int(top))
            dc.SetTextForeground(colour)
            label = str(region.get("unitId") or region.get("id"))
            if region.get("notes"):
                label += f" · {str(region['notes'])[:18]}"
            dc.DrawText(label, anchor_point.x + 3, anchor_point.y + 3)

        # guides
        for index, guide in enumerate(self.guides):
            selected = self.selected == ("guide", index)
            colour = wx.Colour(120, 220, 160) if selected else wx.Colour(90, 170, 130)
            points = guide.get("points") or []
            self._draw_polyline(dc, points, colour, 3 if selected else 2)
            for point in points:
                spot = self.to_screen(float(point[0]), float(point[1]))
                dc.SetPen(wx.Pen(colour, 1))
                dc.SetBrush(wx.Brush(colour))
                dc.DrawCircle(int(spot[0]), int(spot[1]), 3)

        # in-progress polygon / polyline
        if self.pending_region:
            dc.SetPen(wx.Pen(wx.Colour(255, 190, 90), 2, wx.PENSTYLE_DOT))
            screen = [self.to_screen(x, y) for x, y in self.pending_region]
            for a, b in zip(screen, screen[1:]):
                dc.DrawLine(int(a[0]), int(a[1]), int(b[0]), int(b[1]))
            for point in screen:
                dc.DrawCircle(int(point[0]), int(point[1]), 3)
        if self.pending:
            dc.SetPen(wx.Pen(wx.Colour(255, 210, 120), 2))
            for a, b in zip(self.pending, self.pending[1:]):
                pa, pb = self.to_screen(*a), self.to_screen(*b)
                dc.DrawLine(int(pa[0]), int(pa[1]), int(pb[0]), int(pb[1]))


    def on_wheel(self, evt) -> None:
        mouse = self.to_mm(*self.ScreenToClient(wx.GetMousePosition()))
        factor = 1.15 if evt.GetWheelRotation() > 0 else 1 / 1.15
        self.scale *= factor
        self.offset = (
            mouse[0] * -self.scale + self.ScreenToClient(wx.GetMousePosition())[0],
            mouse[1] * -self.scale + self.ScreenToClient(wx.GetMousePosition())[1],
        )
        self.Refresh()

    def on_pan_start(self, evt) -> None:
        self._pan_origin = (evt.GetPosition()[0], evt.GetPosition()[1], self.offset[0], self.offset[1])

    def on_motion(self, evt) -> None:
        if evt.MiddleIsDown() and getattr(self, "_pan_origin", None):
            ox, oy, offx, offy = self._pan_origin
            self.offset = (offx + evt.GetPosition()[0] - ox, offy + evt.GetPosition()[1] - oy)
            self.Refresh()
            return
        if self.mode == "region" and self.drag_start:
            self.drag_now = self.to_mm(*evt.GetPosition())
            self.Refresh()

    def on_pan_end(self, _evt) -> None:
        self._pan_origin = None

    def on_left_down(self, evt) -> None:
        point = self.to_mm(*evt.GetPosition())
        if self.mode == "select":
            hit = self.hit_test(*point)
            self.selected = hit
            self.Refresh()
            if self.on_select:
                self.on_select(hit)
            return
        if self.mode == "region":
            # free-form region: every click adds a vertex, "结束区域" closes it
            self.pending_region.append(point)
            self.Refresh()
        elif self.mode == "guide":
            self.pending.append(point)
            self.Refresh()

    # ---- hit testing (used by the 选择 tool)
    @staticmethod
    def _point_in_polygon(x: float, y: float, points: list) -> bool:
        inside = False
        count = len(points)
        for index in range(count):
            x1, y1 = float(points[index][0]), float(points[index][1])
            x2, y2 = float(points[(index + 1) % count][0]), float(points[(index + 1) % count][1])
            if (y1 > y) != (y2 > y):
                cross = x1 + (y - y1) * (x2 - x1) / (y2 - y1) if y2 != y1 else x1
                if x < cross:
                    inside = not inside
        return inside

    @staticmethod
    def _distance_to_segment(x: float, y: float, a: tuple, b: tuple) -> float:
        ax, ay = float(a[0]), float(a[1])
        bx, by = float(b[0]), float(b[1])
        dx, dy = bx - ax, by - ay
        if dx == 0 and dy == 0:
            return math.hypot(x - ax, y - ay)
        t = max(0.0, min(1.0, ((x - ax) * dx + (y - ay) * dy) / (dx * dx + dy * dy)))
        return math.hypot(x - (ax + t * dx), y - (ay + t * dy))

    def hit_test(self, x: float, y: float) -> tuple[str, int] | None:
        for index in range(len(self.regions) - 1, -1, -1):
            region = self.regions[index]
            points = region.get("polygon") or []
            if points and self._point_in_polygon(x, y, points):
                return ("region", index)
            rect = region.get("rect") or {}
            if rect and rect["x"] <= x <= rect["x"] + rect["w"] and rect["y"] <= y <= rect["y"] + rect["h"]:
                return ("region", index)
        for index in range(len(self.guides) - 1, -1, -1):
            points = self.guides[index].get("points") or []
            for start, end in zip(points, points[1:]):
                if self._distance_to_segment(x, y, start, end) <= 1.2:
                    return ("guide", index)
        return None

    def on_left_up(self, evt) -> None:
        if self.mode == "region" and self.drag_start:
            end = self.to_mm(*evt.GetPosition())
            x0, x1 = sorted((self.drag_start[0], end[0]))
            y0, y1 = sorted((self.drag_start[1], end[1]))
            if (x1 - x0) > 1 and (y1 - y0) > 1:
                region = {
                    "id": f"r-{int(time.time() * 1000) % 100000}",
                    "unitId": None,
                    "rect": {"x": round(x0, 2), "y": round(y0, 2), "w": round(x1 - x0, 2), "h": round(y1 - y0, 2)},
                    "color": "#e07a5f",
                    "notes": "",
                    "constraints": {},
                }
                self.regions.append(region)
                if self.on_change:
                    self.on_change("region", region)
            self.drag_start = None
            self.drag_now = None
            self.Refresh()

    def finish_region(self) -> dict | None:
        """Close the pending polygon (needs 3+ vertices)."""
        if len(self.pending_region) < 3:
            self.pending_region = []
            self.Refresh()
            return None
        points = [[round(x, 2), round(y, 2)] for x, y in self.pending_region]
        region = {
            "id": f"r-{int(time.time() * 1000) % 100000}",
            "unitId": None,
            "polygon": points,
            "color": "#e07a5f",
            "notes": "",
            "constraints": {},
        }
        self.regions.append(region)
        self.pending_region = []
        if self.on_change:
            self.on_change("region", region)
        self.Refresh()
        return region

    def finish_guide(self, net: str, width_mm: float, layer: str) -> dict | None:
        if len(self.pending) < 2:
            return None
        guide = {
            "id": f"g-{int(time.time() * 1000) % 100000}",
            "unitId": None,
            "net": net,
            "layer": layer,
            "widthMm": width_mm,
            "points": [[round(x, 2), round(y, 2)] for x, y in self.pending],
            "note": "",
        }
        self.guides.append(guide)
        self.pending = []
        if self.on_change:
            self.on_change("guide", guide)
        self.Refresh()
        return guide


class ParamDialog(wx.Dialog):
    """隔离 / 布局类偏好的参数编辑。"""

    def __init__(self, parent, kind: str, initial: dict | None = None) -> None:
        title = preflib.KINDS.get(kind, kind)
        super().__init__(parent, title=f"{title}偏好", size=(560, 320))
        self.kind = kind
        initial = initial or {}
        params = {**preflib.DEFAULTS.get(kind, {}), **(initial.get("params") or {})}

        panel = wx.Panel(self)
        root = wx.BoxSizer(wx.VERTICAL)

        row = wx.BoxSizer(wx.HORIZONTAL)
        row.Add(wx.StaticText(panel, label="名称"), 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 6)
        self.name_box = wx.TextCtrl(panel, value=str(initial.get("name") or ""))
        row.Add(self.name_box, 1)
        root.Add(row, 0, wx.EXPAND | wx.ALL, 8)

        row2 = wx.BoxSizer(wx.HORIZONTAL)
        row2.Add(wx.StaticText(panel, label="常用"), 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 6)
        self.preset_box = wx.ComboBox(panel, choices=preflib.PRESETS.get(kind, []), style=wx.CB_DROPDOWN)
        self.preset_box.SetValue(str(initial.get("notes") or ""))
        row2.Add(self.preset_box, 1)
        root.Add(row2, 0, wx.EXPAND | wx.LEFT | wx.RIGHT, 8)

        self.fields: dict[str, wx.TextCtrl] = {}
        for key, default in preflib.DEFAULTS.get(kind, {}).items():
            rowk = wx.BoxSizer(wx.HORIZONTAL)
            rowk.Add(wx.StaticText(panel, label=key), 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 6)
            ctrl = wx.TextCtrl(panel, value=str(params.get(key, default)))
            self.fields[key] = ctrl
            rowk.Add(ctrl, 1)
            root.Add(rowk, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.TOP, 8)

        panel.SetSizer(root)
        outer = wx.BoxSizer(wx.VERTICAL)
        outer.Add(panel, 1, wx.EXPAND)
        outer.Add(self.CreateSeparatedButtonSizer(wx.OK | wx.CANCEL), 0, wx.EXPAND | wx.ALL, 8)
        self.SetSizer(outer)

    def value(self) -> dict:
        params = {}
        for key, ctrl in self.fields.items():
            raw = ctrl.GetValue().strip()
            try:
                params[key] = float(raw) if "." in raw else int(raw)
            except ValueError:
                params[key] = raw
        return {"name": self.name_box.GetValue().strip(), "notes": self.preset_box.GetValue().strip(), "params": params}


class NotesDialog(wx.Dialog):
    """区域 / 指引的备注（写进提示词），常用选项 + 自由填写。"""

    def __init__(self, parent, title: str, presets: list[str], initial: dict | None = None, units: list[str] | None = None) -> None:
        super().__init__(parent, title=title, size=(520, 260))
        initial = initial or {}
        panel = wx.Panel(self)
        root = wx.BoxSizer(wx.VERTICAL)

        row = wx.BoxSizer(wx.HORIZONTAL)
        row.Add(wx.StaticText(panel, label="单元"), 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 6)
        self.unit_box = wx.ComboBox(panel, choices=units or [], style=wx.CB_DROPDOWN)
        self.unit_box.SetValue(str(initial.get("unitId") or ""))
        row.Add(self.unit_box, 1)
        root.Add(row, 0, wx.EXPAND | wx.ALL, 8)

        row2 = wx.BoxSizer(wx.HORIZONTAL)
        row2.Add(wx.StaticText(panel, label="备注"), 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 6)
        self.notes_box = wx.ComboBox(panel, choices=presets, style=wx.CB_DROPDOWN)
        self.notes_box.SetValue(str(initial.get("notes") or ""))
        row2.Add(self.notes_box, 1)
        root.Add(row2, 0, wx.EXPAND | wx.LEFT | wx.RIGHT, 8)
        root.Add(
            wx.StaticText(panel, label="下拉是常用策略，也可以直接输入自定义备注，会写进提示词。"),
            0,
            wx.LEFT | wx.TOP,
            8,
        )

        panel.SetSizer(root)
        outer = wx.BoxSizer(wx.VERTICAL)
        outer.Add(panel, 1, wx.EXPAND)
        outer.Add(self.CreateSeparatedButtonSizer(wx.OK | wx.CANCEL), 0, wx.EXPAND | wx.ALL, 8)
        self.SetSizer(outer)

    def value(self) -> dict:
        unit = self.unit_box.GetValue().strip()
        return {"unitId": unit.split()[0] if unit else None, "notes": self.notes_box.GetValue().strip()}


class Frame(wx.Frame):
    def __init__(self, board_path: Path | None) -> None:
        super().__init__(None, title="HWF PCB 助手", size=(1100, 720))
        self.board_path = board_path
        self.info: model.BoardInfo | None = None
        self.layout_path: Path | None = None
        self.preferences: list[dict] = []
        self.layout: dict = {}
        self.patch: dict | None = None
        self.patch_path: Path | None = None
        self.view = None
        self._units_mtime = 0.0
        self.units: list[str] = []
        self.kicad = None
        self.board = None
        self.live = False

        # Prefer the live IPC session (launched from pcbnew); fall back to the file.
        try:
            self.kicad, self.board = model.connect()
            self.live = True
        except Exception:  # noqa: BLE001
            self.kicad, self.board, self.live = None, None, False

        self._closing = False
        self.Bind(wx.EVT_CLOSE, self.on_close)
        self._build()
        # Auto-sync: a schematic annotation edit should reach the PCB without a reload.
        self.timer = wx.Timer(self)
        self.Bind(wx.EVT_TIMER, lambda _e: self.check_schematic_changes(), self.timer)
        self.timer.Start(4000)
        # External changes (the bound agent writing the board / layout / task result) must
        # land in this window without the user closing and reopening it.
        self._watch_sig = None
        self.watch_timer = wx.Timer(self)
        self.Bind(wx.EVT_TIMER, lambda _e: self.on_watch_tick(), self.watch_timer)
        self.watch_timer.Start(2000)
        if board_path:
            self.load_board(board_path)
        elif self.live:
            self.load_live()
        self.watch_stamp()
        self.Centre()
        # Never let the sizer's minimum size push the window past the screen edge.
        area = wx.Display(0).GetClientArea()
        scale = self.GetContentScaleFactor() or 1.0
        max_w = int(area.width / scale) - 40
        max_h = int(area.height / scale) - 40
        self.SetSize(min(self.GetSize().width, max_w), min(self.GetSize().height, max_h))
        self.Show()
        self.Raise()
        wx.CallAfter(self._fit_to_screen)
        wx.CallAfter(self.Raise)

    def _fit_to_screen(self) -> None:
        area = wx.Display(0).GetClientArea()
        scale = self.GetContentScaleFactor() or 1.0
        width = min(1400, int(area.width / scale) - 30)
        height = min(820, int(area.height / scale) - 30)
        self.SetSize(wx.Size(max(900, width), max(600, height)))
        self.Refresh()

    def _build(self) -> None:
        panel = wx.Panel(self)
        main = wx.BoxSizer(wx.HORIZONTAL)

        self.view = BoardView(panel)
        self.view.on_change = self.on_view_change
        self.view.on_finish = self.on_finish_current
        self.view.on_select = self.on_canvas_select
        self.view.on_edit = self.on_canvas_edit

        side = wx.Panel(panel)
        side.SetMinSize((250, -1))
        outer = wx.BoxSizer(wx.VERTICAL)
        self.book = wx.Notebook(side)

        # ------------------------------------------------------- 卡片 1：偏好
        card1 = wx.Panel(self.book)
        s1 = wx.BoxSizer(wx.VERTICAL)
        s1.Add(wx.StaticText(card1, label="偏好（写进提示词，布线按网络匹配）"), 0, wx.ALL, 6)
        self.pref_list = wx.ListBox(card1)
        self.pref_list.Bind(wx.EVT_LISTBOX_DCLICK, lambda _e: self.on_edit_pref())
        s1.Add(self.pref_list, 1, wx.EXPAND | wx.LEFT | wx.RIGHT, 6)

        pref_row = wx.BoxSizer(wx.HORIZONTAL)
        b_add_pref = wx.Button(card1, label="添加偏好")
        b_add_pref.Bind(wx.EVT_BUTTON, self.on_add_pref_menu)
        b_edit_pref = wx.Button(card1, label="编辑")
        b_edit_pref.Bind(wx.EVT_BUTTON, lambda _e: self.on_edit_pref())
        b_del_pref = wx.Button(card1, label="删除")
        b_del_pref.Bind(wx.EVT_BUTTON, lambda _e: self.on_delete_pref())
        pref_row.Add(b_add_pref, 1, wx.RIGHT, 4)
        pref_row.Add(b_edit_pref, 0, wx.RIGHT, 4)
        pref_row.Add(b_del_pref, 0)
        s1.Add(pref_row, 0, wx.EXPAND | wx.LEFT | wx.RIGHT, 6)

        b_import_pref = wx.Button(card1, label="从原理图导入")
        b_import_pref.Bind(wx.EVT_BUTTON, lambda _e: self.on_import_prefs(force=True))
        s1.Add(b_import_pref, 0, wx.EXPAND | wx.ALL, 6)
        card1.SetSizer(s1)
        self.book.AddPage(card1, "偏好")

        # ------------------------------------------------- 卡片 2：区域与指引
        card2 = wx.Panel(self.book)
        s2 = wx.BoxSizer(wx.VERTICAL)
        tools = wx.BoxSizer(wx.HORIZONTAL)
        for label, handler in (
            ("选择", lambda _e: self.set_mode("select")),
            ("画区域", lambda _e: self.set_mode("region")),
            ("画指引", lambda _e: self.set_mode("guide")),
        ):
            b = wx.Button(card2, label=label)
            b.Bind(wx.EVT_BUTTON, handler)
            tools.Add(b, 1, wx.RIGHT, 4)
        s2.Add(tools, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.TOP, 6)
        s2.Add(
            wx.StaticText(card2, label="选择：点选画布上的区域/指引；绘制：左键加点、右键结束"),
            0,
            wx.LEFT | wx.RIGHT | wx.TOP,
            6,
        )

        s2.Add(wx.StaticText(card2, label="区域"), 0, wx.LEFT | wx.TOP, 6)
        self.region_list = wx.ListBox(card2)
        self.region_list.Bind(wx.EVT_LISTBOX, lambda _e: self.select_item("region"))
        self.region_list.Bind(wx.EVT_LISTBOX_DCLICK, lambda _e: self.edit_notes("region"))
        s2.Add(self.region_list, 1, wx.EXPAND | wx.LEFT | wx.RIGHT, 6)
        region_actions = wx.BoxSizer(wx.HORIZONTAL)
        b_del_region = wx.Button(card2, label="删除选中区域")
        b_del_region.Bind(wx.EVT_BUTTON, lambda _e: self.delete_region())
        region_actions.Add(b_del_region, 1)
        s2.Add(region_actions, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.TOP, 4)

        s2.Add(wx.StaticText(card2, label="指引"), 0, wx.LEFT | wx.TOP, 6)
        self.guide_list = wx.ListBox(card2)
        self.guide_list.Bind(wx.EVT_LISTBOX, lambda _e: self.select_item("guide"))
        self.guide_list.Bind(wx.EVT_LISTBOX_DCLICK, lambda _e: self.edit_notes("guide"))
        s2.Add(self.guide_list, 1, wx.EXPAND | wx.LEFT | wx.RIGHT, 6)
        guide_actions = wx.BoxSizer(wx.HORIZONTAL)
        b_del_guide = wx.Button(card2, label="删除选中指引")
        b_del_guide.Bind(wx.EVT_BUTTON, lambda _e: self.delete_guide())
        guide_actions.Add(b_del_guide, 1)
        s2.Add(guide_actions, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.TOP | wx.BOTTOM, 4)
        card2.SetSizer(s2)
        self.book.AddPage(card2, "区域与指引")

        # --------------------------------------------------- 卡片 3：Agent
        card3 = wx.Panel(self.book)
        s3 = wx.BoxSizer(wx.VERTICAL)
        s3.Add(wx.StaticText(card3, label="操作范围"), 0, wx.ALL, 6)
        self.scope_box = wx.ComboBox(
            card3, choices=["全局布局（整板）", "自定义（手动描述）"], value="全局布局（整板）",
            style=wx.CB_DROPDOWN,
        )
        self.scope_box.Bind(wx.EVT_COMBOBOX, lambda _e: self.on_scope_change())
        s3.Add(self.scope_box, 0, wx.EXPAND | wx.LEFT | wx.RIGHT, 6)
        self.scope_notes = wx.TextCtrl(card3, style=wx.TE_MULTILINE, size=(-1, 54))
        self.scope_notes.SetHint("操作区域/约束，例如：只处理 U1 功率级与输入电容区域")
        self.scope_notes.Bind(wx.EVT_KILL_FOCUS, lambda _e: self.on_scope_change())
        s3.Add(self.scope_notes, 0, wx.EXPAND | wx.ALL, 6)

        s3.Add(wx.StaticText(card3, label="Agent 偏好"), 0, wx.LEFT | wx.TOP, 4)
        self.agent_box = wx.ComboBox(
            card3,
            choices=["仅布局", "仅扇出", "布局 + 布线", "全局布线 + 铺铜"],
            value="仅布局",
            style=wx.CB_DROPDOWN,
        )
        s3.Add(self.agent_box, 0, wx.EXPAND | wx.LEFT | wx.RIGHT, 6)

        ai_row = wx.BoxSizer(wx.HORIZONTAL)
        b_start = wx.Button(card3, label="开始布局")
        b_start.Bind(wx.EVT_BUTTON, self.on_start_layout)
        b_apply = wx.Button(card3, label="应用到板")
        b_apply.Bind(wx.EVT_BUTTON, self.on_apply)
        ai_row.Add(b_start, 1, wx.RIGHT, 4)
        ai_row.Add(b_apply, 1)
        s3.Add(ai_row, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.TOP, 6)

        pour_row = wx.BoxSizer(wx.HORIZONTAL)
        b_pour = wx.Button(card3, label="按 layout.json 铺铜")
        b_pour.Bind(wx.EVT_BUTTON, self.on_pour)
        b_fill = wx.Button(card3, label="重填铺铜")
        b_fill.Bind(wx.EVT_BUTTON, self.on_refill)
        pour_row.Add(b_pour, 2, wx.RIGHT, 4)
        pour_row.Add(b_fill, 1)
        s3.Add(pour_row, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.TOP, 6)

        # 补丁：智能体只写 hw/pcb/patches/*.json，这里预览高亮后再由用户决定应用/放弃
        patch_row = wx.BoxSizer(wx.HORIZONTAL)
        self.b_apply_patch = wx.Button(card3, label="应用补丁")
        self.b_apply_patch.Bind(wx.EVT_BUTTON, self.on_apply_patch)
        self.b_apply_patch.Disable()
        self.b_drop_patch = wx.Button(card3, label="放弃补丁")
        self.b_drop_patch.Bind(wx.EVT_BUTTON, self.on_discard_patch)
        self.b_drop_patch.Disable()
        patch_row.Add(self.b_apply_patch, 1, wx.RIGHT, 4)
        patch_row.Add(self.b_drop_patch, 1)
        s3.Add(patch_row, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.TOP, 6)
        self.patch_label = wx.StaticText(card3, label="补丁：无（等智能体写 hw/pcb/patches/*.json）")
        s3.Add(self.patch_label, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.TOP, 6)

        s3.Add(wx.StaticText(card3, label="本次提示词（预览）"), 0, wx.LEFT | wx.TOP | wx.RIGHT, 6)
        self.prompt_status = wx.StaticText(card3, label="尚未生成")
        s3.Add(self.prompt_status, 0, wx.LEFT | wx.RIGHT, 6)
        self.prompt_view = wx.TextCtrl(card3, style=wx.TE_MULTILINE, size=(-1, 150))
        s3.Add(self.prompt_view, 1, wx.EXPAND | wx.LEFT | wx.RIGHT, 6)
        prompt_row = wx.BoxSizer(wx.HORIZONTAL)
        b_preview = wx.Button(card3, label="预览提示词")
        b_preview.Bind(wx.EVT_BUTTON, self.on_preview_prompt)
        b_update = wx.Button(card3, label="更新提示词（AI 重写）")
        b_update.Bind(wx.EVT_BUTTON, self.on_update_prompt)
        prompt_row.Add(b_preview, 1, wx.RIGHT, 4)
        prompt_row.Add(b_update, 1)
        s3.Add(prompt_row, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, 6)

        drc_row = wx.BoxSizer(wx.HORIZONTAL)
        b_drc = wx.Button(card3, label="DRC 检查")
        b_drc.Bind(wx.EVT_BUTTON, self.on_drc)
        drc_row.Add(b_drc, 1)
        s3.Add(drc_row, 0, wx.EXPAND | wx.ALL, 6)

        flow_row = wx.BoxSizer(wx.HORIZONTAL)
        b_flow = wx.Button(card3, label="跑通七步（M5）")
        b_flow.Bind(wx.EVT_BUTTON, self.on_run_flow)
        flow_row.Add(b_flow, 1)
        s3.Add(flow_row, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, 6)

        s3.Add(wx.StaticText(card3, label="日志"), 0, wx.LEFT | wx.TOP, 4)
        self.log = wx.TextCtrl(card3, style=wx.TE_MULTILINE | wx.TE_READONLY)
        s3.Add(self.log, 1, wx.EXPAND | wx.ALL, 6)
        card3.SetSizer(s3)
        self.book.AddPage(card3, "Agent")

        outer.Add(self.book, 1, wx.EXPAND)

        side.SetSizer(outer)
        toggles = wx.BoxSizer(wx.HORIZONTAL)
        self.cb_front = wx.CheckBox(panel, label="顶层 F.Cu")
        self.cb_back = wx.CheckBox(panel, label="底层 B.Cu")
        self.cb_silk = wx.CheckBox(panel, label="丝印/器件框")
        self.cb_zones = wx.CheckBox(panel, label="铺铜")
        for box in (self.cb_front, self.cb_back, self.cb_silk, self.cb_zones):
            box.SetValue(True)
            box.Bind(wx.EVT_CHECKBOX, self.on_toggle)
            toggles.Add(box, 0, wx.RIGHT, 12)
        legend = wx.StaticText(panel, label="焊盘/丝印：金=F 蓝=B 绿=通孔   铺铜：棕=F 蓝=B")
        legend.SetForegroundColour(wx.Colour(150, 150, 150))
        toggles.Add(legend, 0, wx.ALIGN_CENTER_VERTICAL | wx.LEFT, 4)
        left = wx.BoxSizer(wx.VERTICAL)
        left.Add(toggles, 0, wx.EXPAND | wx.ALL, 6)
        left.Add(self.view, 1, wx.EXPAND)
        main.Add(left, 1, wx.EXPAND)
        main.Add(side, 0, wx.EXPAND)
        panel.SetSizer(main)
        self.CreateStatusBar(2)
        self.SetStatusWidths([-2, -3])
        if os.environ.get('HWF_PREVIEW'):
            wx.CallAfter(self.on_preview_prompt)
        card = os.environ.get('HWF_CARD')
        if card and card.isdigit():
            self.show_card(int(card))
        else:
            self.show_card(0)

    # ---- preferences
    def refresh_prefs(self) -> None:
        labels = []
        for pref in self.preferences:
            mark = "★" if pref.get("source") == "schematic" else "·"
            labels.append(f"{mark} {preflib.describe(pref)}")
        self.pref_list.Set(labels)

    def root_dir(self) -> Path | None:
        return self.board_path.parent if self.board_path else None

    def sync_prefs(self, reason: str = "") -> None:
        """Re-derive the schematic-sourced preferences from unit.json."""
        root = self.root_dir()
        if not root:
            return
        if self.layout_path and self.layout_path.exists():
            try:
                self.layout = json.loads(self.layout_path.read_text(encoding="utf-8"))
            except Exception as exc:  # noqa: BLE001
                self.write(f"layout.json 读取失败，沿用内存数据：{exc}")
        self.preferences = preflib.merge(root, self.layout)
        self._units_mtime = preflib.units_mtime(root)
        self.refresh_prefs()
        counts = {}
        for pref in self.preferences:
            counts[pref.get("kind")] = counts.get(pref.get("kind"), 0) + 1
        summary = " / ".join(f"{preflib.KINDS.get(k, k)} {v}" for k, v in sorted(counts.items()))
        message = f"{reason or '偏好同步'}：{len(self.preferences)} 条（{summary}）"
        self.write(message)
        self.SetStatusText(message, 1)

    def check_schematic_changes(self) -> None:
        root = self.root_dir()
        if not root:
            return
        mtime = preflib.units_mtime(root)
        if mtime > self._units_mtime:
            self.sync_prefs("检测到原理图标注变化，已自动同步偏好")

    # ---- external change watch (DSH writes the board / layout / task results)
    def _watch_signature(self) -> tuple:
        """Cheap signature of everything DSH may touch while the window stays open."""
        root = self.root_dir()
        if not root:
            return ()

        def mtime(path: Path | None) -> int:
            try:
                return path.stat().st_mtime_ns if path and path.exists() else 0
            except OSError:
                return 0

        tasks = 0
        task_dir = root / "hw" / "tasks"
        if task_dir.exists():
            for task_file in task_dir.glob("*.json"):
                tasks = max(tasks, mtime(task_file))
        patches = 0
        patch_dir = root / "hw" / "pcb" / "patches"
        if patch_dir.exists():
            for patch_file in patch_dir.glob("*.json"):
                patches = max(patches, mtime(patch_file))
        return (
            mtime(self.layout_path),
            mtime(root / "hw" / "hw.json"),
            mtime(self.board_path),
            mtime(root / "hw" / "pcb" / "pours.json"),
            tasks,
            patches,
        )

    def watch_stamp(self) -> None:
        """Remember the current state so our own writes do not trigger a reload."""
        self._watch_sig = self._watch_signature()

    def on_watch_tick(self) -> None:
        if getattr(self, "_closing", False) or not self.root_dir():
            return
        sig = self._watch_signature()
        if sig == getattr(self, "_watch_sig", None):
            return
        self._watch_sig = sig
        self.pull_external()

    def on_close(self, event) -> None:
        """关窗先停定时器，避免轮询回调在窗口销毁后继续跑。"""
        self._closing = True
        for name in ("timer", "watch_timer"):
            try:
                getattr(self, name).Stop()
            except Exception:  # noqa: BLE001
                pass
        event.Skip()

    def pull_external(self) -> None:
        if getattr(self, "_closing", False):
            return
        """Reload what changed on disk (agent finished / another window wrote)."""
        root = self.root_dir()
        if not root:
            return
        changed: list[str] = []
        if self.layout_path and self.layout_path.exists():
            try:
                fresh = json.loads(self.layout_path.read_text(encoding="utf-8"))
            except Exception:  # noqa: BLE001
                fresh = None
            if fresh is not None and fresh != self.layout:
                self.layout = fresh
                self.view.regions = fresh.get("regions") or []
                self.view.guides = fresh.get("guides") or []
                self.refresh_lists()
                changed.append("layout.json")
        if self.board_path and self.info is not None:
            try:
                info, _root, _text = pcb_file.read_board(self.board_path)
            except Exception as exc:  # noqa: BLE001
                self.write(f"板文件重读失败：{exc}")
                info = None
            if info is not None and (
                info.as_dict()["counts"] != self.info.as_dict()["counts"]
                or (info.bounds != self.info.bounds)
            ):
                self.info = info
                self.view.set_board(info)
                changed.append("板文件")
        mtime = preflib.units_mtime(root)
        if mtime > self._units_mtime:
            self.sync_prefs("原理图标注有更新，已同步偏好")
        pending = 0
        for task_file in (root / "hw" / "tasks").glob("*.json"):
            if task_file.name.startswith("req-"):
                try:
                    if json.loads(task_file.read_text(encoding="utf-8")).get("state") == "pending":
                        pending += 1
                except Exception:  # noqa: BLE001
                    pass
        if changed:
            self.view.Refresh()
            self.write(f"检测到外部改动（{'、'.join(changed)}），已自动刷新" + (f"；待处理任务 {pending}" if pending else ""))
        elif pending:
            self.SetStatusText(f"待处理任务 {pending}", 1)

        # 智能体交补丁：自动载入最新一份，等高亮预览 + 用户点应用/放弃
        newest = self.newest_patch_file()
        if newest is not None and (self.patch_path is None or newest.resolve() != self.patch_path.resolve()):
            if self.load_patch_file(newest):
                self.write("补丁已在画布上高亮，确认无误后点「应用补丁」，否则点「放弃补丁」")

    def padded_pads(self) -> list[dict]:
        """Board pads in the shape the schematic node-path dialog expects."""
        return [
            {"ref": p.get("ref"), "pin": p.get("number"), "net": p.get("net"), "pinfunction": ""}
            for p in (self.info.pads if self.info else [])
            if p.get("ref")
        ]

    def on_add_pref_menu(self, _evt) -> None:
        menu = wx.Menu()
        items = []
        for kind, label in preflib.KINDS.items():
            item = menu.Append(wx.ID_ANY, label)
            items.append((item.GetId(), kind))
        for menu_id, kind in items:
            self.Bind(wx.EVT_MENU, lambda e, k=kind: self.on_add_pref(k), id=menu_id)
        self.PopupMenu(menu)
        menu.Destroy()

    def on_add_pref(self, kind: str) -> None:
        if kind in ("critical_signal", "loop"):
            from hwforge.ui import NodePathDialog
            from hwforge import presets as sch_presets

            dialog = NodePathDialog(
                self,
                f"添加偏好：{preflib.KINDS[kind]}",
                self.padded_pads(),
                kind="criticalSignals" if kind == "critical_signal" else "loops",
                name_label="网络" if kind == "critical_signal" else "名称",
                name_choices=sorted({p.get("net") for p in self.info.pads if p.get("net")}) if self.info else [],
            )
            if dialog.ShowModal() == wx.ID_OK:
                value = dialog.value()
                dialog.Destroy()
                pref = preflib.preference(
                    kind,
                    name=str(value.get("net") or value.get("name") or ""),
                    net=value.get("net") or "",
                    nodes=value.get("nodes") or [],
                    path=value.get("path") or "",
                    notes=value.get("treatment") or "",
                    params={},
                )
                pref["netPath"] = value.get("netPath") or []
                pref["closed"] = bool(value.get("closed"))
                self.preferences.append(pref)
                self.after_pref_change()
            else:
                dialog.Destroy()
            return

        if kind == "power_pin":
            from hwforge.ui import PowerPinDialog

            dialog = PowerPinDialog(self, self.padded_pads())
            if dialog.ShowModal() == wx.ID_OK:
                value = dialog.value()
                dialog.Destroy()
                if value:
                    pref = preflib.preference(
                        kind,
                        name=f"{value.get('ref')}.{value.get('pin')} → {value.get('net')}",
                        net=value.get("net") or "",
                        nodes=[f"{value.get('ref')}.{value.get('pin')}"],
                        notes=value.get("handling") or "",
                    )
                    self.preferences.append(pref)
                    self.after_pref_change()
            else:
                dialog.Destroy()
            return

        dialog = ParamDialog(self, kind)
        if dialog.ShowModal() == wx.ID_OK:
            value = dialog.value()
            dialog.Destroy()
            self.preferences.append(preflib.preference(kind, **value))
            self.after_pref_change()
        else:
            dialog.Destroy()

    def on_edit_pref(self) -> None:
        index = self.pref_list.GetSelection()
        if index < 0 or index >= len(self.preferences):
            self.write("先选一条偏好")
            return
        pref = self.preferences[index]
        kind = pref.get("kind")
        schematic = pref.get("source") == "schematic"

        if schematic:
            # Schematic owns the path/nodes; the PCB may only tune parameters and notes.
            dialog = ParamDialog(self, kind, {"name": pref.get("name"), "notes": pref.get("notes"), "params": pref.get("params")})
            if dialog.ShowModal() != wx.ID_OK:
                dialog.Destroy()
                return
            value = dialog.value()
            dialog.Destroy()
            key = pref.get("key") or preflib.schematic_key(pref)
            overrides = self.layout.setdefault("overrides", {})
            overrides[key] = {"params": value.get("params") or {}, "notes": value.get("notes") or ""}
            self.sync_prefs("已保存 PCB 覆盖项（原理图仍为数据源）")
            return

        if kind in ("critical_signal", "loop"):
            from hwforge.ui import NodePathDialog

            dialog = NodePathDialog(
                self,
                f"编辑偏好：{preflib.KINDS.get(kind, kind)}",
                self.padded_pads(),
                kind="criticalSignals" if kind == "critical_signal" else "loops",
                initial={"net": pref.get("net"), "name": pref.get("name"), "nodes": pref.get("nodes") or [],
                         "treatment": pref.get("notes") or ""},
                name_label="网络" if kind == "critical_signal" else "名称",
            )
        elif kind == "power_pin":
            from hwforge.ui import PowerPinDialog

            ref, _, pin = str(pref.get("name") or "").partition(".")
            dialog = PowerPinDialog(
                self, self.padded_pads(),
                initial={"ref": ref, "pin": pin.split(" ")[0], "handling": pref.get("notes") or ""},
            )
        else:
            dialog = ParamDialog(self, kind, pref)

        if dialog.ShowModal() != wx.ID_OK:
            dialog.Destroy()
            return
        value = dialog.value()
        dialog.Destroy()
        if kind in ("isolation", "layout"):
            pref.update(value)
        else:
            pref.update(
                name=str(value.get("net") or value.get("name") or pref.get("name") or ""),
                net=value.get("net") or pref.get("net") or "",
                nodes=value.get("nodes") or pref.get("nodes") or [],
                path=value.get("path") or "",
                notes=value.get("treatment") or value.get("handling") or "",
            )
        self.after_pref_change()

    def on_delete_pref(self) -> None:
        index = self.pref_list.GetSelection()
        if index < 0 or index >= len(self.preferences):
            return
        pref = self.preferences[index]
        if pref.get("source") == "schematic":
            key = pref.get("key") or preflib.schematic_key(pref)
            hidden = self.layout.setdefault("hidden", [])
            if key not in hidden:
                hidden.append(key)
            self.sync_prefs(f"已在 PCB 侧隐藏：{pref.get('name')}（原理图标注仍保留）")
            return
        self.preferences.pop(index)
        self.write(f"已删除偏好：{pref.get('name') or pref.get('id')}")
        self.after_pref_change()

    def on_import_prefs(self, force: bool = False) -> None:
        self.sync_prefs("已从原理图同步偏好")

    def after_pref_change(self) -> None:
        self.save_layout()
        self.refresh_prefs()

    # ---- helpers
    def write(self, message: str) -> None:
        self.log.AppendText(f"{now()} {message}\n")
        self.SetStatusText(message, 1)

    # ---- operation scope
    def scope_payload(self) -> dict:
        value = self.scope_box.GetValue().strip()
        prompt = self.scope_notes.GetValue().strip()
        if not value:
            # No unit list in this project: a written description is the scope itself.
            return {"kind": "custom" if prompt else "global", "unitId": None, "prompt": prompt}
        unit_ids = {entry.split()[0] for entry in getattr(self, "units", []) if entry.strip()}
        if value.startswith("自定义"):
            kind, unit_id = "custom", None
        elif value.split() and value.split()[0] in unit_ids:
            kind, unit_id = "unit", value.split()[0]
        elif value[:1] == "U" and value.split()[0].isupper():
            kind, unit_id = "unit", value.split()[0]
        else:
            kind, unit_id = "global", None
        return {"kind": kind, "unitId": unit_id, "prompt": prompt}

    def on_scope_change(self, _evt=None) -> None:
        payload = self.scope_payload()
        label = {"global": "整板", "unit": payload.get("unitId") or "单元", "custom": "自定义"}[payload["kind"]]
        self.write(f"操作范围：{label}" + (f"（{payload['prompt'][:24]}…）" if payload["prompt"] else ""))
        self.save_layout()

    def on_toggle(self, _evt=None) -> None:
        self.view.show_front = self.cb_front.GetValue()
        self.view.show_back = self.cb_back.GetValue()
        self.view.show_silk = self.cb_silk.GetValue()
        self.view.show_zones = self.cb_zones.GetValue()
        self.view.Refresh()

    def set_mode(self, mode: str) -> None:
        self.view.mode = mode
        self.write(f"模式：{mode}")

    def delete_region(self) -> None:
        index = self.region_list.GetSelection()
        if index < 0 or index >= len(self.view.regions):
            self.write("先在列表里选一个区域")
            return
        region = self.view.regions.pop(index)
        self.view.selected = None
        self.save_layout()
        self.refresh_lists()
        self.view.Refresh()
        self.write(f"已删除区域 {region.get('unitId') or region.get('id')}")

    def delete_guide(self) -> None:
        index = self.guide_list.GetSelection()
        if index < 0 or index >= len(self.view.guides):
            self.write("先在列表里选一个指引")
            return
        guide = self.view.guides.pop(index)
        self.view.selected = None
        self.save_layout()
        self.refresh_lists()
        self.view.Refresh()
        self.write(f"已删除指引 {guide.get('net')}（{len(guide.get('points') or [])} 点）")

    def _scope_prompt_draft(self) -> tuple[dict, str]:
        from hwforge.pcb import scopeprompt

        scope = self.scope_payload()
        root = self.root_dir()
        hw = {}
        if root:
            try:
                hw = json.loads((root / "hw" / "hw.json").read_text(encoding="utf-8"))
            except Exception:  # noqa: BLE001
                hw = {}
        draft = scopeprompt.build(scope, self.preferences, self.view.regions, self.view.guides, hw)
        return scope, draft

    def on_preview_prompt(self, _evt=None) -> None:
        from hwforge.pcb import scopeprompt

        scope, draft = self._scope_prompt_draft()
        root = self.root_dir()
        if not root:
            self.prompt_view.SetValue(draft)
            self.prompt_status.SetLabel("本地草稿（无工程目录）")
            return
        info = scopeprompt.status(root, scope)
        stored = scopeprompt.load(root, scope)
        saved_draft = scopeprompt.load_draft(root, scope)
        if stored:
            self.prompt_view.SetValue(stored)
            label = "AI 重写版本"
        elif saved_draft:
            self.prompt_view.SetValue(saved_draft)
            label = "草稿（上次下发的版本）"
        else:
            self.prompt_view.SetValue(draft)
            label = "本地草稿（尚未下发）"
        if info.get("pending"):
            label += f"｜{info['pending']} 个重写任务待领取"
        self.prompt_status.SetLabel(f"当前显示：{label}｜范围 {scope.get('kind')}" + (
            f" / {scope.get('unitId')}" if scope.get("unitId") else ""
        ))
        self.write(f"提示词预览：{label}")

    def on_update_prompt(self, _evt=None) -> None:
        from hwforge.pcb import scopeprompt

        root = self.root_dir()
        if not root:
            self.write("没有工程目录，无法下发提示词任务")
            return
        scope, draft = self._scope_prompt_draft()
        text = self.prompt_view.GetValue() or draft
        scopeprompt.save_draft(root, scope, text)
        task = scopeprompt.write_task(root, scope, text)
        target = scopeprompt.prompt_path(root, scope).name
        self.prompt_status.SetLabel(
            f"已下发任务 {task['id']}｜AI 完成后写入 {target}；重写前这里显示草稿"
        )
        self.write(
            f"已下发提示词重写任务 {task['id']}（范围 {scope.get('kind')}），"
            f"AI 写好后点「预览提示词」查看 {target}"
        )

    def on_canvas_select(self, hit: tuple[str, int] | None) -> None:
        """Select tool: clicking a region or guide selects it in its list."""
        if not hit:
            self._selected = None
            self.SetStatusText("未选中对象", 1)
            return
        kind, index = hit
        self._selected = hit
        listbox = self.region_list if kind == "region" else self.guide_list
        if 0 <= index < listbox.GetCount():
            listbox.SetSelection(index)
            items = self.view.regions if kind == "region" else self.view.guides
            item = items[index]
            label = item.get("unitId") or item.get("id") or item.get("net")
            self.SetStatusText(
                f"已选中{kind == 'region' and '区域' or '指引'} {label}｜{item.get('notes') or '无备注'}（双击列表改备注）", 1
            )

    def on_canvas_edit(self, kind: str, index: int) -> None:
        """Double-click on the canvas: select the object, then open its note editor."""
        self.on_canvas_select((kind, index))
        listbox = self.region_list if kind == "region" else self.guide_list
        if 0 <= index < listbox.GetCount():
            listbox.SetSelection(index)
        self.edit_notes(kind, index)

    def on_run_flow(self, _evt) -> None:
        """Run the seven-step flow on a copy of the project and stream it into the log."""
        root = self.root_dir()
        if not root:
            self.write("没有工程目录，无法跑七步")
            return
        target = root.parent / f"{root.name}-flow"
        self.write(f"开始跑七步：{root} → {target}")
        cmd = [
            sys.executable, "-m", "hwforge.flow", "run",
            "--root", str(root), "--copy", str(target),
        ]
        flags = 0x08000000  # CREATE_NO_WINDOW
        try:
            process = subprocess.Popen(
                cmd, cwd=str(Path(__file__).resolve().parents[2]),
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, encoding="utf-8", errors="replace", creationflags=flags,
            )
        except Exception as exc:  # noqa: BLE001
            self.write(f"启动失败：{exc}")
            return

        def pump() -> None:
            assert process.stdout is not None
            for line in process.stdout:
                wx.CallAfter(self.log.AppendText, f"[flow] {line}")
            code = process.wait()
            wx.CallAfter(self.write, f"七步结束（exit {code}），结果在 hw/flow-run")

        threading.Thread(target=pump, daemon=True).start()

    def show_card(self, index: int) -> None:
        """Select one of the right-hand tabs (kept for scripts and the HWF_CARD switch)."""
        if not hasattr(self, "book"):
            return
        self.book.SetSelection(max(0, min(index, self.book.GetPageCount() - 1)))

    def load_board(self, path: Path) -> None:
        self.board_path = path
        self.info = None
        if getattr(self, "live", False) and self.board is not None:
            try:
                self.info = model.snapshot(self.board)
                self.write("IPC 实时模式：几何来自 pcbnew")
            except Exception as exc:  # noqa: BLE001
                self.write(f"IPC 快照失败，退回文件读取：{exc}")
                self.info = None
        if self.info is None:
            self.info, _root, _text = pcb_file.read_board(path)
        self.view.set_board(self.info)
        self.layout_path = path.parent / "hw" / "pcb" / "layout.json"
        self.units = []
        hw_file = path.parent / "hw" / "hw.json"
        if hw_file.exists():
            try:
                hw = json.loads(hw_file.read_text(encoding="utf-8"))
                self.units = [f"{u['id']} {u.get('title', '')}" for u in hw.get("units") or []]
            except Exception:  # noqa: BLE001
                self.units = []
        self.scope_box.Set(["全局布局（整板）", *self.units, "自定义（手动描述）"])
        if self.units:
            self.scope_box.SetValue("全局布局（整板）")
        if self.layout_path.exists():
            try:
                self.layout = json.loads(self.layout_path.read_text(encoding="utf-8"))
                self.view.regions = self.layout.get("regions") or []
                self.view.guides = self.layout.get("guides") or []
                scope = self.layout.get("scope") or {}
                if scope.get("kind") == "unit" and scope.get("unitId"):
                    match = next((u for u in self.units if u.split()[0] == scope["unitId"]), None)
                    self.scope_box.SetValue(match or scope["unitId"])
                elif scope.get("kind") == "custom":
                    self.scope_box.SetValue("自定义（手动描述）")
                self.scope_notes.SetValue(scope.get("prompt") or "")
                self.refresh_lists()
            except Exception as exc:  # noqa: BLE001
                self.write(f"layout.json 读取失败：{exc}")

        # Schematic is the source of truth for signals/loops/power; PCB keeps overrides.
        self.preferences = preflib.merge(path.parent, self.layout)
        self._units_mtime = preflib.units_mtime(path.parent)
        self.refresh_prefs()
        if self.preferences:
            self.save_layout()
        self.SetTitle(f"HWF PCB 助手 — {path.name}")
        counts = self.info.as_dict()["counts"]
        self.write(
            f"已载入 {path.name}：tracks {counts['tracks']} / pads {counts['pads']} / footprints {counts['footprints']}"
        )
        self.view.Refresh()

    def load_live(self) -> None:
        """Load the board through IPC (the one open in pcbnew)."""
        if not self.live:
            return
        self.info = model.snapshot(self.board)
        self.view.set_board(self.info)
        self.SetTitle(f"HWF PCB 助手 — {self.info.name}（IPC 实时）")
        counts = self.info.as_dict()["counts"]
        self.write(f"已连接 pcbnew：{self.info.name}，tracks {counts['tracks']} / pads {counts['pads']}")
        self.view.Refresh()

    def refresh_lists(self) -> None:
        self.region_list.Set(
            [
                f"{r.get('unitId') or r.get('id')} "
                f"{('多边形 ' + str(len(r['polygon'])) + '点') if r.get('polygon') else ('矩形 ' + str(r['rect']['w']) + 'x' + str(r['rect']['h']))}"
                f"{' · ' + str(r['notes'])[:14] if r.get('notes') else ''}"
                for r in self.view.regions
                if r.get("polygon") or r.get("rect")
            ]
        )
        self.guide_list.Set(
            [f"{g.get('net')} {len(g.get('points') or [])}pt{' · ' + str(g['notes'])[:14] if g.get('notes') else ''}" for g in self.view.guides]
        )

    def select_item(self, kind: str) -> None:
        listbox = self.region_list if kind == "region" else self.guide_list
        index = listbox.GetSelection()
        items = self.view.regions if kind == "region" else self.view.guides
        if index < 0 or index >= len(items):
            return
        self._selected = (kind, index)

    def edit_notes(self, kind: str, index: int | None = None) -> None:
        """Edit a region/guide's unit tag and prompt notes."""
        if index is None:
            listbox = self.region_list if kind == "region" else self.guide_list
            index = listbox.GetSelection()
        items = self.view.regions if kind == "region" else self.view.guides
        if index is None or index < 0 or index >= len(items):
            return
        item = items[index]
        from hwforge.pcb import presets as pcb_presets

        presets = pcb_presets.REGION_PRESETS if kind == "region" else pcb_presets.GUIDE_PRESETS
        dialog = NotesDialog(self, f"{'区域' if kind == 'region' else '指引'}备注", presets, item, self.units)
        if dialog.ShowModal() != wx.ID_OK:
            dialog.Destroy()
            return
        value = dialog.value()
        dialog.Destroy()
        item["unitId"] = value.get("unitId")
        item["notes"] = value.get("notes") or ""
        self.save_layout()
        self.refresh_lists()
        self.view.Refresh()
        self.write(f"已保存{kind == 'region' and '区域' or '指引'}备注：{item.get('notes') or '（空）'}")

    def on_finish_current(self) -> None:
        """Right-click ends the polygon or the guide."""
        if self.view.mode == "region":
            self.on_finish_region(None)
        elif self.view.mode == "guide":
            self.on_finish_guide(None)

    def on_start_layout(self, _evt) -> None:
        """Hand the current scope + preferences to the bound agent as a PCB task."""
        root = self.root_dir()
        if not root:
            self.write("没有工程目录，无法下发任务")
            return
        scope = self.scope_payload()
        agent = self.agent_box.GetValue()
        task_type = "pcb.route.board" if "布线" in agent and "布局" not in agent else "pcb.layout"

        # The instruction is generated by hwforge.pcb.prompt so it can be unit-tested and so
        # it only carries the units inside the scope, with full node paths for constraints.
        try:
            instruction = promptlib.build_instruction(root, scope, agent)
        except Exception as exc:  # noqa: BLE001
            instruction = (
                f"【PCB {agent}】范围：{scope.get('kind')}\n{scope.get('prompt') or ''}\n"
                f"（提示词生成失败：{type(exc).__name__}: {exc}）"
            )
            self.write(f"提示词生成失败，已用降级版本：{exc}")

        tasks_dir = root / "hw" / "tasks"
        tasks_dir.mkdir(parents=True, exist_ok=True)
        task_id = f"req-{time.strftime('%Y%m%d-%H%M%S')}-{int(time.time() * 1000) % 1000:03d}"
        payload = {
            "schema": "hwforge/task@1",
            "id": task_id,
            "type": task_type,
            "unitId": scope.get("unitId"),
            "requestedBy": "kicad-pcb",
            "state": "pending",
            "instruction": instruction,
            "guard": {"onlyScope": True, "noRefRenumber": True},
            "createdAt": time.strftime("%Y-%m-%dT%H:%M:%S"),
        }
        (tasks_dir / f"{task_id}.json").write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        self.write(f"已下发 {task_type} 任务 {task_id}（DSH 绑定会话会收到）")

    def on_finish_region(self, _evt) -> None:
        region = self.view.finish_region()
        if region:
            self.refresh_lists()
            self.write(f"区域完成：{len(region['polygon'])} 个顶点（选左侧列表可加备注）")

    def on_view_change(self, kind: str, item: dict) -> None:
        self.refresh_lists()
        self.write(f"新增{kind}：{item.get('id')}")

    def save_layout(self) -> None:
        if not self.layout_path:
            return
        self.layout_path.parent.mkdir(parents=True, exist_ok=True)
        self.layout["schema"] = "hwforge/layout@1"
        self.layout["board"] = {
            "widthMm": round(self.info.bounds[2] - self.info.bounds[0], 2) if self.info else 0,
            "heightMm": round(self.info.bounds[3] - self.info.bounds[1], 2) if self.info else 0,
            "outline": "rect",
            "x": round(self.info.bounds[0], 2) if self.info else 0,
            "y": round(self.info.bounds[1], 2) if self.info else 0,
            "layers": len(self.info.layers) if self.info else 0,
        }
        self.layout["scope"] = self.scope_payload()
        self.layout["preferences"] = preflib.snapshot_for_prompt(self.preferences)
        self.layout["regions"] = self.view.regions
        self.layout["guides"] = self.view.guides
        self.layout.setdefault("overrides", {})
        self.layout.setdefault("hidden", [])
        self.layout.setdefault("pours", [])
        if self.layout_path.exists():
            try:
                auditlib.backup(self.root_dir() or self.layout_path.parent, self.layout_path)
            except Exception:  # noqa: BLE001
                pass
        self.layout_path.write_text(json.dumps(self.layout, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        self.watch_stamp()
        if self.root_dir():
            try:
                auditlib.record(
                    self.root_dir(),
                    "layout.save",
                    {"regions": len(self.view.regions), "guides": len(self.view.guides), "prefs": len(self.preferences)},
                )
            except Exception:  # noqa: BLE001
                pass

    # ---- actions
    def on_finish_guide(self, _evt) -> None:
        if len(self.view.pending) < 2:
            self.view.pending = []
            self.view.Refresh()
            return
        nets = sorted({p.get("net") for p in (self.info.pads if self.info else []) if p.get("net")})
        if not nets:
            self.write("板上没有网络，无法建指引")
            return
        dialog = wx.SingleChoiceDialog(self, "选择指引网络", "画指引", nets)
        if dialog.ShowModal() != wx.ID_OK:
            dialog.Destroy()
            self.view.pending = []
            self.view.Refresh()
            return
        net = dialog.GetStringSelection()
        dialog.Destroy()
        width = preflib.width_for_net(self.preferences, net, 0.25)
        guide = self.view.finish_guide(net, width, "F.Cu")
        if guide:
            self.refresh_lists()
            self.write(f"指引完成：{net} {len(guide['points'])} 点，线宽 {width} mm（双击列表可加备注）")

    def on_route(self, _evt=None, net: str | None = None) -> None:
        if not self.info:
            return
        net = net or next((g.get("net") for g in self.view.guides if g.get("net")), None)
        if not net:
            pref_net = next((p.get("net") for p in self.preferences if p.get("net")), None)
            net = pref_net
        if not net:
            self.write("没有可布的网络（先画指引或加偏好）")
            return
        pads = [p for p in self.info.pads if p.get("net") == net]
        if len(pads) < 2:
            self.write(f"{net} 只有 {len(pads)} 个焊盘，无法布线")
            return
        width = preflib.width_for_net(self.preferences, net, 0.25)
        layers = [name for name in ("F.Cu", "B.Cu") if name in (self.info.layers or ["F.Cu"])] or ["F.Cu"]
        ordered = [pads[0]]
        remaining = pads[1:]
        while remaining:
            current = ordered[-1]
            nxt = min(remaining, key=lambda p: (p["x"] - current["x"]) ** 2 + (p["y"] - current["y"]) ** 2)
            ordered.append(nxt)
            remaining.remove(nxt)
        segments: list[dict] = []
        vias = 0
        for start, goal in zip(ordered, ordered[1:]):
            result = routerlib.route(
                self.info, (start["x"], start["y"]), (goal["x"], goal["y"]),
                net=net, width_mm=width, layers=layers,
            )
            if not result.ok:
                self.write(f"失败 {start['number']}->{goal['number']}：{result.reason}")
                continue
            segments.extend(s.__dict__ for s in result.segments)
            vias += len(result.vias)
        self.view.preview_segments = segments
        self.view.Refresh()
        self._pending_route = {"net": net, "segments": segments, "vias": vias, "width": width}
        self.write(f"布线预览：{net} {len(segments)} 段 / {vias} 过孔（点「应用到板」写入）")

    def on_apply(self, _evt) -> None:
        if not self.info:
            return
        self.save_layout()
        route = getattr(self, "_pending_route", None)

        if self.live and self.board is not None:
            # One transaction for the whole batch: a single Ctrl+Z reverts it.
            items = []
            if self.view.regions:
                items += applylib.region_items(self.board, self.view.regions)
            if route and route["segments"]:
                result = routerlib.RouteResult(ok=True)
                result.segments = [routerlib.Segment(**s) for s in route["segments"]]
                items += applylib.route_items(self.board, route["net"], result, route["width"])
            if not items:
                self.write("没有可应用的内容")
                return
            created = applylib.commit(self.board, "HWF: regions + route", items)
            applylib.save(self.board)
            self._pending_route = None
            refilled = refillib.refill_open_board()
            if refilled.get("ok"):
                self.write("已自动重填铺铜并保存")
            else:
                self.write(f"自动重填未生效：{refilled.get('reason')}")
            self.info = model.snapshot(self.board)
            self.view.preview_segments = []
            self.view.set_board(self.info)
            self.write(f"已提交 {len(created)} 个图元到 pcbnew（一次 Ctrl+Z 可撤销）")
            return

        if not self.board_path:
            return
        result: dict = {}
        if self.view.regions:
            result["regions"] = pcb_file.apply_regions(self.board_path, self.view.regions)
        if self.view.guides:
            result["guides"] = pcb_file.apply_guides(self.board_path, self.view.guides)
        if route and route["segments"]:
            result["route"] = pcb_file.apply_tracks(
                self.board_path, route["net"], route["segments"], [], route["width"]
            )
            self._pending_route = None
        if not result:
            self.write("没有可应用的内容")
            return
        self.info, _root, _text = pcb_file.read_board(self.board_path)
        self.view.preview_segments = []
        self.view.set_board(self.info)
        self.write(f"已写入板文件：{json.dumps(result, ensure_ascii=False)[:160]}")
        self.write("请在 KiCad 里重新加载该板（关闭重开或 文件→重新加载）")

    # ---- 补丁：预览 → 应用 / 放弃
    def patches_folder(self) -> Path | None:
        root = self.root_dir()
        return (root / "hw" / "pcb" / "patches") if root else None

    def newest_patch_file(self) -> Path | None:
        folder = self.patches_folder()
        if not folder or not folder.exists():
            return None
        files = [p for p in folder.glob("*.json") if p.is_file()]
        return max(files, key=lambda p: p.stat().st_mtime) if files else None

    def clear_patch(self) -> None:
        self.patch = None
        self.patch_path = None
        if self.view is not None:
            self.view.patch_preview = {}
            self.view.Refresh()
        if getattr(self, "b_apply_patch", None) is not None:
            self.b_apply_patch.Disable()
            self.b_drop_patch.Disable()
            self.patch_label.SetLabel("补丁：无（等智能体写 hw/pcb/patches/*.json）")

    def load_patch_file(self, path: Path | None = None, quiet: bool = False) -> bool:
        path = path or self.newest_patch_file()
        if path is None:
            return False
        loaded = patchlib.load_patch(path)
        if not loaded.get("ok"):
            self.write(f"补丁载入失败：{loaded.get('error')}（{path.name}）")
            return False
        self.patch = loaded
        self.patch_path = path
        geo = patchlib.geometry(loaded)
        self.view.patch_preview = geo
        self.view.Refresh()
        self.b_apply_patch.Enable()
        self.b_drop_patch.Enable()
        detail = "、".join(patchlib.describe(loaded)[:4])
        self.patch_label.SetLabel(
            f"补丁 {loaded['id']}：{len(geo['tracks'])} 段 / {len(geo['vias'])} 过孔 / {len(geo['zones'])} 铺铜；{detail}"
        )
        if not quiet:
            self.write(f"已载入补丁 {loaded['id']}（{path.name}）：{loaded.get('summary') or '无摘要'}")
        for warning in loaded.get("warnings") or []:
            self.write(f"补丁警告：{warning}")
        return True

    def on_apply_patch(self, _evt) -> None:
        if not self.patch or not self.board_path:
            return
        try:
            result = patchlib.apply_patch(
                self.board_path, self.patch, backup_dir=(self.root_dir() or self.board_path.parent) / "hw" / "backup"
            )
        except Exception as exc:  # noqa: BLE001
            self.write(f"应用补丁失败：{type(exc).__name__}: {exc}")
            return
        moved = patchlib.archive(self.patch_path, self.root_dir() or self.board_path.parent, keep=True)
        self.clear_patch()
        self.info, _root, _text = pcb_file.read_board(self.board_path)
        self.view.set_board(self.info)
        self.view.Refresh()
        self.write(
            f"已应用补丁：{result['tracks']} 段 / {result['vias']} 过孔 / {result['zones']} 铺铜；"
            f"备份 {Path(result['backup']).name if result.get('backup') else '无'}；补丁归档 {Path(moved).name}"
        )
        self.reopen_board()

    def on_discard_patch(self, _evt) -> None:
        if not self.patch_path:
            return
        moved = patchlib.archive(self.patch_path, self.root_dir() or self.board_path.parent, keep=False)
        name = self.patch.get("id") if self.patch else self.patch_path.name
        self.clear_patch()
        self.write(f"已放弃补丁 {name}（移到 {Path(moved).parent.name}/，板子未改动）")

    def reopen_board(self) -> None:
        """应用后让 pcbnew 看到新内容：优先 IPC，其次重新打开板文件。"""
        if self.live and self.kicad is not None:
            for action in ("pcbnew.Revert", "common.Revert", "pcbnew.revert", "common.revert"):
                try:
                    self.kicad.run_action(action)
                    self.write(f"已通过 IPC 让 pcbnew 重新载入（{action}）")
                    return
                except Exception:  # noqa: BLE001
                    continue
        if not self.board_path:
            return
        for exe in self._pcbnew_candidates():
            try:
                subprocess.Popen(
                    [exe, str(self.board_path)],
                    cwd=str(self.board_path.parent),
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
                self.write(f"已重新打开 pcbnew：{self.board_path.name}（若提示文件已变，选重新加载）")
                return
            except Exception:  # noqa: BLE001
                continue
        self.write("无法自动重开 pcbnew，请手动重新加载该板")

    @staticmethod
    def _pcbnew_candidates() -> list[str]:
        out = []
        for drive in ("D:", "C:", "E:"):
            out.append(rf"{drive}\Program Files\KiCad\10.0\bin\pcbnew.exe")
        for folder in os.environ.get("PATH", "").split(";"):
            if folder and (Path(folder) / "pcbnew.exe").exists():
                out.append(str(Path(folder) / "pcbnew.exe"))
        return [p for p in out if Path(p).exists()]

    def on_refill(self, _evt) -> None:
        """重填铺铜：优先 IPC（作用在已打开的板上），不行就用 pcbnew 模块无头重填文件。"""
        result = refillib.refill_open_board()
        if not result.get("ok") and self.board_path:
            headless = refillib.fill_board_file(self.board_path)
            if headless.get("ok"):
                result = {"ok": True, "reason": f"无头重填文件：{headless.get('reason')}"}
            else:
                result = headless
        if result.get("ok"):
            self.write(f"已重填铺铜并保存（{result.get('reason')}）")
            if self.board_path:
                try:
                    self.info, _r, _t = pcb_file.read_board(self.board_path)
                    self.view.set_board(self.info)
                    self.view.Refresh()
                except Exception:  # noqa: BLE001
                    pass
        else:
            self.write(f"重填失败：{result.get('reason')}")

    def on_pour(self, _evt) -> None:
        """按 layout.json 的 pours 铺铜；pours 为空时先按整板 GND 生成一条再落板。"""
        root = self.root_dir()
        if not root or not self.board_path or not self.info:
            self.write("没有板文件，无法铺铜")
            return
        pours = self.layout.setdefault("pours", [])
        if not pours:
            x0, y0, x1, y1 = self.info.bounds
            pad = 0.5
            pours.append(
                {
                    "net": "GND",
                    "layers": ["F.Cu", "B.Cu"],
                    "priority": 1,
                    "rect": {
                        "x": round(x0 + pad, 2), "y": round(y0 + pad, 2),
                        "w": round(x1 - x0 - 2 * pad, 2), "h": round(y1 - y0 - 2 * pad, 2),
                    },
                    "notes": "自动生成：整板 GND 铺铜（板框内缩 0.5 mm）",
                }
            )
            self.save_layout()
            self.write("pours 为空，已按整板 GND 生成一条铺铜条目")

        applied = []
        for pour in pours:
            net = pour.get("net")
            layers = pour.get("layers") or ["F.Cu"]
            rect = pour.get("rect") or {}
            if not net or not rect:
                self.write(f"跳过铺铜 {net or '?'}：缺少 net 或 rect")
                continue
            try:
                result = pcb_file.apply_pour(
                    self.board_path, net, layers,
                    rect["x"], rect["y"], rect["x"] + rect["w"], rect["y"] + rect["h"],
                )
                applied.append(f"{net}[{'/'.join(result.get('added') or []) or '已存在'}]")
            except Exception as exc:  # noqa: BLE001
                self.write(f"铺铜失败 {net}：{type(exc).__name__}: {exc}")
        if not applied:
            self.write("没有写入任何铺铜")
            return
        self.info, _root, _text = pcb_file.read_board(self.board_path)
        self.view.set_board(self.info)
        self.view.Refresh()
        self.write(f"已写入铺铜：{', '.join(applied)}")
        self.write("在 pcbnew 里重载该板，然后点「重填铺铜」（或按 B）；重填后 DRC 才是真实结果")

    def on_drc(self, _evt) -> None:
        if not self.board_path:
            self.write("没有工程目录，无法跑 DRC")
            return
        cli = None
        for candidate in (
            r"D:\Program Files\KiCad\10.0\bin\kicad-cli.exe",
            r"C:\Program Files\KiCad\10.0\bin\kicad-cli.exe",
        ):
            if Path(candidate).exists():
                cli = candidate
                break
        if not cli:
            self.write("找不到 kicad-cli")
            return
        report = self.board_path.with_suffix(".drc.json")
        import subprocess

        from hwforge.proc import hidden as _hidden

        proc = subprocess.run(
            [cli, "pcb", "drc", "--format", "json", "-o", str(report), str(self.board_path)],
            capture_output=True, text=True, encoding="utf-8", errors="replace", **_hidden(),
        )
        try:
            data = json.loads(report.read_text(encoding="utf-8"))
            violations = data.get("violations") or []
            errors = [v for v in violations if v.get("severity") == "error"]
            self.write(f"DRC：{len(violations)} 违规，其中 error {len(errors)}")
        except Exception as exc:  # noqa: BLE001
            self.write(f"DRC 解析失败：{exc}")


def _default_board() -> Path | None:
    """No argv (desktop shortcut): current project → last used project → newest board."""
    root = None
    try:
        from hwforge import current

        root = current.project_root("pcb")
    except Exception:  # noqa: BLE001
        root = None
    if not root:
        try:
            from hwforge import workspace as wslib

            state = wslib.read_state("pcb-window.json").get("root")
            root = Path(state) if state else None
        except Exception:  # noqa: BLE001
            root = None
    if not root or not Path(root).exists():
        return None
    boards = sorted(Path(root).glob("*.kicad_pcb"), key=lambda p: p.stat().st_mtime, reverse=True)
    return boards[0] if boards else None


def main(argv: list[str]) -> int:
    board = Path(argv[1]) if len(argv) > 1 else _default_board()
    if board is None:
        app = wx.App(False)
        dialog = wx.FileDialog(None, "选择 .kicad_pcb", wildcard="KiCad PCB (*.kicad_pcb)|*.kicad_pcb")
        if dialog.ShowModal() != wx.ID_OK:
            return 2
        board = Path(dialog.GetPath())
        dialog.Destroy()
        Frame(board)
        app.MainLoop()
        return 0
    app = wx.App(False)
    frame = Frame(board)
    try:
        from hwforge import workspace as wslib

        wslib.write_state("pcb-window.json", {"root": str(board.parent)})
    except Exception:  # noqa: BLE001
        pass
    app.MainLoop()
    return 0


def selftest(argv: list[str]) -> int:
    """Drive the PCB window's handlers on a temp copy and report each step."""
    import shutil
    import tempfile

    src = Path(argv[2]) if len(argv) > 2 else None
    if not src or not src.exists():
        print(json.dumps({"ok": False, "error": "no board given"}))
        return 2
    # Copy the whole project when it carries hw/, so preference import works like a user's.
    workdir = Path(tempfile.mkdtemp(prefix="hwf-pcb-"))
    if (src.parent / "hw").exists():
        shutil.copytree(src.parent, workdir / "project", dirs_exist_ok=True)
        work = workdir / "project" / src.name
    else:
        work = workdir / src.name
        shutil.copy2(src, work)

    def drc_count() -> tuple[int, int]:
        cli = None
        for candidate in (
            r"D:\Program Files\KiCad\10.0\bin\kicad-cli.exe",
            r"C:\Program Files\KiCad\10.0\bin\kicad-cli.exe",
        ):
            if Path(candidate).exists():
                cli = candidate
                break
        if not cli:
            return (-1, -1)
        import subprocess

        report = work.with_suffix(".drc.json")
        from hwforge.proc import hidden as _hidden2

        subprocess.run(
            [cli, "pcb", "drc", "--format", "json", "-o", str(report), str(work)],
            capture_output=True, text=True, encoding="utf-8", errors="replace", **_hidden2(),
        )
        data = json.loads(report.read_text(encoding="utf-8"))
        violations = data.get("violations") or []
        return (len(violations), len([v for v in violations if v.get("severity") == "error"]))

    app = wx.App(False)
    frame = Frame(work)
    steps: dict = {"board": str(work), "before": drc_count()}
    steps["prefsImported"] = len(frame.preferences)

    # 0. preference editing: isolation + layout entries
    frame.preferences.append(preflib.preference("isolation", name="功率/模拟隔离", params={"isolationMm": 1.2}))
    frame.preferences.append(preflib.preference("layout", name="功率器件间距", params={"spacingMm": 2.0}))
    frame.after_pref_change()
    steps["prefsTotal"] = len(frame.preferences)
    steps["widthGnd"] = preflib.width_for_net(frame.preferences, "GND", 0.25)
    saved = json.loads((frame.layout_path).read_text(encoding="utf-8")) if frame.layout_path else {}
    steps["prefsSaved"] = len(saved.get("preferences") or [])

    # 1. free-form polygon region (what a user gets by clicking vertices)
    frame.view.mode = "region"
    frame.view.pending_region = [(125.0, 95.0), (147.0, 95.0), (152.0, 110.0), (130.0, 118.0)]
    frame.on_finish_region(None)
    steps["regions"] = len(frame.view.regions)
    steps["regionVertices"] = len(frame.view.regions[0].get("polygon") or []) if frame.view.regions else 0

    # 1b. notes via the same dialog payload (unit + preset text)
    from hwforge.pcb import presets as pcb_presets

    frame.view.regions[0]["unitId"] = "U1"
    frame.view.regions[0]["notes"] = pcb_presets.REGION_PRESETS[0]
    frame.save_layout()
    frame.refresh_lists()
    steps["regionNotes"] = frame.view.regions[0].get("notes", "")

    # 1c. select-mode hit test and double-click wiring
    polygon = frame.view.regions[0].get("polygon") or []
    if polygon:
        xs = [float(p[0]) for p in polygon]
        ys = [float(p[1]) for p in polygon]
        centre = (sum(xs) / len(xs), sum(ys) / len(ys))
        hit = frame.view.hit_test(*centre)
        steps["hitRegion"] = hit
    steps["editWired"] = frame.view.on_edit is not None

    # 2. guide polyline with notes
    frame.view.pending = [(125.0, 95.0), (135.0, 100.0), (145.0, 100.0)]
    guide = frame.view.finish_guide("Net-(P1-PM)", 0.4, "F.Cu")
    if guide:
        guide["notes"] = pcb_presets.GUIDE_PRESETS[0]
    frame.save_layout()
    frame.refresh_lists()
    steps["guides"] = len(frame.view.guides)
    steps["guideNotes"] = (frame.view.guides[0].get("notes") if frame.view.guides else "")

    # 3. route preview for the selected net
    frame.on_route(None, net="Net-(P1-PM)")
    route = getattr(frame, "_pending_route", None)
    steps["routeSegments"] = len(route["segments"]) if route else 0

    # 4. apply to file
    frame.on_apply(None)
    info_after, _root, _text = pcb_file.read_board(work)
    steps["tracksAfter"] = len(info_after.tracks)
    board_text = work.read_text(encoding="utf-8")
    steps["grPoly"] = board_text.count("(gr_poly")
    steps["after"] = drc_count()

    # 5. zone pour on the same copy
    pcb_file.apply_pour(work, "GND", ["F.Cu"], 122.0, 91.0, 172.0, 136.0)
    steps["afterPour"] = drc_count()

    # 6. schematic -> PCB auto sync (edit unit.json, then the timer callback)
    unit_files = list((work.parent / "hw" / "units").glob("*/unit.json"))
    if unit_files:
        import os
        import time as _time

        unit_file = unit_files[0]
        unit = json.loads(unit_file.read_text(encoding="utf-8"))
        if unit.get("criticalSignals"):
            unit["criticalSignals"][0]["treatment"] = "SYNC-TEST 策略"
            unit_file.write_text(json.dumps(unit, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            os.utime(unit_file, (_time.time() + 5, _time.time() + 5))
            frame.check_schematic_changes()
            steps["syncNotes"] = next(
                (p.get("notes") for p in frame.preferences if p.get("kind") == "critical_signal"), ""
            )

    frame.Destroy()
    app.ProcessPendingEvents()
    ok = (
        steps["routeSegments"] > 0
        and steps["tracksAfter"] > 0
        and steps["grPoly"] >= 1
        and steps["regionNotes"]
        and steps["guideNotes"]
        and steps["prefsTotal"] > steps["prefsImported"] >= 0
        and steps["prefsSaved"] == steps["prefsTotal"]
        and "SYNC-TEST" in (steps.get("syncNotes") or "")
        and steps["after"][1] == 0
        and steps["afterPour"][1] == 0
    )
    print(json.dumps({"ok": ok, "steps": steps}, ensure_ascii=False, indent=2))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
