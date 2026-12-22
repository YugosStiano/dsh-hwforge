"""原理图页渲染数据：导出 SVG，并计算引脚/网络标签的坐标用于点击。"""

from __future__ import annotations

import math
import re
import subprocess
from pathlib import Path

KICAD_CLI = r"D:\Program Files\KiCad\10.0\bin\kicad-cli.exe"
NO_WINDOW = 0x08000000


def _block(text: str, start: int) -> tuple[str, int]:
    depth = 0
    for k in range(start, len(text)):
        ch = text[k]
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return text[start:k + 1], k + 1
    return text[start:], len(text)


def _find_blocks(text: str, head: str) -> list[str]:
    out = []
    for m in re.finditer(r"\(" + re.escape(head) + r"(?=[\s()\"])", text):
        blk, _ = _block(text, m.start())
        out.append(blk)
    return out


def _lib_pins(text: str) -> dict[str, list[dict]]:
    """lib_id -> [{number, name, x, y, unit}] (symbol-local coords, Y up).

    符号库按 unit 分子符号（NAME_1_1 / NAME_2_1），引脚必须带 unit 过滤，
    否则多单元符号会把别的单元的引脚也画出来。
    """
    result: dict[str, list[dict]] = {}
    idx = text.find("(lib_symbols")
    if idx < 0:
        return result
    libs, _ = _block(text, idx)
    body = libs[len("(lib_symbols"):]
    for m in re.finditer(r'\(symbol\s+"([^"]+)"', body):
        blk, _ = _block(body, m.start())
        name = m.group(1)
        if re.search(r"_\d+_\d+$", name):
            continue  # 子符号（unit/body style），由父符号统一处理
        pins = []
        for sub in re.finditer(r'\(symbol\s+"' + re.escape(name) + r'_(\d+)_(\d+)"', blk):
            sblk, _ = _block(blk, sub.start())
            unit = int(sub.group(1))
            for pm in re.finditer(r"\(pin\s+\w+\s+\w+", sblk):
                pblk, _ = _block(sblk, pm.start())
                at = re.search(r"\(at\s+(-?[\d.]+)\s+(-?[\d.]+)", pblk)
                num = re.search(r'\(number\s+"([^"]+)"', pblk)
                pname = re.search(r'\(name\s+"([^"]*)"', pblk)
                if at and num:
                    pins.append({"number": num.group(1), "name": pname.group(1) if pname else "",
                                 "x": float(at.group(1)), "y": float(at.group(2)), "unit": unit})
        # 直接在父符号里的引脚视为公共引脚（unit 0）
        for pm in re.finditer(r"\(pin\s+\w+\s+\w+", blk):
            pblk, _ = _block(blk, pm.start())
            at = re.search(r"\(at\s+(-?[\d.]+)\s+(-?[\d.]+)", pblk)
            num = re.search(r'\(number\s+"([^"]+)"', pblk)
            if at and num and not any(x["number"] == num.group(1) for x in pins):
                pname = re.search(r'\(name\s+"([^"]*)"', pblk)
                pins.append({"number": num.group(1), "name": pname.group(1) if pname else "",
                             "x": float(at.group(1)), "y": float(at.group(2)), "unit": 0})
        if pins:
            result[name] = pins
    return result


def _rot(x: float, y: float, deg: float) -> tuple[float, float]:
    r = math.radians(deg)
    c, s = math.cos(r), math.sin(r)
    return x * c - y * s, x * s + y * c


