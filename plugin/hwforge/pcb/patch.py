"""补丁（patch）：智能体只写这个 JSON，不碰 .kicad_pcb；插件负责预览、应用、放弃。

设计原因（2026-12-13 用户要求）：智能体直接改板文件，用户看不见改了什么，也无法否决。
改成"先出补丁 → 插件渲染高亮 → 用户点应用/放弃 → 应用后重开板"。

补丁格式 `hwforge/patch@1`：

```json
{
  "schema": "hwforge/patch@1",
  "id": "patch-20261213-120000",
  "task": "req-20261213-115959-001",
  "summary": "布通 U5 buck 的 BST/SW/FB/EN 四条网络",
  "ops": [
    {"op": "track", "net": "Net-(U5-BST)", "layer": "F.Cu", "width": 0.25,
     "points": [[173.15, 104.85], [174.0, 104.0], [174.092, 103.4]]},
    {"op": "via", "net": "GND", "x": 120.0, "y": 60.0, "size": 0.6, "drill": 0.3},
    {"op": "zone", "net": "GND", "layers": ["B.Cu"], "rect": {"x": 106.5, "y": 45.5, "w": 84, "h": 119}}
  ]
}
```

`ops` 只认 track / via / zone 三种；不认识的 op 会被列进 `warnings` 并跳过，绝不猜测。
"""

from __future__ import annotations

import json
import shutil
import time
from pathlib import Path

from . import pcb_file

SCHEMA = "hwforge/patch@1"
PATCH_DIR = ("hw", "pcb", "patches")


def patch_dir(root: Path) -> Path:
    folder = Path(root).joinpath(*PATCH_DIR)
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def load_patch(path: str | Path) -> dict:
    """Read and validate a patch; never raises for content problems."""
    path = Path(path)
    warnings: list[str] = []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"JSON 解析失败：{exc}", "path": str(path), "ops": [], "warnings": warnings}

    if data.get("schema") != SCHEMA:
        warnings.append(f"schema 不是 {SCHEMA}（实际 {data.get('schema')!r}），仍尝试按新格式解析")

    ops_in = data.get("ops")
    if not isinstance(ops_in, list) or not ops_in:
        return {"ok": False, "error": "补丁没有 ops", "path": str(path), "ops": [], "warnings": warnings}

    ops: list[dict] = []
    for index, raw in enumerate(ops_in):
        if not isinstance(raw, dict):
            warnings.append(f"ops[{index}] 不是对象，已跳过")
            continue
        kind = raw.get("op")
        if kind == "track":
            points = raw.get("points") or []
            if len(points) < 2:
                warnings.append(f"ops[{index}] track 少于 2 个点，已跳过")
                continue
            try:
                pts = [(float(p[0]), float(p[1])) for p in points]
            except Exception:  # noqa: BLE001
                warnings.append(f"ops[{index}] track 点位非法，已跳过")
                continue
            ops.append({
                "op": "track", "net": raw.get("net") or "", "layer": raw.get("layer") or "F.Cu",
                "width": float(raw.get("width") or 0.25), "points": pts,
            })
        elif kind == "via":
            try:
                ops.append({
                    "op": "via", "net": raw.get("net") or "",
                    "x": float(raw["x"]), "y": float(raw["y"]),
                    "size": float(raw.get("size") or 0.6), "drill": float(raw.get("drill") or 0.3),
                })
            except Exception:  # noqa: BLE001
                warnings.append(f"ops[{index}] via 坐标非法，已跳过")
        elif kind == "zone":
            rect = raw.get("rect") or {}
            if not raw.get("net") or not rect:
                warnings.append(f"ops[{index}] zone 缺 net/rect，已跳过")
                continue
            ops.append({
                "op": "zone", "net": raw.get("net"), "layers": raw.get("layers") or ["F.Cu"],
                "rect": {
                    "x": float(rect.get("x", 0)), "y": float(rect.get("y", 0)),
                    "w": float(rect.get("w", 0)), "h": float(rect.get("h", 0)),
                },
            })
        else:
            warnings.append(f"ops[{index}] 未知 op {kind!r}，已跳过")

    return {
        "ok": bool(ops),
        "path": str(path),
        "id": data.get("id") or path.stem,
        "task": data.get("task") or "",
        "summary": data.get("summary") or "",
        "createdAt": data.get("createdAt") or "",
        "ops": ops,
        "warnings": warnings,
    }


