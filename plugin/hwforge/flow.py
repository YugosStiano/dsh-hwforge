"""HWF 七步流程一键跑通（M5 验收脚本）。

用法：
  python -m hwforge.flow run --root <工程根> [--route-nets 2] [--dry-run]

对一块已有原理图 + PCB 的工程依次执行：
  1 需求/方案记忆 → 2 工程记忆/顶层原理图 → 3 单元标注 → 4 评审/叠层
  5 布局区域 → 6 单元布线 → 7 铺铜 + ERC/DRC
每步打印结果，最后给出汇总 JSON；DRC 有 error 时返回非零。
"""

from __future__ import annotations

import argparse
import json
import math
import shutil
import sys
import time
from pathlib import Path

from hwforge import nets as netlib
from hwforge import sch as schlib
from hwforge.pcb import model, pcb_file, prefs as preflib
from hwforge.pcb import router as routerlib

MEMORY_TEMPLATES = {
    "00-requirements.md": "# 需求\n\n（由流程脚本生成：补功能/电气/环境/约束）\n",
    "01-solution.md": "# 总体方案\n\n（模块划分、电源树、接口、风险）\n",
    "02-selection.md": "# 选型\n\n| 位号 | 型号 | 作用 | 关键参数 | 封装 | 备选 | 理由 |\n|---|---|---|---|---|---|---|\n",
    "03-bom.json": '{\n  "schema": "hwforge/bom@1",\n  "items": []\n}\n',
    "04-block-diagram.md": "# 框图\n\n```mermaid\nflowchart LR\n  A[输入] --> B[输出]\n```\n",
    "05-review-log.md": "# 评审记录\n\n| 日期 | 阶段 | 结论 | 待办 |\n|---|---|---|---|\n",
}


def _log(step: str, ok: bool, detail: str) -> None:
    mark = "OK  " if ok else "FAIL"
    print(f"[{mark}] {step}: {detail}", flush=True)


def _find(root: Path, suffix: str) -> Path | None:
    files = sorted(root.glob(f"*{suffix}"))
    return files[0] if files else None


def step1_memory(root: Path, dry: bool) -> dict:
    memory = root / "hw" / "memory"
    memory.mkdir(parents=True, exist_ok=True)
    created = []
    for name, text in MEMORY_TEMPLATES.items():
        target = memory / name
        if not target.exists():
            if not dry:
                target.write_text(text, encoding="utf-8")
            created.append(name)
    _log("第 1 步 需求/方案记忆", True, f"memory 文件 {len(list(memory.glob('*')))} 个" + (f"（新建 {len(created)}）" if created else ""))
    return {"ok": True, "created": created, "files": len(list(memory.glob("*")))}


def step2_schematic(root: Path, dry: bool) -> dict:
    schematic = _find(root, ".kicad_sch")
    if not schematic:
        _log("第 2 步 顶层原理图", False, "找不到 .kicad_sch")
        return {"ok": False}
    info = schlib.inspect(schematic)
    _log(
        "第 2 步 工程记忆/顶层原理图",
        True,
        f"{schematic.name} v{info['version']}，sheet {info['sheets']}，符号 {info['symbols']}",
    )
    return {"ok": True, "sheet": schematic.name, "sheets": info["sheets"], "version": info["version"]}


def step3_units(root: Path, cli: str | None, dry: bool) -> dict:
    hw_file = root / "hw" / "hw.json"
    if not hw_file.exists():
        _log("第 3 步 单元标注", False, "缺少 hw/hw.json（先 attach 工程）")
        return {"ok": False}
    hw = json.loads(hw_file.read_text(encoding="utf-8"))
    units = hw.get("units") or []
    filled = []
    for unit in units:
        sheet = root / (unit.get("sheet") or f"units/{unit['id']}.kicad_sch")
        if not sheet.exists() or not cli:
            continue
        try:
            data = netlib.discover(cli, sheet, root / "hw" / "backup")
        except Exception:  # noqa: BLE001
            continue
        if not data.get("ok"):
            continue
        nets = sorted(data.get("nets") or {})
        unit_dir = next((p for p in (root / "hw" / "units").iterdir() if p.name.startswith(unit["id"])), None)
        if not unit_dir:
            continue
        unit_json = unit_dir / "unit.json"
        payload = json.loads(unit_json.read_text(encoding="utf-8")) if unit_json.exists() else {"id": unit["id"]}
        payload["nets"] = nets
        if not payload.get("criticalSignals") and nets:
            pick = next((n for n in nets if "gnd" not in n.lower()), nets[0])
            pads = data["nets"][pick][:4]
            nodes = [f"{p.get('ref')}.{p.get('pin')}" for p in pads]
            payload["criticalSignals"] = [
                {
                    "id": f"cs-{pick.lower().replace('/', '-')}",
                    "net": pick,
                    "nodes": nodes,
                    "path": " → ".join(nodes),
                    "treatment": "短直优先，避免绕远",
                    "constraints": {},
                }
            ]
        if not dry:
            unit_json.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        filled.append(f"{unit['id']}:{len(nets)}网")
    _log("第 3 步 单元标注", bool(units), f"{len(units)} 个单元；" + "，".join(filled))
    return {"ok": bool(units), "units": len(units), "detail": filled}