def parse_sheet(root_sch: Path, sheet: Path, nets: dict[str, str]) -> dict:
    root_text = root_sch.read_text(encoding="utf-8", errors="replace")
    sheet_text = sheet.read_text(encoding="utf-8", errors="replace")
    libs = _lib_pins(root_text)
    libs.update(_lib_pins(sheet_text))

    pins = []
    for m in re.finditer(r"\(symbol\s*\n?\s*\(lib_id\s+\"([^\"]+)\"", sheet_text):
        blk, _ = _block(sheet_text, m.start())
        lib_id = m.group(1)
        at = re.search(r"\(at\s+(-?[\d.]+)\s+(-?[\d.]+)(?:\s+(-?[\d.]+))?", blk)
        ref = re.search(r'\(property "Reference" "([^"]+)"', blk)
        unit_match = re.search(r"\(unit\s+(\d+)\)", blk)
        inst_unit = int(unit_match.group(1)) if unit_match else 1
        mirror = re.search(r"\(mirror\s+(\w+)\)", blk)
        if not at or not ref:
            continue
        sx, sy = float(at.group(1)), float(at.group(2))
        angle = float(at.group(3) or 0)
        # KiCad: (mirror x) 沿 X 轴翻转（Y 取反）；(mirror y) 沿 Y 轴翻转（X 取反）
        mx = -1 if mirror and mirror.group(1) == "y" else 1
        my = -1 if mirror and mirror.group(1) == "x" else 1
        for pin in libs.get(lib_id, []):
            if pin.get("unit", 0) not in (0, inst_unit):
                continue
            # 先旋转（符号本地坐标，Y 向上），再镜像，最后翻 Y 到图纸坐标
            rx, ry = _rot(pin["x"], pin["y"], angle)
            rx, ry = rx * mx, ry * my
            x = sx + rx
            y = sy - ry
            key = f"{ref.group(1)}.{pin['number']}"
            pins.append({"key": key, "ref": ref.group(1), "pin": pin["number"], "name": pin["name"],
                         "net": nets.get(key, ""), "x": round(x, 2), "y": round(y, 2)})

    labels = []
    for head in ("label", "global_label", "hierarchical_label"):
        for m in re.finditer(r"\(" + head + r'\s+"([^"]+)"', sheet_text):
            blk, _ = _block(sheet_text, m.start())
            at = re.search(r"\(at\s+(-?[\d.]+)\s+(-?[\d.]+)", blk)
            if at:
                labels.append({"net": m.group(1), "x": round(float(at.group(1)), 2),
                               "y": round(float(at.group(2)), 2), "kind": head})
    # 图纸符号（层次图）的 sheet pin：连接点也是端口
    ports = [{"net": item["net"], "x": item["x"], "y": item["y"], "kind": item["kind"]} for item in labels]
    for m in re.finditer(r"\(sheet\b", sheet_text):
        blk, _ = _block(sheet_text, m.start())
        for pm in re.finditer(r'\(pin\s+"([^"]+)"\s+\w+', blk):
            pblk, _ = _block(blk, pm.start())
            at = re.search(r"\(at\s+(-?[\d.]+)\s+(-?[\d.]+)", pblk)
            if at:
                ports.append({"net": pm.group(1), "x": round(float(at.group(1)), 2),
                              "y": round(float(at.group(2)), 2), "kind": "sheetpin"})
    return {"pins": pins, "labels": labels, "ports": ports}


def export_svg(root: Path, cache_dir: Path, sheet_file: str, root_name: str) -> str:
    """Export the schematic sheet to SVG (cached by mtime) and return its markup."""
    out_dir = cache_dir / "sch-svg"
    out_dir.mkdir(parents=True, exist_ok=True)
    svg_path = out_dir / f"{Path(root_name).stem}-{Path(sheet_file).stem}.svg"
    stamp_file = out_dir / "stamp.txt"
    sheet_path = root / sheet_file
    stamp = f"{sheet_file}|{sheet_path.stat().st_mtime_ns if sheet_path.exists() else 0}"
    if svg_path.exists() and stamp_file.exists() and stamp_file.read_text(encoding="utf-8") == stamp:
        return svg_path.read_text(encoding="utf-8")
    subprocess.run([KICAD_CLI, "sch", "export", "svg", "-o", str(out_dir), str(root / root_name)],
                   capture_output=True, text=True, encoding="utf-8", errors="replace",
                   creationflags=NO_WINDOW, timeout=300)
    stamp_file.write_text(stamp, encoding="utf-8")
    if not svg_path.exists():
        matches = list(out_dir.glob(f"*{Path(sheet_file).stem}*.svg"))
        if matches:
            svg_path = matches[0]
    return svg_path.read_text(encoding="utf-8") if svg_path.exists() else ""
