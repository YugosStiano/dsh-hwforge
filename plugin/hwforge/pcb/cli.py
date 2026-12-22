"""Command line entry for the HWF PCB side (used by the plugin, tools and tests).

Examples:
  python -m hwforge.pcb.cli snapshot
  python -m hwforge.pcb.cli route --start 8,8 --goal 60,40 --net Net1 --width 0.25 --apply --save
  python -m hwforge.pcb.cli regions --layout hw/pcb/layout.json --apply
"""

from __future__ import annotations

import argparse
import json
import sys

from . import apply as applylib
from . import model
from . import pcb_file
from . import router as routerlib


def _pair(text: str) -> tuple[float, float]:
    x, y = text.replace(" ", "").split(",")
    return (float(x), float(y))


def cmd_snapshot(_args) -> int:
    kicad, board = model.connect()
    info = model.snapshot(board)
    print(json.dumps(info.as_dict(), ensure_ascii=False, indent=2))
    return 0


def cmd_route(args) -> int:
    kicad, board = model.connect()
    info = model.snapshot(board)
    layers = [name for name in args.layers.split(",") if name]
    result = routerlib.route(
        info,
        _pair(args.start),
        _pair(args.goal),
        net=args.net,
        width_mm=args.width,
        layers=layers,
        clearance_mm=args.clearance,
        step_mm=args.step,
        via_cost_mm=args.via_cost,
    )
    print(json.dumps(result.as_dict(), ensure_ascii=False, indent=2))
    if not result.ok or not args.apply:
        return 0 if result.ok else 1

    items = applylib.route_items(board, args.net, result, args.width)
    created = applylib.commit(board, f"HWF: route {args.net}", items)
    print(json.dumps({"created": len(created)}, ensure_ascii=False))
    if args.save:
        print(json.dumps({"saved": applylib.save(board)}))
    return 0


def cmd_regions(args) -> int:
    kicad, board = model.connect()
    with open(args.layout, "r", encoding="utf-8") as handle:
        layout = json.load(handle)
    items = applylib.region_items(board, layout.get("regions") or [], args.layer)
    if args.apply and items:
        created = applylib.commit(board, "HWF: regions", items)
        print(json.dumps({"applied": len(created)}, ensure_ascii=False))
        if args.save:
            print(json.dumps({"saved": applylib.save(board)}))
    else:
        print(json.dumps({"planned": len(items)}, ensure_ascii=False))
    return 0


def cmd_guides(args) -> int:
    kicad, board = model.connect()
    with open(args.layout, "r", encoding="utf-8") as handle:
        layout = json.load(handle)
    items = applylib.guide_items(board, layout.get("guides") or [], args.layer)
    if args.apply and items:
        created = applylib.commit(board, "HWF: guides", items)
        print(json.dumps({"applied": len(created)}, ensure_ascii=False))
        if args.save:
            print(json.dumps({"saved": applylib.save(board)}))
    else:
        print(json.dumps({"planned": len(items)}, ensure_ascii=False))
    return 0


def cmd_pour(args) -> int:
    kicad, board = model.connect()
    x0, y0 = _pair(args.rect.split(":")[0])
    x1, y1 = _pair(args.rect.split(":")[1])
    outline = [(x0, y0), (x1, y0), (x1, y1), (x0, y1)]
    item = applylib.zone_item(board, args.net, args.layers.split(","), outline)
    if args.apply:
        created = applylib.commit(board, f"HWF: pour {args.net}", [item])
        print(json.dumps({"applied": len(created)}, ensure_ascii=False))
        if args.save:
            print(json.dumps({"saved": applylib.save(board)}))
    else:
        print(json.dumps({"planned": 1}, ensure_ascii=False))
    return 0


def cmd_file_snapshot(args) -> int:
    info, _root, _text = pcb_file.read_board(args.board)
    print(json.dumps(info.as_dict(), ensure_ascii=False, indent=2))
    return 0


def cmd_file_route(args) -> int:
    info, _root, _text = pcb_file.read_board(args.board)
    layers = [name for name in args.layers.split(",") if name]
    result = routerlib.route(
        info,
        _pair(args.start),
        _pair(args.goal),
        net=args.net,
        width_mm=args.width,
        layers=layers,
        clearance_mm=args.clearance,
        step_mm=args.step,
        via_cost_mm=args.via_cost,
    )
    payload = result.as_dict()
    if args.apply and result.ok:
        payload["applied"] = pcb_file.apply_tracks(
            args.board, args.net, [s.__dict__ for s in result.segments], result.vias, args.width
        )
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0 if result.ok else 1


def cmd_file_regions(args) -> int:
    with open(args.layout, "r", encoding="utf-8") as handle:
        layout = json.load(handle)
    result = pcb_file.apply_regions(args.board, layout.get("regions") or [], args.layer)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


