"""PCB 侧「偏好」数据模型：从原理图标注导入，或手工添加。

偏好分五类：
- critical_signal / loop / power_pin：沿用原理图的节点路径 + 处理策略，另外带线宽/线距；
- isolation：区域之间的隔离距离；
- layout：器件间距等布局约束。

偏好既写进 `layout.json`，也参与提示词与布线默认线宽（按网络名匹配）。
"""

from __future__ import annotations

import json
import uuid
from pathlib import Path

KINDS = {
    "critical_signal": "关键信号",
    "loop": "环路",
    "power_pin": "电源",
    "isolation": "隔离",
    "layout": "布局",
    "project": "工程",
}

# 各类型默认参数
# 注意：这些“默认值”一律留空（0 = 未设定），不得替用户猜参数；
# 只有用户显式填写或工程规则给出时才写具体数值。
DEFAULTS = {
    "critical_signal": {"widthMm": 0, "clearanceMm": 0, "lengthMaxMm": 0},
    "loop": {"widthMm": 0, "clearanceMm": 0, "areaMaxMm2": 0},
    "power_pin": {"widthMm": 0, "clearanceMm": 0},
    "isolation": {"isolationMm": 0, "between": ""},
    "layout": {"spacingMm": 0, "between": ""},
}

PRESETS = {
    "critical_signal": ["短直优先，避免绕远", "包地屏蔽", "差分等长", "远离开关节点", "开尔文连接"],
    "loop": ["面积最小", "输入电容就近", "内层整片回流", "单点接地", "自举电容紧贴"],
    "power_pin": ["就近去耦", "按电流定线宽", "多点过孔", "内层铜皮", "磁珠隔离"],
    "isolation": ["功率级与模拟区隔离", "高压与低压隔离", "开关节点与采样走线隔离"],
    "layout": ["功率器件留散热间距", "去耦电容贴脚", "连接器远离板边", "晶振靠近 MCU"],
}


def new_id(kind: str) -> str:
    return f"pref-{kind[:3]}-{uuid.uuid4().hex[:6]}"


def preference(kind: str, **fields) -> dict:
    base = {
        "id": new_id(kind),
        "kind": kind,
        "kindLabel": KINDS.get(kind, kind),
        "name": fields.pop("name", ""),
        "notes": fields.pop("notes", ""),
        "params": {**DEFAULTS.get(kind, {}), **(fields.pop("params", {}) or {})},
        "source": fields.pop("source", "manual"),
    }
    base.update(fields)
    return base


def schematic_key(pref: dict) -> str:
    """Stable identity for a preference derived from unit.json."""
    return "|".join(
        [
            str(pref.get("unitId") or ""),
            str(pref.get("kind") or ""),
            str(pref.get("name") or pref.get("path") or pref.get("net") or ""),
        ]
    )


