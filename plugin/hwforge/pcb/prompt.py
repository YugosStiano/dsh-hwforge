"""把「范围 + 单元标注 + 区域 + 铺铜」拼成一条给智能体的 PCB 任务指令。

为什么单独成模块：`ui.py` 里拼字符串没法离线测试，而提示词的质量直接决定智能体
能不能干活。这里只做纯文本，不碰 wx，因此可以用真实工程跑出样本对比。

取舍（2026-12-13 按用户反馈重写）：
- 只带**命中范围**的单元；范围是「自定义」时按文字里的位号/单元名反查单元。
- 关键信号/环路/电源脚都要带**节点路径**，只留线宽线距是不够的。
- 区域不再写「按当前 PCB 实际器件位置自动生成」这类模板话，改成具体 bbox 数字。
- 设长度上限，超了先砍路径长度，不砍范围与网络清单。
"""

from __future__ import annotations

import json
import re
from pathlib import Path

MAX_CHARS = 4200
PATH_MAX = 200

BOILERPLATE = "按当前 PCB 实际器件位置自动生成"


def _load_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return default


def load_project(root: Path) -> dict:
    hw = _load_json(root / "hw" / "hw.json", {})
    layout = _load_json(root / "hw" / "pcb" / "layout.json", {})
    units = []
    for unit_file in sorted((root / "hw" / "units").glob("*/unit.json")):
        unit = _load_json(unit_file, None)
        if unit:
            units.append(unit)
    return {"hw": hw, "layout": layout, "units": units}


REF_RE = re.compile(r"(?<![A-Za-z0-9])([A-Z]{1,3}\d{1,3})(?![0-9])")


def infer_units(scope: dict, project: dict) -> list[dict]:
    """Which units the task actually touches."""
    units = project.get("units") or []
    kind = scope.get("kind")
    if kind == "unit" and scope.get("unitId"):
        hit = [u for u in units if u.get("id") == scope.get("unitId")]
        return hit or units
    if kind == "custom":
        text = scope.get("prompt") or ""
        refs = set(REF_RE.findall(text))
        matched = []
        for unit in units:
            refs_of_unit = {p.get("ref") for p in unit.get("keyParts") or []}
            # 关键器件按 "Q4~Q9" 这种区间写法时，退化成前缀匹配
            if refs & refs_of_unit:
                matched.append(unit)
                continue
            if any(any(r and r in (p.get("ref") or "") for r in refs) for p in unit.get("keyParts") or []):
                matched.append(unit)
                continue
            if unit.get("id") in text or (unit.get("title") or "") in text:
                matched.append(unit)
        return matched or units
    return units


def _fmt_rect(region: dict) -> str:
    rect = region.get("rect") or {}
    if rect:
        return "x%.1f..%.1f y%.1f..%.1f（%.1f×%.1f）" % (
            rect.get("x", 0), rect.get("x", 0) + rect.get("w", 0),
            rect.get("y", 0), rect.get("y", 0) + rect.get("h", 0),
            rect.get("w", 0), rect.get("h", 0),
        )
    points = region.get("polygon") or []
    if points:
        xs = [p[0] for p in points]
        ys = [p[1] for p in points]
        return "多边形 %d 点，x%.1f..%.1f y%.1f..%.1f" % (len(points), min(xs), max(xs), min(ys), max(ys))
    return "未画"


def _clip(text: str, limit: int = PATH_MAX) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _params(pref_params: dict) -> str:
    """只把公认的数值参数压成 w/clr，其它约束单独走一行，别糊在标题后面。"""
    codes = {"widthMm": "w", "clearanceMm": "clr", "lengthMaxMm": "len≤",
             "areaMaxMm2": "area≤", "viaCount": "via", "isolationMm": "iso", "spacingMm": "gap"}
    kept = [f"{codes[k]}{v}" for k, v in (pref_params or {}).items() if k in codes and v not in (None, "", 0)]
    return " ".join(kept)