def cmd_drc(args) -> int:
    import subprocess

    report = args.report or str(__import__("pathlib").Path(args.board).with_suffix(".drc.json"))
    from hwforge.proc import hidden

    proc = subprocess.run(
        [args.cli, "pcb", "drc", "--format", "json", "-o", report, args.board],
        capture_output=True, text=True, encoding="utf-8", errors="replace", **hidden(),
    )
    summary = {"code": proc.returncode, "report": report, "stderr": (proc.stderr or "")[-400:]}
    try:
        with open(report, "r", encoding="utf-8") as handle:
            data = json.load(handle)
        violations = data.get("violations") or []
        summary["violations"] = len(violations)
        summary["bySeverity"] = {}
        for item in violations:
            summary["bySeverity"][item.get("severity")] = summary["bySeverity"].get(item.get("severity"), 0) + 1
        summary["items"] = [
            {"severity": v.get("severity"), "type": v.get("type"), "description": v.get("description")}
            for v in violations[:5]
        ]
    except Exception as exc:  # noqa: BLE001
        summary["reportError"] = str(exc)
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


def cmd_file_route_net(args) -> int:
    """Route a whole net: chain its pads nearest-first, then commit as one batch."""
    info, _root, _text = pcb_file.read_board(args.board)
    pads = [p for p in info.pads if p.get("net") == args.net]
    if len(pads) < 2:
        print(json.dumps({"error": f"net {args.net} has {len(pads)} pad(s)"}, ensure_ascii=False))
        return 1

    layers = [name for name in args.layers.split(",") if name]
    ordered = [pads[0]]
    remaining = pads[1:]
    while remaining:
        current = ordered[-1]
        nxt = min(remaining, key=lambda p: (p["x"] - current["x"]) ** 2 + (p["y"] - current["y"]) ** 2)
        ordered.append(nxt)
        remaining.remove(nxt)

    segments: list[dict] = []
    vias: list[tuple[float, float]] = []
    total_cost = 0.0
    failed: list[str] = []
    for start, goal in zip(ordered, ordered[1:]):
        result = routerlib.route(
            info,
            (start["x"], start["y"]),
            (goal["x"], goal["y"]),
            net=args.net,
            width_mm=args.width,
            layers=layers,
            clearance_mm=args.clearance,
            step_mm=args.step,
            via_cost_mm=args.via_cost,
        )
        if not result.ok:
            failed.append(f"{start['number']}->{goal['number']}: {result.reason}")
            continue
        total_cost += result.cost
        segments.extend(s.__dict__ for s in result.segments)
        vias.extend(result.vias)

    payload = {
        "net": args.net,
        "pads": len(pads),
        "segments": len(segments),
        "vias": len(vias),
        "cost": round(total_cost, 2),
        "failed": failed,
    }
    if args.apply and segments:
        payload["applied"] = pcb_file.apply_tracks(args.board, args.net, segments, vias, args.width)
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0 if not failed else 1


def cmd_file_pour(args) -> int:
    x0, y0 = _pair(args.rect.split(":")[0])
    x1, y1 = _pair(args.rect.split(":")[1])
    result = pcb_file.apply_pour(args.board, args.net, args.layers.split(","), x0, y0, x1, y1)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


def cmd_file_pours(args) -> int:
    """Apply every pour listed in layout.json (net + layers + rect)."""
    with open(args.layout, "r", encoding="utf-8") as handle:
        layout = json.load(handle)
    poured = []
    skipped = []
    for pour in layout.get("pours") or []:
        net = pour.get("net")
        layers = pour.get("layers") or ["F.Cu"]
        rect = pour.get("rect") or {}
        if not net or not rect:
            skipped.append({"net": net, "reason": "缺 net 或 rect"})
            continue
        result = pcb_file.apply_pour(
            args.board, net, layers, rect["x"], rect["y"], rect["x"] + rect["w"], rect["y"] + rect["h"]
        )
        poured.append(result)
    print(json.dumps({"poured": poured, "skipped": skipped}, ensure_ascii=False, indent=2))
    return 0


