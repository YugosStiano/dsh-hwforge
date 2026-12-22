"""Schematic-side helpers for HWF: inspect a .kicad_sch, append a text note, run ERC/netlist.

KiCad 10 has no schematic plugin API, so the companion window edits the file directly and
validates with kicad-cli. Two hard-won rules are enforced here:

* write UTF-8 **without BOM** - KiCad refuses to parse a BOM-prefixed .kicad_sch
  ("加载原理图失败"), and PowerShell's default `utf8` encoding adds one;
* keep the file's existing document version; the note grammar must match it
  (KiCad 10 uses `(version 20260306)` and accepts `(exclude_from_sim no)`).
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import uuid
from dataclasses import dataclass, field
from pathlib import Path

NO_BOM = "utf-8"


# --------------------------------------------------------------------------- s-expr
@dataclass
class Node:
    head: str
    children: list["Node | str"] = field(default_factory=list)

    def find_all(self, head: str) -> list["Node"]:
        return [c for c in self.children if isinstance(c, Node) and c.head == head]


def tokenize(text: str) -> list[str]:
    tokens: list[str] = []
    i, n = 0, len(text)
    while i < n:
        ch = text[i]
        if ch in "()":
            tokens.append(ch)
            i += 1
        elif ch == '"':
            j = i + 1
            buf = []
            while j < n:
                if text[j] == "\\" and j + 1 < n:
                    buf.append(text[j : j + 2])
                    j += 2
                    continue
                if text[j] == '"':
                    break
                buf.append(text[j])
                j += 1
            tokens.append('"' + "".join(buf) + '"')
            i = j + 1
        elif ch.isspace():
            i += 1
        else:
            j = i
            while j < n and not text[j].isspace() and text[j] not in '()':
                j += 1
            tokens.append(text[i:j])
            i = j
    return tokens


def parse(text: str) -> Node:
    tokens = tokenize(text)
    pos = 0

    def walk() -> Node:
        nonlocal pos
        assert tokens[pos] == "(", f"expected '(' at {pos}"
        pos += 1
        head = tokens[pos]
        pos += 1
        node = Node(head=head)
        while pos < len(tokens) and tokens[pos] != ")":
            if tokens[pos] == "(":
                node.children.append(walk())
            else:
                node.children.append(tokens[pos])
                pos += 1
        pos += 1  # ')' 
        return node

    if not tokens or tokens[0] != "(":
        raise ValueError("不是合法的 s-expression 文件")
    return walk()


def _node_text(node: Node) -> str:
    for child in node.children:
        if isinstance(child, str) and child.startswith('"'):
            return child[1:-1]
    return ""


# ----------------------------------------------------------------------- inspection
def inspect(path: str | Path) -> dict:
    p = Path(path)
    raw = p.read_bytes()
    has_bom = raw.startswith(b"\xef\xbb\xbf")
    text = raw.decode("utf-8-sig")
    root = parse(text)

    version = None
    for child in root.children:
        if isinstance(child, Node) and child.head == "version":
            version = child.children[0] if child.children else None

    def texts() -> list[str]:
        return [_node_text(node) for node in root.find_all("text")]

    return {
        "file": p.name,
        "bytes": len(raw),
        "bom": has_bom,
        "version": version,
        "symbols": len(root.find_all("symbol")),
        "wires": len(root.find_all("wire")),
        "junctions": len(root.find_all("junction")),
        "labels": len(root.find_all("label")) + len(root.find_all("global_label")) + len(root.find_all("hierarchical_label")),
        "texts": texts(),
        "sheets": len(root.find_all("sheet")),
        "lib_symbols": len(root.find_all("lib_symbols")),
    }


# ------------------------------------------------------------------------ annotation
def suggest_note_anchor(path: str | Path) -> tuple[float, float]:
    """Pick a free-ish spot for new notes: below the lowest symbol with a left margin."""
    root = parse(Path(path).read_text(encoding="utf-8-sig"))
    min_x, max_y = None, 0.0
    for symbol in root.find_all("symbol"):
        for at in symbol.find_all("at"):
            values = [c for c in at.children if isinstance(c, str)]
            if len(values) >= 2:
                try:
                    x, y = float(values[0]), float(values[1])
                except ValueError:
                    continue
                min_x = x if min_x is None else min(min_x, x)
                max_y = max(max_y, y)
    if min_x is None:
        return (40.0, 140.0)
    return (max(20.0, min_x - 10.0), max_y + 20.0)


def add_note(path: str | Path, note: str, at: tuple[float, float] = (150.0, 150.0), backup_dir: str | Path | None = None) -> dict:
    """Append one `(text ...)` note; returns {'inserted': bool, 'backup': path|None}."""
    p = Path(path)
    text = p.read_text(encoding="utf-8-sig")
    if f'"{note}"' in text:
        return {"inserted": False, "backup": None, "reason": "已存在相同注释"}

    root = parse(text)
    version = None
    for child in root.children:
        if isinstance(child, Node) and child.head == "version":
            version = child.children[0] if child.children else None
    # KiCad 9/10 schema allows exclude_from_sim; older documents do not.
    modern = version is not None and version.isdigit() and int(version) >= 20250114

    x, y = at
    node = ["\t(text " + json.dumps(note, ensure_ascii=False), f"\t\t(at {x:g} {y:g} 0)"]
    if modern:
        node.append("\t\t(exclude_from_sim no)")
    node += [
        "\t\t(effects",
        "\t\t\t(font",
        "\t\t\t\t(size 1.27 1.27)",
        "\t\t\t)",
        "\t\t)",
        f'\t\t(uuid "{uuid.uuid4()}")',
        "\t)",
        "",
    ]
    snippet = "\n".join(node)

    # Insert before the closing paren of the document, keeping indentation tidy.
    idx = text.rstrip().rfind(")")
    if idx < 0:
        raise ValueError("找不到文档结尾的 ')'")
    new_text = text[:idx] + snippet + text[idx:]

    backup = None
    if backup_dir:
        bdir = Path(backup_dir)
        bdir.mkdir(parents=True, exist_ok=True)
        backup = bdir / f"{p.stem}.{uuid.uuid4().hex[:8]}.bak.kicad_sch"
        shutil.copy2(p, backup)

    tmp = p.with_suffix(p.suffix + ".tmp")
    tmp.write_bytes(new_text.encode(NO_BOM))
    os.replace(tmp, p)
    return {"inserted": True, "backup": str(backup) if backup else None}


# --------------------------------------------------------------------------- sheets
def wire_sheets(path: str | Path, units: list[dict], project: str, grid: tuple[float, float] = (45.0, 35.0)) -> dict:
    """Insert one hierarchical `(sheet ...)` per unit into the root schematic.

    Idempotent: a unit whose Sheetfile is already referenced is left alone. Returns the
    list of newly inserted sheet files.
    """
    p = Path(path)
    text = p.read_text(encoding="utf-8-sig")
    root = parse(text)

    root_uuid = None
    for child in root.children:
        if isinstance(child, Node) and child.head == "uuid" and child.children:
            root_uuid = str(child.children[0]).strip('"')
            break
    if not root_uuid:
        raise ValueError("根原理图缺少 uuid")

    existing = set()
    for sheet in root.find_all("sheet"):
        for prop in sheet.find_all("property"):
            if len(prop.children) >= 2 and str(prop.children[0]).strip('"') == "Sheetfile":
                existing.add(str(prop.children[1]).strip('"'))

    step_x, step_y = grid
    blocks: list[str] = []
    inserted: list[str] = []
    page = 2
    for index, unit in enumerate(units):
        sheet_file = unit.get("sheet") or f"units/{unit['id']}.kicad_sch"
        if sheet_file in existing:
            page += 1
            continue
        col, row = index % 3, index // 3
        x = 40.0 + col * step_x
        y = 40.0 + row * step_y
        name = f"{unit.get('id', '')} {unit.get('title', '')}".strip()
        blocks.append(
            "\n".join(
                [
                    "\t(sheet",
                    f"\t\t(at {x:g} {y:g})",
                    f"\t\t(size {step_x - 10:g} {step_y - 15:g})",
                    "\t\t(fields_autoplaced yes)",
                    "\t\t(stroke",
                    "\t\t\t(width 0.1524)",
                    "\t\t\t(type solid)",
                    "\t\t)",
                    "\t\t(fill",
                    "\t\t\t(color 0 0 0 0.0000)",
                    "\t\t)",
                    f'\t\t(uuid "{uuid.uuid4()}")',
                    f'\t\t(property "Sheetname" {json.dumps(name, ensure_ascii=False)}',
                    f"\t\t\t(at {x:g} {y - 0.8:g} 0)",
                    "\t\t\t(effects",
                    "\t\t\t\t(font",
                    "\t\t\t\t\t(size 1.27 1.27)",
                    "\t\t\t\t)",
                    "\t\t\t\t(justify left bottom)",
                    "\t\t\t)",
                    "\t\t)",
                    f'\t\t(property "Sheetfile" {json.dumps(sheet_file, ensure_ascii=False)}',
                    f"\t\t\t(at {x:g} {y + step_y - 14.2:g} 0)",
                    "\t\t\t(effects",
                    "\t\t\t\t(font",
                    "\t\t\t\t\t(size 1.27 1.27)",
                    "\t\t\t\t)",
                    "\t\t\t\t(justify left top)",
                    "\t\t\t)",
                    "\t\t)",
                    "\t\t(instances",
                    f'\t\t\t(project {json.dumps(project, ensure_ascii=False)}',
                    f'\t\t\t\t(path "/{root_uuid}"',
                    f'\t\t\t\t\t(page "{page}")',
                    "\t\t\t\t)",
                    "\t\t\t)",
                    "\t\t)",
                    "\t)",
                ]
            )
        )
        inserted.append(sheet_file)
        page += 1

    if not blocks:
        return {"inserted": [], "skipped": sorted(existing)}

    idx = text.rstrip().rfind(")")
    new_text = text[:idx] + "\n".join(blocks) + "\n" + text[idx:]
    tmp = p.with_suffix(p.suffix + ".tmp")
    tmp.write_bytes(new_text.encode(NO_BOM))
    os.replace(tmp, p)
    return {"inserted": inserted, "skipped": sorted(existing)}


# ---------------------------------------------------------------------------- kicad-cli
def run_cli(cli: str, args: list[str], timeout: int = 180) -> subprocess.CompletedProcess:
    # kicad-cli prints UTF-8 (Chinese locale messages here); decoding with the
    # system code page raises UnicodeDecodeError inside subprocess' reader thread.
    # Pass the executable as argv[0] instead of using `executable=`, so the
    # subcommand stays the first real argument.
    from hwforge.proc import hidden

    return subprocess.run(
        [cli, *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        **hidden(),
    )


def erc(cli: str, sch: str | Path, out_dir: str | Path) -> dict:
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    report = out / f"erc-{uuid.uuid4().hex[:8]}.json"
    proc = run_cli(cli, ["sch", "erc", "--format", "json", "-o", str(report), str(sch)])
    if not report.exists():
        return {"ok": False, "code": proc.returncode, "stderr": (proc.stderr or "")[-800:]}
    data = json.loads(report.read_text(encoding="utf-8"))
    violations = [v for sheet in data.get("sheets", []) for v in sheet.get("violations", [])]
    return {
        "ok": proc.returncode == 0,
        "kicad": data.get("kicad_version"),
        "violations": len(violations),
        "items": violations[:10],
        "report": str(report),
    }


def netlist(cli: str, sch: str | Path, out_dir: str | Path) -> dict:
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    net = out / f"net-{uuid.uuid4().hex[:8]}.net"
    proc = run_cli(cli, ["sch", "export", "netlist", "--format", "kicadsexpr", "-o", str(net), str(sch)])
    if not net.exists():
        return {"ok": False, "code": proc.returncode, "stderr": (proc.stderr or "")[-800:]}
    root = parse(net.read_text(encoding="utf-8-sig"))
    nets = root.find_all("nets")
    comps = root.find_all("components")
    return {
        "ok": proc.returncode == 0,
        "nets": len(nets[0].find_all("net")) if nets else 0,
        "components": len(comps[0].find_all("comp")) if comps else 0,
        "file": str(net),
    }


# ------------------------------------------------------------------------------- CLI
def _main(argv: list[str]) -> int:
    import argparse

    parser = argparse.ArgumentParser(prog="hwforge.sch", description="HWF 原理图伴生工具")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_inspect = sub.add_parser("inspect", help="统计符号/网络/文本，并检查 BOM")
    p_inspect.add_argument("sch")

    p_note = sub.add_parser("annotate", help="追加一条文本注释")
    p_note.add_argument("sch")
    p_note.add_argument("note")
    p_note.add_argument("--x", type=float, default=150.0)
    p_note.add_argument("--y", type=float, default=150.0)

    p_erc = sub.add_parser("erc", help="用 kicad-cli 跑 ERC")
    p_erc.add_argument("sch")
    p_erc.add_argument("--cli", required=True)
    p_erc.add_argument("--out", default="hw/backup")

    p_net = sub.add_parser("netlist", help="导出网表并统计")
    p_net.add_argument("sch")
    p_net.add_argument("--cli", required=True)
    p_net.add_argument("--out", default="hw/backup")

    args = parser.parse_args(argv)
    if args.cmd == "inspect":
        print(json.dumps(inspect(args.sch), ensure_ascii=False, indent=2))
        return 0
    if args.cmd == "annotate":
        print(json.dumps(add_note(args.sch, args.note, (args.x, args.y)), ensure_ascii=False))
        return 0
    if args.cmd == "erc":
        print(json.dumps(erc(args.cli, args.sch, args.out), ensure_ascii=False, indent=2))
        return 0
    if args.cmd == "netlist":
        print(json.dumps(netlist(args.cli, args.sch, args.out), ensure_ascii=False, indent=2))
        return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(_main(__import__("sys").argv[1:]))