def segments_of(op: dict) -> list[dict]:
    """A polyline track op becomes consecutive segments."""
    out = []
    points = op["points"]
    for (x1, y1), (x2, y2) in zip(points, points[1:]):
        out.append({"layer": op["layer"], "x1": x1, "y1": y1, "x2": x2, "y2": y2, "width": op["width"]})
    return out


def geometry(patch: dict) -> dict:
    """Flatten a patch into what the preview draws."""
    tracks, vias, zones = [], [], []
    for op in patch.get("ops") or []:
        if op["op"] == "track":
            tracks.extend(segments_of(op))
        elif op["op"] == "via":
            vias.append({"x": op["x"], "y": op["y"], "size": op["size"], "net": op["net"]})
        elif op["op"] == "zone":
            zones.append(op)
    return {"tracks": tracks, "vias": vias, "zones": zones}


def describe(patch: dict) -> list[str]:
    """Human lines for the side panel."""
    rows = []
    nets: dict[str, int] = {}
    for op in patch.get("ops") or []:
        nets[op.get("net") or "?"] = nets.get(op.get("net") or "?", 0) + 1
    for net, count in sorted(nets.items()):
        rows.append(f"{net}：{count} 个操作")
    return rows


def apply_patch(board_path: str | Path, patch: dict, backup_dir: str | Path | None = None) -> dict:
    """Write the patch into the board file (with a backup) and report what changed."""
    board_path = Path(board_path)
    backup = None
    if backup_dir:
        backup_dir = Path(backup_dir)
        backup_dir.mkdir(parents=True, exist_ok=True)
        backup = backup_dir / f"{board_path.name}.bak_patch_{time.strftime('%Y%m%d_%H%M%S')}"
        shutil.copyfile(board_path, backup)

    by_net: dict[str, dict] = {}
    for op in patch.get("ops") or []:
        if op["op"] == "track":
            entry = by_net.setdefault(op["net"], {"segments": [], "vias": [], "width": op["width"]})
            entry["segments"].extend(segments_of(op))
            entry["width"] = max(entry["width"], op["width"])
        elif op["op"] == "via":
            entry = by_net.setdefault(op["net"], {"segments": [], "vias": [], "width": 0.25})
            entry["vias"].append((op["x"], op["y"]))

    written = []
    for net, entry in by_net.items():
        if not entry["segments"] and not entry["vias"]:
            continue
        written.append(pcb_file.apply_tracks(board_path, net, entry["segments"], entry["vias"], entry["width"]))

    poured = []
    for op in patch.get("ops") or []:
        if op["op"] != "zone":
            continue
        rect = op["rect"]
        poured.append(pcb_file.apply_pour(
            board_path, op["net"], op["layers"],
            rect["x"], rect["y"], rect["x"] + rect["w"], rect["y"] + rect["h"],
        ))

    return {
        "ok": True,
        "backup": str(backup) if backup else None,
        "tracks": sum(w["segments"] for w in written),
        "vias": sum(w["vias"] for w in written),
        "zones": sum(len(p.get("added") or []) for p in poured),
        "nets": sorted(by_net),
    }


def archive(patch_path: str | Path, root: str | Path, keep: bool) -> str:
    """Move the patch out of the way: applied/ or rejected/."""
    patch_path = Path(patch_path)
    folder = patch_dir(Path(root)) / ("applied" if keep else "rejected")
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / patch_path.name
    if target.exists():
        target = folder / f"{patch_path.stem}-{time.strftime('%H%M%S')}{patch_path.suffix}"
    shutil.move(str(patch_path), str(target))
    return str(target)
