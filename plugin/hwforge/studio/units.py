"""单元识别：从工程的分图文件推断单元，预览与应用分离，避免破坏主流程。"""

from __future__ import annotations

import json
from pathlib import Path

TITLES = {
    "adc": "ADC 采样",
    "driver": "DRV 驱动",
    "drv": "DRV 驱动",
    "hall": "HALL 霍尔",
    "mcu": "MCU 主控",
    "power": "PWR 电源",
    "pwr": "PWR 电源",
}

IDS = {
    "adc": "ADC_采样",
    "driver": "DRV_驱动",
    "drv": "DRV_驱动",
    "hall": "HALL_霍尔",
    "mcu": "MCU_主控",
    "power": "PWR_电源",
    "pwr": "PWR_电源",
}


def _root_schematic(root: Path) -> Path | None:
    pro = next(iter(sorted(root.glob("*.kicad_pro"))), None)
    if pro and (root / f"{pro.stem}.kicad_sch").exists():
        return root / f"{pro.stem}.kicad_sch"
    hw = json.loads((root / "hw" / "hw.json").read_text(encoding="utf-8")) if (root / "hw" / "hw.json").exists() else {}
    declared = ((hw.get("kicad") or {}).get("sch") or "").strip()
    if declared and (root / declared).exists():
        return root / declared
    sheets = sorted(root.glob("*.kicad_sch"))
    # 根图通常是工程名同名文件，其次取最大的那个
    pro = next(iter(sorted(root.glob("*.kicad_pro"))), None)
    if pro and (root / f"{pro.stem}.kicad_sch").exists():
        return root / f"{pro.stem}.kicad_sch"
    return max(sheets, key=lambda p: p.stat().st_size) if sheets else None


def discover(root: Path) -> list[dict]:
    """List candidate units from the sub-sheets; does not touch the workspace."""
    root_sch = _root_schematic(root)
    units: list[dict] = []
    for candidate in sorted(root.glob("*.kicad_sch")):
        if root_sch and candidate.name == root_sch.name:
            continue
        key = candidate.stem.lower()
        units.append({
            "id": IDS.get(key, candidate.stem),
            "title": TITLES.get(key, candidate.stem),
            "sheet": candidate.name,
            "exists": (root / "hw" / "units" / IDS.get(key, candidate.stem) / "unit.json").exists(),
        })
    return units


def apply(root: Path, units: list[dict] | None = None) -> list[dict]:
    """Create unit folders and register them in hw.json."""
    units = units or discover(root)
    hw_path = root / "hw" / "hw.json"
    hw = json.loads(hw_path.read_text(encoding="utf-8")) if hw_path.exists() else {}
    written = []
    for unit in units:
        folder = root / "hw" / "units" / unit["id"]
        folder.mkdir(parents=True, exist_ok=True)
        unit_file = folder / "unit.json"
        if not unit_file.exists():
            unit_file.write_text(
                json.dumps({
                    "id": unit["id"], "title": unit["title"], "sheet": unit["sheet"],
                    "criticalSignals": [], "loops": [], "powerPins": [], "promptVersion": 0,
                }, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
        written.append({"id": unit["id"], "title": unit["title"], "sheet": unit["sheet"]})
    placeholder = [u for u in (hw.get("units") or []) if str(u.get("id", "")).startswith("U")]
    merged = written or placeholder
    if merged:
        hw["units"] = merged
        board = next(iter(sorted(root.glob("*.kicad_pcb"))), None)
        kicad = hw.setdefault("kicad", {})
        kicad["pcb"] = board.name if board else kicad.get("pcb", "")
        hw_path.write_text(json.dumps(hw, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return merged