def _extra_constraints(pref_params: dict) -> str:
    codes = {"widthMm", "clearanceMm", "lengthMaxMm", "areaMaxMm2", "viaCount", "isolationMm", "spacingMm"}
    extra = [f"{k}={v}" for k, v in (pref_params or {}).items() if k not in codes and v not in (None, "", 0)]
    return "，".join(extra)


def _unit_block(unit: dict) -> list[str]:
    lines = [f"## 单元 {unit.get('id')} {unit.get('title', '')}（{unit.get('sheet', '')}）"]

    parts = unit.get("keyParts") or []
    if parts:
        lines.append("关键器件：")
        for part in parts:
            periph = "；外围：" + ", ".join(part.get("peripherals") or []) if part.get("peripherals") else ""
            lines.append(f"- {part.get('ref')} {part.get('value', '')} — {part.get('role', '')}{periph}")

    signals = unit.get("criticalSignals") or []
    if signals:
        lines.append("关键信号（含节点路径）：")
        for signal in signals:
            constraints = signal.get("constraints") or {}
            params = _params(constraints)
            lines.append(f"- `{signal.get('net')}`" + (f"  {params}" if params else ""))
            path = signal.get("path") or " → ".join(signal.get("nodes") or [])
            if path:
                lines.append(f"  路径：{_clip(path)}")
            if signal.get("treatment"):
                lines.append(f"  处理：{_clip(signal['treatment'], 120)}")
            extra = _extra_constraints(constraints)
            if extra:
                lines.append(f"  约束：{_clip(extra, 100)}")

    loops = unit.get("loops") or []
    if loops:
        lines.append("环路（含路径）：")
        for loop in loops:
            path = loop.get("path") or " → ".join(loop.get("nodes") or [])
            lines.append(f"- {loop.get('name')}：{_clip(path)}")
            if loop.get("treatment"):
                lines.append(f"  处理：{_clip(loop['treatment'], 100)}")

    pins = unit.get("powerPins") or []
    if pins:
        lines.append("电源脚：")
        for pin in pins:
            lines.append(f"- {pin.get('ref')}.{pin.get('pin')} → {pin.get('net')}：{_clip(pin.get('handling'), 80)}")
    lines.append("")
    return lines


