"""按“当前工作范围”生成/存取提示词草稿。

范围 = 全局 / 某单元 / 自定义。所有内容都按范围裁剪：只保留与该范围相关的
区域、指引、偏好（以及工程级偏好），避免把整板信息塞进一次任务。
"""

from __future__ import annotations

import json
import time
from pathlib import Path


def scope_key(scope: dict) -> str:
    kind = scope.get("kind") or "global"
    unit = scope.get("unitId") or ""
    return f"{kind}-{unit}".strip("-") if unit else kind


def target_of(scope: dict) -> str:
    return "sch" if (scope.get("target") or "pcb") == "sch" else "pcb"


def prompt_path(root: Path, scope: dict) -> Path:
    """The file the agent writes (AI version)."""
    return Path(root) / "hw" / "prompts" / f"{target_of(scope)}-{scope_key(scope)}.md"


def draft_path(root: Path, scope: dict) -> Path:
    """The deterministic draft this window generated."""
    return Path(root) / "hw" / "prompts" / f"draft-{target_of(scope)}-{scope_key(scope)}.md"


def _matches(item: dict, scope: dict) -> bool:
    if (scope.get("kind") or "global") != "unit":
        return True
    unit = scope.get("unitId")
    return (item.get("unitId") or "") == unit


def build_schematic(scope: dict, hw: dict) -> str:
    """Schematic-side prompt: unit annotations, no PCB geometry."""
    hw = hw or {}
    kind = scope.get("kind") or "global"
    units = hw.get("units") or []
    if kind == "unit":
        units = [u for u in units if u.get("id") == scope.get("unitId")] or units
    lines = [f"# {hw.get('name', '')} 原理图标注提示词".strip(), "", "## 范围"]
    if kind == "unit":
        lines.append(f"- 只处理单元 {scope.get('unitId')} 的原理图标注，不改其它单元。")
    elif kind == "custom":
        lines.append(f"- 自定义范围：{scope.get('prompt') or '（未填写）'}")
    else:
        lines.append("- 整板原理图（所有单元）。")
    if scope.get("prompt") and kind != "custom":
        lines.append(f"- 附加约束：{scope['prompt']}")

    pref_items = hw.get("projectPreferences") or hw.get("preferences") or []
    if pref_items:
        lines += ["", "## 工程偏好"]
        for item in pref_items:
            lines.append(f"- {item.get('kindLabel') or item.get('kind')}：{item.get('value') or ''}")

    for unit in units:
        uid = unit.get("id")
        folder_units = hw.get("_units_detail") or {}
        detail = folder_units.get(uid) or {}
        lines += ["", f"## {uid} {unit.get('title', '')}"]
        for title, key in (("关键信号", "criticalSignals"), ("环路", "loops"), ("电源脚", "powerPins")):
            rows = detail.get(key) or []
            lines.append(f"### {title}")
            if not rows:
                lines.append("- （无）")
                continue
            for row in rows:
                subject = row.get("net") or row.get("name") or f"{row.get('ref', '')}.{row.get('pin', '')}"
                path = row.get("path") or " → ".join(row.get("nodes") or [])
                note = row.get("treatment") or row.get("handling") or ""
                lines.append(f"- {subject}：{path}" + (f"；{note}" if note else ""))
    # 单元标注原样引用：AI 只能剔除不相关内容，不得改写用户意图
    if kind == "unit":
        detail = (hw.get("_units_detail") or {}).get(scope.get("unitId")) or {}
        if not detail:
            for unit in units:
                if unit.get("id") == scope.get("unitId"):
                    detail = (hw.get("_units_detail") or {}).get(unit.get("id")) or {}
                    break
        lines += ["", "## 单元标注（原样引用，不要改写）"]
        for title, key in (("关键信号", "criticalSignals"), ("环路", "loops"), ("电源脚", "powerPins")):
            lines.append(f"### {title}")
            rows = detail.get(key) or []
            if not rows:
                lines.append("- （无）")
                continue
            for row in rows:
                subject = row.get("net") or row.get("name") or f"{row.get('ref', '')}.{row.get('pin', '')}"
                path = row.get("path") or " → ".join(row.get("nodes") or [])
                note = row.get("treatment") or row.get("handling") or ""
                lines.append(f"- {subject}：{path}｜策略：{note or '（未填）'}")
        board_prefs = hw.get("boardPrefs") or []
        lines += ["", "## 板层与堆叠（PCB 偏好）"]
        if board_prefs:
            for item in board_prefs:
                lines.append(f"- {item.get('kindLabel') or item.get('kind')}：{item.get('value') or '待确认'}")
        else:
            lines.append("- 板厚 / 层数 / 堆叠 / 电源层分配：待确认（PCB 偏好未填写）")

    text = "\n".join(lines)
    # 板级偏好对所有 pcb 范围都有效（custom/global 也要写出来）
    if target_of(scope) == "pcb" and "板层与堆叠" not in text:
        board_prefs = hw.get("boardPrefs") or []
        extra = ["", "## 板层与堆叠（PCB 偏好）"]
        if board_prefs:
            for item in board_prefs:
                extra.append(f"- {item.get('kindLabel') or item.get('kind')}：{item.get('value') or '待确认'}")
        else:
            extra.append("- 板厚 / 层数 / 堆叠 / 电源层分配：待确认（PCB 偏好未填写）")
        text = text.rstrip() + "\n" + "\n".join(extra) + "\n"
    if target_of(scope) == "pcb" and ("## 要求" in text):
        pass
    return text