def import_from_project(root: Path) -> dict:
    """Read hw/units/*/unit.json and turn annotations into preferences."""
    units_dir = root / "hw" / "units"
    out: list[dict] = []
    if not units_dir.exists():
        return {"added": [], "count": 0}

    for unit_dir in sorted(p for p in units_dir.iterdir() if p.is_dir()):
        unit_file = unit_dir / "unit.json"
        if not unit_file.exists():
            continue
        try:
            unit = json.loads(unit_file.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            continue
        unit_id = unit.get("id") or unit_dir.name

        for signal in unit.get("criticalSignals") or []:
            constraints = signal.get("constraints") or {}
            out.append(
                preference(
                    "critical_signal",
                    name=f"{unit_id} {signal.get('net') or '信号'}",
                    net=signal.get("net") or "",
                    nodes=list(signal.get("nodes") or []),
                    path=signal.get("path") or " → ".join(signal.get("nodes") or []),
                    notes=signal.get("treatment") or "",
                    unitId=unit_id,
                    params={
                        "widthMm": constraints.get("widthMm", 0),
                        "clearanceMm": constraints.get("clearanceMm", 0),
                        "lengthMaxMm": constraints.get("lengthMm", 0),
                    },
                    source="schematic",
                )
            )
        for loop in unit.get("loops") or []:
            out.append(
                preference(
                    "loop",
                    name=f"{unit_id} {loop.get('name') or '环路'}",
                    nodes=list(loop.get("nodes") or []),
                    path=loop.get("path") or " → ".join(loop.get("nodes") or []),
                    notes=loop.get("treatment") or "",
                    unitId=unit_id,
                    closed=bool(loop.get("closed")),
                    params=dict(DEFAULTS["loop"]),
                    source="schematic",
                )
            )
        for pin in unit.get("powerPins") or []:
            out.append(
                preference(
                    "power_pin",
                    name=f"{unit_id} {pin.get('ref')}.{pin.get('pin')} → {pin.get('net')}",
                    net=pin.get("net") or "",
                    nodes=[f"{pin.get('ref')}.{pin.get('pin')}"] if pin.get("ref") else [],
                    notes=pin.get("handling") or "",
                    unitId=unit_id,
                    params=dict(DEFAULTS["power_pin"]),
                    source="schematic",
                )
            )
    # Project-wide preferences (器件库/工艺/电气约束…) come from hw.json.
    hw_file = root / "hw" / "hw.json"
    if hw_file.exists():
        try:
            hw = json.loads(hw_file.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            hw = {}
        for item in hw.get("preferences") or []:
            label = item.get("kindLabel") or item.get("kind") or "工程"
            out.append(
                preference(
                    "project",
                    name=f"工程偏好：{label}",
                    net="",
                    nodes=[],
                    notes=item.get("value") or "",
                    params={},
                    source="schematic",
                )
            )

    return {"added": out, "count": len(out)}


def merge(root: Path, layout: dict) -> list[dict]:
    """Unified preference list: schematic annotations (with PCB overrides) + PCB-only ones.

    `unit.json` stays the single source of truth for signals/loops/power pins. The PCB
    keeps only `overrides` (per-key tweaks) and `hidden` (dismissed keys) plus its own
    isolation/layout entries, so a schematic edit shows up on the next sync.
    """
    overrides = layout.get("overrides") or {}
    hidden = set(layout.get("hidden") or [])
    merged: list[dict] = []

    for pref in import_from_project(root)["added"]:
        key = schematic_key(pref)
        pref["key"] = key
        if key in hidden:
            continue
        tweak = overrides.get(key) or {}
        if tweak.get("params"):
            pref["params"].update(tweak["params"])
        if tweak.get("notes"):
            pref["notes"] = tweak["notes"]
        if tweak:
            pref["overridden"] = True
        merged.append(pref)

    for pref in layout.get("preferences") or []:
        if pref.get("source") == "schematic" or "key" in pref:
            continue  # stale snapshot rows; regenerated from unit.json
        merged.append(pref)
    return merged


def snapshot_for_prompt(merged: list[dict]) -> list[dict]:
    """What gets cached in layout.json so the prompt renderer can read it."""
    return [
        {
            "id": p.get("id"),
            "key": p.get("key"),
            "kind": p.get("kind"),
            "kindLabel": p.get("kindLabel"),
            "name": p.get("name"),
            "net": p.get("net"),
            "nodes": p.get("nodes"),
            "path": p.get("path"),
            "notes": p.get("notes"),
            "params": p.get("params"),
            "source": p.get("source"),
            "unitId": p.get("unitId"),
            "overridden": bool(p.get("overridden")),
        }
        for p in merged
    ]


def units_mtime(root: Path) -> float:
    """Latest mtime of hw/units/*/unit.json, used to detect schematic edits."""
    units_dir = root / "hw" / "units"
    latest = 0.0
    if not units_dir.exists():
        return latest
    for unit_file in units_dir.glob("*/unit.json"):
        try:
            latest = max(latest, unit_file.stat().st_mtime)
        except OSError:
            continue
    return latest


def width_for_net(preferences: list[dict], net: str, default: float = 0.25) -> float:
    """Per-net track width from the strongest matching preference."""
    priority = {"critical_signal": 0, "power_pin": 1, "loop": 2}
    matches = [
        p for p in preferences
        if net and p.get("kind") in priority and (p.get("net") == net)
    ]
    if not matches:
        return default
    best = sorted(matches, key=lambda p: priority[p["kind"]])[0]
    try:
        return float((best.get("params") or {}).get("widthMm", default))
    except (TypeError, ValueError):
        return default


CODES = {
    "widthMm": "w",
    "clearanceMm": "clr",
    "lengthMaxMm": "len≤",
    "areaMaxMm2": "area≤",
    "viaCount": "via",
    "isolationMm": "iso",
    "spacingMm": "gap",
    "between": "between",
}


def describe(pref: dict) -> str:
    params = pref.get("params") or {}
    detail = " ".join(
        f"{CODES.get(key, key)}{value}" for key, value in params.items() if value not in (None, "", 0)
    )
    label = pref.get("name") or pref.get("path") or ""
    kind = pref.get("kindLabel", pref.get("kind"))
    text = f"{kind} {label}"
    if detail:
        text += f"  {detail}"
    return text