def build_instruction(root: Path, scope: dict, agent: str, project: dict | None = None) -> str:
    project = project or load_project(Path(root))
    hw = project["hw"]
    layout = project["layout"]
    units = infer_units(scope, project)

    pcb = hw.get("pcb") or {}
    scope_kind = {"global": "整板", "unit": "单元", "custom": "自定义"}.get(scope.get("kind"), scope.get("kind"))
    head = [f"【PCB {agent}】范围：{scope_kind}" + (f" — {scope['prompt']}" if scope.get("prompt") else "")]
    head.append(
        "工程 %s｜板 %s×%s mm %s 层｜顶层 %s"
        % (hw.get("name", ""), pcb.get("widthMm", "?"), pcb.get("heightMm", "?"),
           pcb.get("layers", "?"), (hw.get("kicad") or {}).get("sch", ""))
    )
    head.append("")
    head.append("## 本次范围")
    head.append("- 命中单元：" + ("、".join(f"{u.get('id')} {u.get('title', '')}" for u in units) or "（无）"))
    if scope.get("prompt"):
        head.append(f"- 用户要求：{scope['prompt']}")
    head.append("- 只动上面范围内的器件与网络；其它单元、别的位号一律不碰；不重排位号。")
    head.append("")

    body: list[str] = []
    for unit in units:
        body.extend(_unit_block(unit))

    regions = [r for r in layout.get("regions") or [] if r.get("rect") or r.get("polygon")]
    if regions:
        body.append("## 区域（当前板实测坐标）")
        wanted = {u.get("id") for u in units}
        for region in regions:
            unit_id = region.get("unitId")
            # 非整板范围就只留命中单元的区域，别把别的单元塞进提示词
            if scope.get("kind") != "global" and unit_id and unit_id not in {u.get("id") for u in units}:
                continue
            label = region.get("label") or region.get("unitId") or "未分配"
            if region.get("unitId") and not str(label).startswith(str(region.get("unitId"))):
                label = f"{region.get('unitId')} {label}"
            note = region.get("notes") or ""
            note = "" if BOILERPLATE in note else note
            body.append(f"- {label}：{_fmt_rect(region)}" + (f"；备注：{_clip(note, 60)}" if note else ""))
        body.append("")

    guides = layout.get("guides") or []
    if guides:
        body.append("## 走线指引")
        for guide in guides:
            body.append(
                "- %s %s mm，%d 点%s"
                % (guide.get("net"), guide.get("widthMm", "?"), len(guide.get("points") or []),
                   f"；{_clip(guide.get('notes'), 60)}" if guide.get("notes") else "")
            )
        body.append("")

    pours = layout.get("pours") or []
    body.append("## 铺铜")
    board = layout.get("board") or {}
    bx, by = float(board.get("x") or 0.0), float(board.get("y") or 0.0)
    bw, bh = float(board.get("widthMm") or 0.0), float(board.get("heightMm") or 0.0)
    board_rect = "%.1f,%.1f:%.1f,%.1f" % (bx + 0.5, by + 0.5, bx + bw - 0.5, by + bh - 0.5) if bw and bh else "x0,y0:x1,y1"
    if pours:
        for pour in pours:
            layers = "/".join(pour.get("layers") or [])
            rect = pour.get("rect") or {}
            shape = "（%.1f,%.1f %.1f×%.1f）" % (rect.get("x", 0), rect.get("y", 0), rect.get("w", 0), rect.get("h", 0)) if rect else ""
            body.append(f"- {pour.get('net')} on {layers}，优先级 {pour.get('priority', 0)}{shape}")
        body.append("- 落板：`py -m hwforge.pcb.cli file-pours --board <板文件> --layout hw/pcb/layout.json`，之后 refill + DRC。")
    else:
        body.append("- layout.json 里 pours 为空；需要铺地就按整板 GND 铺：")
        body.append(
            f"  `py -m hwforge.pcb.cli file-pour --board <板文件> --net GND --layers F.Cu,B.Cu --rect {board_rect}`"
        )
        body.append("- 铺完必须 refill（pcbnew 里按 B）再跑 DRC，否则判不出真实间距。")
    body.append("")

    body.append("## 交付方式（重要）")
    body.append("- **不要改 `.kicad_pcb`**。把结果写成补丁 JSON：`hw/pcb/patches/<任务id>.json`，插件会高亮预览，用户点「应用补丁」才落板。")
    body.append("- 补丁格式 `hwforge/patch@1`，`ops` 只认 track / via / zone：")
    body.append("""```json
{"schema": "hwforge/patch@1", "id": "<任务id>", "task": "<任务id>", "summary": "一句话说明改了什么",
 "ops": [
   {"op": "track", "net": "Net-(U5-BST)", "layer": "F.Cu", "width": 0.25,
    "points": [[173.15, 104.85], [174.0, 104.0], [174.092, 103.4]]},
   {"op": "via", "net": "GND", "x": 120.0, "y": 60.0, "size": 0.6, "drill": 0.3},
   {"op": "zone", "net": "GND", "layers": ["B.Cu"], "rect": {"x": 106.5, "y": 45.5, "w": 84, "h": 119}}
 ]}
```""")
    body.append("- 坐标用板子上的绝对毫米值（和 `.kicad_pcb` 一致）；一条 track 的 `points` 是折线，相邻点之间连成线段。")
    body.append("- 写完后把 `hw/tasks/<任务id>.json` 的 state 改成 done，并写 `res-<任务id>.json`（summary、改动清单、预期 DRC 影响）。")

    text = "\n".join(head + body)
    if len(text) > MAX_CHARS:
        head_len = len("\n".join(head))
        budget = max(800, MAX_CHARS - head_len)
        trimmed: list[str] = []
        used = 0
        for line in body:
            if used + len(line) > budget:
                break
            trimmed.append(line)
            used += len(line) + 1
        text = "\n".join(head + trimmed)
    return text