def build(scope: dict, preferences: list[dict], regions: list[dict], guides: list[dict], hw: dict | None = None) -> str:
    """Deterministic draft shown before the agent rewrites it."""
    hw = hw or {}
    if target_of(scope) == "sch":
        return build_schematic(scope, hw)
    kind = scope.get("kind") or "global"
    label = {"global": "整板", "unit": scope.get("unitId") or "单元", "custom": "自定义范围"}.get(kind, kind)
    title = hw.get("name") or ""
    lines = [
        f"# {title} {label} 工作提示词".strip(),
        "",
        "## 范围",
    ]
    if kind == "unit":
        lines.append(f"- 只处理单元 {scope.get('unitId')} 的器件、网络与区域，其它单元不要动。")
        unit = next((u for u in hw.get("units") or [] if u.get("id") == scope.get("unitId")), None)
        if unit:
            lines.append(f"- 单元：{unit.get('id')} {unit.get('title', '')}（sheet {unit.get('sheet', '')}）")
    elif kind == "custom":
        lines.append(f"- 自定义范围：{scope.get('prompt') or '（未填写）'}")
    else:
        lines.append("- 整板范围。")
    if scope.get("prompt"):
        lines.append(f"- 附加约束：{scope['prompt']}")

    regions_in_scope = [r for r in regions if _matches(r, scope)]
    guides_in_scope = [g for g in guides if _matches(g, scope)]
    prefs_in_scope = [p for p in preferences if p.get("kind") == "project" or _matches(p, scope)]

    lines += ["", "## 区域"]
    if regions_in_scope:
        for region in regions_in_scope:
            shape = f"多边形 {len(region.get('polygon') or [])} 点" if region.get("polygon") else "矩形"
            note = region.get("notes") or "无备注"
            lines.append(f"- {region.get('unitId') or region.get('id')}（{shape}）：{note}")
    else:
        lines.append("- （本范围暂无区域）")

    lines += ["", "## 走线指引"]
    if guides_in_scope:
        for guide in guides_in_scope:
            points = " → ".join(f"{x},{y}" for x, y in (guide.get("points") or []))
            lines.append(f"- {guide.get('net')}：{guide.get('layer', 'F.Cu')}，{points}；{guide.get('notes') or ''}")
    else:
        lines.append("- （本范围暂无指引）")

    lines += ["", "## 偏好"]
    for pref in prefs_in_scope:
        params = " ".join(f"{k}={v}" for k, v in (pref.get("params") or {}).items() if v not in (None, "", 0))
        lines.append(f"- {pref.get('kindLabel') or pref.get('kind')}：{pref.get('name') or ''} {params}".strip())
    if not prefs_in_scope:
        lines.append("- （无）")

    lines += ["", "## 要求", "- 只输出与本范围有关的内容；不要提及其它单元。", "- 信息不足时先问，不要编造网络名或位号。", ""]
    return "\n".join(lines)


def load(root: Path, scope: dict) -> str | None:
    """AI-written version, if the agent already produced it."""
    try:
        return prompt_path(root, scope).read_text(encoding="utf-8")
    except OSError:
        return None


def load_draft(root: Path, scope: dict) -> str | None:
    try:
        return draft_path(root, scope).read_text(encoding="utf-8")
    except OSError:
        return None


def status(root: Path, scope: dict) -> dict:
    """Which version exists, and whether a rewrite task is still pending."""
    import glob

    ai_file = prompt_path(root, scope)
    draft_file = draft_path(root, scope)
    pending = 0
    try:
        for name in glob.glob(str(Path(root) / "hw" / "tasks" / "req-*.json")):
            data = json.loads(Path(name).read_text(encoding="utf-8"))
            if data.get("type") == "prompt.rewrite" and data.get("state") == "pending":
                pending += 1
    except Exception:  # noqa: BLE001
        pending = 0
    return {
        "has_ai": ai_file.exists(),
        "has_draft": draft_file.exists(),
        "ai_updated": ai_file.stat().st_mtime if ai_file.exists() else None,
        "pending": pending,
    }


