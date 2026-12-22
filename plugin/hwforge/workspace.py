"""HWF 工程工作区辅助：自动发现工程、缺 hw/ 时按模板创建。

供三个入口脚本共用，避免每个入口重复实现路径发现逻辑。
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

MEMORY_TEMPLATES = {
    "00-requirements.md": "# 需求\n\n- 功能：\n- 电气：\n- 环境/机械：\n- 约束：\n",
    "01-solution.md": "# 总体方案\n\n## 模块划分\n\n## 电源树\n\n## 接口\n\n## 风险\n",
    "02-selection.md": "# 选型\n\n| 位号 | 型号 | 作用 | 关键参数 | 封装 | 备选 | 理由 |\n|---|---|---|---|---|---|---|\n",
    "03-bom.json": '{\n  "schema": "hwforge/bom@1",\n  "items": []\n}\n',
    "04-block-diagram.md": "# 框图\n\n```mermaid\nflowchart LR\n  IN[输入] --> REG[电源]\n  REG --> MCU[MCU]\n  MCU --> OUT[输出]\n```\n",
    "05-review-log.md": "# 评审记录\n\n| 日期 | 阶段 | 结论 | 待办 |\n|---|---|---|---|\n",
}


def state_dir() -> Path:
    folder = Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "hwforge"
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def read_state(name: str) -> dict:
    try:
        return json.loads((state_dir() / name).read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return {}


def write_state(name: str, data: dict) -> None:
    try:
        (state_dir() / name).write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass


def is_workspace(path: Path) -> bool:
    return (path / "hw" / "hw.json").exists()


def is_kicad_project(path: Path) -> bool:
    return any(path.glob("*.kicad_pro")) or any(path.glob("*.kicad_sch")) or any(path.glob("*.kicad_pcb"))


def discover(roots: list[Path] | None = None, limit: int = 40, max_depth: int = 3) -> list[dict]:
    """Find KiCad projects (and HWF workspaces) under the usual Documents folders."""
    home = Path.home()
    candidates: list[Path] = list(roots or [])
    if not candidates:
        candidates = [
            home / "Documents" / "KiCad" / "10.0" / "projects",
            home / "Documents",
            home / "Desktop",
        ]

    found: dict[str, dict] = {}
    for base in candidates:
        if not base.exists():
            continue
        base_depth = len(base.parts)
        for dirpath, dirnames, _filenames in os.walk(base):
            current = Path(dirpath)
            if len(current.parts) - base_depth > max_depth:
                dirnames[:] = []
                continue
            dirnames[:] = [d for d in dirnames if not d.startswith(".") and d not in ("hw", "node_modules", "3rdparty")]
            if is_kicad_project(current) or is_workspace(current):
                try:
                    mtime = max((p.stat().st_mtime for p in current.iterdir() if p.is_file()), default=0)
                except OSError:
                    mtime = 0
                found[str(current)] = {
                    "root": str(current),
                    "name": current.name,
                    "workspace": is_workspace(current),
                    "kicad": is_kicad_project(current),
                    "mtime": mtime,
                }
    items = sorted(found.values(), key=lambda item: -item["mtime"])
    return items[:limit]


def create_workspace(root: Path, title: str | None = None) -> dict:
    """Create hw.json + memory templates for a plain KiCad project."""
    root = root.resolve()
    hw_dir = root / "hw"
    memory = hw_dir / "memory"
    units = hw_dir / "units"
    for folder in (hw_dir, memory, units, hw_dir / "pcb", hw_dir / "tasks", hw_dir / "backup"):
        folder.mkdir(parents=True, exist_ok=True)
    for name, text in MEMORY_TEMPLATES.items():
        target = memory / name
        if not target.exists():
            target.write_text(text, encoding="utf-8")

    schematics = sorted(root.glob("*.kicad_sch"))
    project_files = sorted(root.glob("*.kicad_pro"))
    name = title or (project_files[0].stem if project_files else root.name)
    hw_file = hw_dir / "hw.json"
    if hw_file.exists():
        payload = json.loads(hw_file.read_text(encoding="utf-8"))
    else:
        payload = {
            "schema": "hwforge/project@1",
            "name": name,
            "createdAt": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "kicad": {"sch": schematics[0].name if schematics else "", "pcb": "", "version": "10.0"},
            "pcb": {"layers": 2, "stackup": "sig-gnd"},
            "units": [],
            "workflow": {"step": 1, "status": "requirements"},
            "binding": {},
        }
    if not payload.get("units"):
        payload["units"] = [
            {
                "id": "U1",
                "title": name,
                "sheet": schematics[0].relative_to(root).as_posix() if schematics else "U1.kicad_sch",
            }
        ]
    hw_file.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return {"root": str(root), "hw": str(hw_file), "units": len(payload["units"]), "created": True}