def step4_review(root: Path, dry: bool) -> dict:
    hw_file = root / "hw" / "hw.json"
    hw = json.loads(hw_file.read_text(encoding="utf-8")) if hw_file.exists() else {}
    pcb = hw.setdefault("pcb", {"layers": 4, "stackup": "sig-gnd-pwr-sig"})
    if pcb.get("layers", 2) < 4:
        pcb["layers"] = 4
        pcb["stackup"] = "sig-gnd-pwr-sig"
    hw.setdefault("workflow", {})["step"] = 5
    hw["workflow"]["status"] = "layout"
    if not dry and hw_file.exists():
        hw_file.write_text(json.dumps(hw, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    lines = [f"- {time.strftime('%Y-%m-%d')} 流程脚本评审：叠层 {pcb['layers']} 层 {pcb.get('stackup')}"]
    review = root / "hw" / "memory" / "05-review-log.md"
    if review.exists() and not dry:
        with review.open("a", encoding="utf-8") as handle:
            handle.write("\n".join(lines) + "\n")
    _log("第 4 步 评审/叠层", True, f"{pcb['layers']} 层 {pcb.get('stackup')}")
    return {"ok": True, "layers": pcb["layers"], "stackup": pcb.get("stackup")}


def step5_regions(root: Path, board: Path, dry: bool) -> dict:
    layout_path = root / "hw" / "pcb" / "layout.json"
    layout_path.parent.mkdir(parents=True, exist_ok=True)
    layout = json.loads(layout_path.read_text(encoding="utf-8")) if layout_path.exists() else {"schema": "hwforge/layout@1"}
    hw = json.loads((root / "hw" / "hw.json").read_text(encoding="utf-8")) if (root / "hw" / "hw.json").exists() else {}
    units = hw.get("units") or []

    if not layout.get("regions") and units:
        info, _root, _text = pcb_file.read_board(board)
        x0, y0, x1, y1 = info.bounds
        columns = max(1, math.ceil(math.sqrt(len(units))))
        rows = max(1, math.ceil(len(units) / columns))
        width = (x1 - x0) / columns
        height = (y1 - y0) / rows
        regions = []
        for index, unit in enumerate(units):
            column, row = index % columns, index // columns
            regions.append(
                {
                    "id": f"r-{unit['id'].lower()}",
                    "unitId": unit["id"],
                    "polygon": [
                        [round(x0 + column * width, 2), round(y0 + row * height, 2)],
                        [round(x0 + (column + 1) * width, 2), round(y0 + row * height, 2)],
                        [round(x0 + (column + 1) * width, 2), round(y0 + (row + 1) * height, 2)],
                        [round(x0 + column * width, 2), round(y0 + (row + 1) * height, 2)],
                    ],
                    "color": "#e07a5f",
                    "notes": f"自动划分：{unit['id']} {unit.get('title', '')}",
                }
            )
        layout["regions"] = regions

    layout.setdefault("scope", {"kind": "global", "unitId": None, "prompt": ""})
    layout.setdefault("preferences", [])
    if not dry:
        layout_path.write_text(json.dumps(layout, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        if layout.get("regions"):
            pcb_file.apply_regions(board, layout["regions"])
    _log("第 5 步 布局区域", bool(layout.get("regions")), f"{len(layout.get('regions') or [])} 个区域已画到板")
    return {"ok": bool(layout.get("regions")), "regions": len(layout.get("regions") or [])}


def step6_route(root: Path, board: Path, cli: str | None, limit: int, dry: bool, include_gnd: bool = False) -> dict:
    info, _root, _text = pcb_file.read_board(board)
    layout = json.loads((root / "hw" / "pcb" / "layout.json").read_text(encoding="utf-8"))
    preferences = preflib.merge(root, layout)

    candidates = [p.get("net") for p in preferences if p.get("kind") in ("critical_signal", "power_pin") and p.get("net")]
    # GND is handled by the pour; dedupe while keeping order
    if not include_gnd:
        candidates = [name for name in candidates if name.upper() not in ("GND", "AGND", "DGND", "GNDA", "GNDD")]
    candidates = list(dict.fromkeys(candidates))

    # fall back to the board's own multi-pad nets
    if not candidates:
        by_net: dict[str, int] = {}
        for pad in info.pads:
            if pad.get("net"):
                by_net[pad["net"]] = by_net.get(pad["net"], 0) + 1
        candidates = [name for name, count in sorted(by_net.items(), key=lambda kv: -kv[1]) if count >= 2]
        if not include_gnd:
            candidates = [name for name in candidates if name.upper() not in ("GND", "AGND", "DGND", "GNDA", "GNDD")]

    routed = []
    for net in candidates[:limit]:
        pads = [p for p in info.pads if p.get("net") == net]
        if len(pads) < 2:
            continue
        width = preflib.width_for_net(preferences, net, 0.25)
        ordered = [pads[0]]
        remaining = pads[1:]
        while remaining:
            current = ordered[-1]
            nxt = min(remaining, key=lambda p: (p["x"] - current["x"]) ** 2 + (p["y"] - current["y"]) ** 2)
            ordered.append(nxt)
            remaining.remove(nxt)
        segments, vias, failed = [], [], 0
        for start, goal in zip(ordered, ordered[1:]):
            result = routerlib.route(
                info, (start["x"], start["y"]), (goal["x"], goal["y"]),
                net=net, width_mm=width, layers=[name for name in ("F.Cu", "B.Cu") if name in info.layers],
            )
            if not result.ok:
                failed += 1
                continue
            segments.extend(s.__dict__ for s in result.segments)
            vias.extend(result.vias)
        if segments and not dry:
            pcb_file.apply_tracks(board, net, segments, vias, width)
        routed.append({"net": net, "segments": len(segments), "vias": len(vias), "failed": failed, "width": width})

    ok = any(item["segments"] for item in routed)
    _log("第 6 步 单元布线", ok, f"{len(routed)} 条网络；" + "，".join(f"{r['net']}={r['segments']}段" for r in routed[:5]))
    return {"ok": ok, "routed": routed}


def step7_finish(root: Path, board: Path, cli: str | None, dry: bool) -> dict:
    result: dict = {}
    if not dry:
        result["pour"] = pcb_file.apply_pour(board, "GND", ["F.Cu", "B.Cu"], *pcb_file.read_board(board)[0].bounds)
    else:
        result["pour"] = {"zones": 0}

    report = board.with_suffix(".drc.flow.json")
    if cli:
        import subprocess

        from hwforge.proc import hidden

        subprocess.run(
            [cli, "pcb", "drc", "--format", "json", "-o", str(report), str(board)],
            capture_output=True, text=True, encoding="utf-8", errors="replace", **hidden(),
        )
        try:
            data = json.loads(report.read_text(encoding="utf-8"))
            violations = data.get("violations") or []
            errors = [v for v in violations if v.get("severity") == "error"]
            result["drc"] = {"violations": len(violations), "errors": len(errors), "report": str(report)}
        except Exception as exc:  # noqa: BLE001
            result["drc"] = {"error": str(exc)}
    ok = result.get("drc", {}).get("errors", 0) == 0
    _log("第 7 步 铺铜 + DRC", ok, f"zones {result['pour'].get('zones')}；DRC {result.get('drc')}")
    return {"ok": ok, **result}


def run(args) -> int:
    root = Path(args.root).resolve()
    if args.copy:
        target = Path(args.copy).resolve()
        if root == target or root in target.parents:
            target = root.parent / f"{root.name}-flow"
            print(f"目标在工程内，改到 {target}")
        if target.exists():
            shutil.rmtree(target)
        shutil.copytree(
            root,
            target,
            ignore=shutil.ignore_patterns("flow-run", "*-flow", "__pycache__", "*.lck", ".git", "hw/flow-run"),
        )
        root = target
        print(f"已复制到 {root}")

    board = _find(root, ".kicad_pcb")
    if not board:
        print(json.dumps({"ok": False, "error": "找不到 .kicad_pcb"}, ensure_ascii=False))
        return 2

    summary: dict = {"root": str(root), "board": board.name, "steps": {}}
    summary["steps"]["1-memory"] = step1_memory(root, args.dry_run)
    summary["steps"]["2-schematic"] = step2_schematic(root, args.dry_run)
    summary["steps"]["3-units"] = step3_units(root, args.cli, args.dry_run)
    summary["steps"]["4-review"] = step4_review(root, args.dry_run)
    summary["steps"]["5-layout"] = step5_regions(root, board, args.dry_run)
    summary["steps"]["6-route"] = step6_route(root, board, args.cli, args.route_nets, args.dry_run, args.include_gnd)
    summary["steps"]["7-finish"] = step7_finish(root, board, args.cli, args.dry_run)

    summary["ok"] = all(value.get("ok") for value in summary["steps"].values())
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0 if summary["ok"] else 1


def main(argv: list[str] | None = None) -> int:
    try:
        sys.stdout.reconfigure(encoding='utf-8')
    except Exception:
        pass
    parser = argparse.ArgumentParser(prog="hwforge.flow", description="HWF 七步流程")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_run = sub.add_parser("run", help="跑完整七步")
    p_run.add_argument("--root", required=True)
    p_run.add_argument("--copy", default="", help="先复制到新目录再跑（保护原工程）")
    p_run.add_argument("--route-nets", type=int, default=2)
    p_run.add_argument("--cli", default=r"D:\Program Files\KiCad\10.0\bin\kicad-cli.exe")
    p_run.add_argument("--dry-run", action="store_true")
    p_run.add_argument("--include-gnd", action="store_true", help="也给 GND 布线（默认只铺铜）")
    p_run.set_defaults(func=run)
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