def save_draft(root: Path, scope: dict, text: str) -> Path:
    path = draft_path(root, scope)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text.rstrip() + "\n", encoding="utf-8")
    return path


def save(root: Path, scope: dict, text: str, source: str = "agent") -> Path:
    path = prompt_path(root, scope)
    path.parent.mkdir(parents=True, exist_ok=True)
    header = f"<!-- source: {source}; updated: {time.strftime('%Y-%m-%d %H:%M:%S')} -->\n"
    path.write_text(header + text.rstrip() + "\n", encoding="utf-8")
    return path


def write_task(root: Path, scope: dict, draft: str, task_type: str = "prompt.rewrite") -> dict:
    """Ask the bound agent to rewrite the prompt for this scope."""
    tasks = Path(root) / "hw" / "tasks"
    tasks.mkdir(parents=True, exist_ok=True)
    task_id = f"req-{time.strftime('%Y%m%d-%H%M%S')}-{int(time.time() * 1000) % 1000:03d}"
    instruction = "\n".join(
        [
            f"【重写提示词】目标：{target_of(scope)} / 范围：{scope.get('kind')}"
            + (f" / {scope.get('unitId')}" if scope.get("unitId") else ""),
            f"目标文件：hw/prompts/{target_of(scope)}-{scope_key(scope)}.md",
            "",
            "要求：",
            "1. 只写当前范围相关内容（该单元的器件、网络、区域、指引、偏好），不要提及其它单元；",
            "2. 结构：范围 / 目标 / 关键网络与约束 / 布局要点 / 布线要点 / 验收标准；",
            "3. 不要编造位号或网络名；不确定就写“待确认”；",
            "4. 完成后把文件写到上面的目标路径，并把本任务 state 改为 done。",
            "",
            "当前草稿：",
            draft,
        ]
    )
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
    (tasks / f"{task_id}.json").write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return payload


_build_inner = build


def build(scope, preferences, regions, guides, hw=None):  # noqa: F811
    """Wrap the original builder: board-level preferences always reach the prompt."""
    hw = hw or {}
    text = _build_inner(scope, preferences, regions, guides, hw)
    if target_of(scope) == "pcb" and "板层与堆叠" not in text:
        items = hw.get("boardPrefs") or []
        lines = ["", "## 板层与堆叠（PCB 偏好）"]
        if items:
            lines += [f"- {i.get('kindLabel') or i.get('kind')}：{i.get('value') or '待确认'}" for i in items]
        else:
            lines.append("- 板厚 / 层数 / 堆叠 / 电源层分配：待确认（PCB 偏好未填写）")
        text = text.rstrip() + "\n" + "\n".join(lines) + "\n"
    text = _append_unit_notes(text, scope, hw)
    return text


def _append_unit_notes(text: str, scope: dict, hw: dict) -> str:
    """custom / global 范围也要带上单元标注：关键信号与环路节点逐条原文。"""
    if target_of(scope) != "pcb" or scope.get("kind") not in ("custom", "global"):
        return text
    if "## 单元标注" in text:
        return text
    details = hw.get("_units_detail") or {}
    units = [details.get(u) for u in details] if details else []
    units = [u for u in units if u]
    if not units:
        return text
    blocks = ["", "## 单元标注（原样引用，不要改写）"]
    for unit in units:
        uid = unit.get("id")
        title = unit.get("title") or ""
        signals = unit.get("criticalSignals") or []
        loops = unit.get("loops") or []
        powers = unit.get("powerPins") or []
        if not (signals or loops or powers):
            continue
        blocks.append(f"### {uid} {title}")
        if signals:
            blocks.append("关键信号：")
            for row in signals:
                path = row.get("path") or " → ".join(row.get("nodes") or [])
                blocks.append(f"- {row.get('net')}：{path}｜策略：{row.get('treatment') or '（未填）'}")
        if loops:
            blocks.append("环路：")
            for row in loops:
                path = row.get("path") or " → ".join(row.get("nodes") or [])
                blocks.append(f"- {row.get('name')}：{path}｜策略：{row.get('treatment') or '（未填）'}")
        if powers:
            blocks.append("电源脚：")
            for row in powers:
                blocks.append(f"- {row.get('ref')}.{row.get('pin')} → {row.get('net')}｜策略：{row.get('handling') or '（未填）'}")
    if len(blocks) <= 2:
        return text
    return text.rstrip() + "\n" + "\n".join(blocks) + "\n"


_append_notes = True