def cmd_file_fill(args) -> int:
    """无头重填铺铜并保存（用 KiCad 自带的 pcbnew 模块，不需要打开 KiCad）。"""
    from hwforge import refill

    result = refill.fill_board_file(args.board)
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result.get("ok") else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="hwforge.pcb", description="HWF PCB 侧命令")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("snapshot", help="读板并输出摘要").set_defaults(func=cmd_snapshot)

    p_route = sub.add_parser("route", help="A* 布一条网络")
    p_route.add_argument("--start", required=True, help="x,y (mm)")
    p_route.add_argument("--goal", required=True, help="x,y (mm)")
    p_route.add_argument("--net", required=True)
    p_route.add_argument("--width", type=float, default=0.25)
    p_route.add_argument("--layers", default="F.Cu,B.Cu")
    p_route.add_argument("--clearance", type=float, default=0.45)
    p_route.add_argument("--step", type=float, default=0.25)
    p_route.add_argument("--via-cost", type=float, default=8.0)
    p_route.add_argument("--apply", action="store_true")
    p_route.add_argument("--save", action="store_true")
    p_route.set_defaults(func=cmd_route)

    p_regions = sub.add_parser("regions", help="把 layout.json 的区域画到板上")
    p_regions.add_argument("--layout", required=True)
    p_regions.add_argument("--layer", default="User.Drawings")
    p_regions.add_argument("--apply", action="store_true")
    p_regions.add_argument("--save", action="store_true")
    p_regions.set_defaults(func=cmd_regions)

    p_guides = sub.add_parser("guides", help="把 layout.json 的走线指引画到板上")
    p_guides.add_argument("--layout", required=True)
    p_guides.add_argument("--layer", default="User.Drawings")
    p_guides.add_argument("--apply", action="store_true")
    p_guides.add_argument("--save", action="store_true")
    p_guides.set_defaults(func=cmd_guides)

    p_pour = sub.add_parser("pour", help="铺一块矩形铜皮")
    p_pour.add_argument("--net", required=True)
    p_pour.add_argument("--layers", default="In1.Cu")
    p_pour.add_argument("--rect", required=True, help="x0,y0:x1,y1 (mm)")
    p_pour.add_argument("--apply", action="store_true")
    p_pour.add_argument("--save", action="store_true")
    p_pour.set_defaults(func=cmd_pour)

    # ---- offline file mode (no GUI needed)
    p_fs = sub.add_parser("file-snapshot", help="从 .kicad_pcb 文件读板")
    p_fs.add_argument("--board", required=True)
    p_fs.set_defaults(func=cmd_file_snapshot)

    p_fr = sub.add_parser("file-route", help="对文件布一条网络（可写回文件）")
    p_fr.add_argument("--board", required=True)
    p_fr.add_argument("--start", required=True)
    p_fr.add_argument("--goal", required=True)
    p_fr.add_argument("--net", required=True)
    p_fr.add_argument("--width", type=float, default=0.25)
    p_fr.add_argument("--layers", default="F.Cu,B.Cu")
    p_fr.add_argument("--clearance", type=float, default=0.45)
    p_fr.add_argument("--step", type=float, default=0.25)
    p_fr.add_argument("--via-cost", type=float, default=8.0)
    p_fr.add_argument("--apply", action="store_true")
    p_fr.set_defaults(func=cmd_file_route)

    p_freg = sub.add_parser("file-regions", help="把区域画进 .kicad_pcb")
    p_freg.add_argument("--board", required=True)
    p_freg.add_argument("--layout", required=True)
    p_freg.add_argument("--layer", default="Dwgs.User")
    p_freg.set_defaults(func=cmd_file_regions)

    p_frn = sub.add_parser("file-route-net", help="整条网络按最近邻串联布线并写回文件")
    p_frn.add_argument("--board", required=True)
    p_frn.add_argument("--net", required=True)
    p_frn.add_argument("--width", type=float, default=0.25)
    p_frn.add_argument("--layers", default="F.Cu,B.Cu")
    p_frn.add_argument("--clearance", type=float, default=0.45)
    p_frn.add_argument("--step", type=float, default=0.25)
    p_frn.add_argument("--via-cost", type=float, default=8.0)
    p_frn.add_argument("--apply", action="store_true")
    p_frn.set_defaults(func=cmd_file_route_net)

    p_fp = sub.add_parser("file-pour", help="向 .kicad_pcb 写入矩形铺铜")
    p_fp.add_argument("--board", required=True)
    p_fp.add_argument("--net", required=True)
    p_fp.add_argument("--layers", default="F.Cu")
    p_fp.add_argument("--rect", required=True, help="x0,y0:x1,y1 (mm)")
    p_fp.set_defaults(func=cmd_file_pour)

    p_fps = sub.add_parser("file-pours", help="按 layout.json 的 pours 批量铺铜")
    p_fps.add_argument("--board", required=True)
    p_fps.add_argument("--layout", required=True)
    p_fps.set_defaults(func=cmd_file_pours)

    p_ff = sub.add_parser("file-fill", help="无头重填铺铜并保存（不需要打开 KiCad）")
    p_ff.add_argument("--board", required=True)
    p_ff.set_defaults(func=cmd_file_fill)

    p_drc = sub.add_parser("drc", help="用 kicad-cli 跑 DRC")
    p_drc.add_argument("--cli", required=True)
    p_drc.add_argument("--board", required=True)
    p_drc.add_argument("--report", default="")
    p_drc.set_defaults(func=cmd_drc)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except Exception as exc:  # noqa: BLE001
        print(json.dumps({"error": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False))
        return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
