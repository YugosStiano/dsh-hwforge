"""判定“当前工程”：KiCad IPC 给文件名，再用 KiCad 的 MRU 列表定位目录。

KiCad 10 的 IPC 只回文档文件名（project 字段为空），所以流程是：
IPC 文件名 → kicad.json 里的最近工程列表 → 全盘受限搜索 → 上次用过的目录。
"""

from __future__ import annotations

import json
import os
from pathlib import Path

from hwforge import workspace as wslib
from hwforge.locate import find_by_filename

KICAD_CONFIG = Path(os.environ.get("APPDATA", str(Path.home()))) / "kicad" / "10.0"
DOC_SUFFIXES = (".kicad_pro", ".kicad_sch", ".kicad_pcb")


def _ipc():
    from kipy import KiCad

    return KiCad(None)


def _doc_type(kind: str):
    from kipy.proto.common.types.base_types_pb2 import DocumentType

    return DocumentType.DOCTYPE_PCB if kind == "pcb" else DocumentType.DOCTYPE_SCHEMATIC


def _walk_strings(node, out: list[str]) -> None:
    if isinstance(node, str):
        out.append(node)
    elif isinstance(node, dict):
        for value in node.values():
            _walk_strings(value, out)
    elif isinstance(node, list):
        for value in node:
            _walk_strings(value, out)


def recent_projects() -> list[Path]:
    """Project paths KiCad remembers (kicad.json lists them newest-first)."""
    config = KICAD_CONFIG / "kicad.json"
    if not config.exists():
        return []
    try:
        data = json.loads(config.read_text(encoding="utf-8", errors="replace"))
    except Exception:  # noqa: BLE001
        return []
    strings: list[str] = []
    _walk_strings(data, strings)
    seen: list[Path] = []
    for value in strings:
        if value.lower().endswith(".kicad_pro") and Path(value).exists():
            path = Path(value)
            if path not in seen:
                seen.append(path)
    return seen


def root_for_document(filename: str) -> Path | None:
    """Map an open document's file name to its project directory."""
    if not filename:
        return None
    target = filename.lower()
    for project in recent_projects():
        root = project.parent
        if project.name.lower() == target:
            return root
        try:
            if any(p.name.lower() == target for p in root.iterdir() if p.is_file()):
                return root
        except OSError:
            continue
    # Same stem as a recent project (FOC.kicad_sch ↔ FOC.kicad_pro)
    stem = Path(filename).stem.lower()
    for project in recent_projects():
        if project.stem.lower() == stem:
            return project.parent
    return find_by_filename(filename)


def open_document(kind: str = "pcb") -> dict | None:
    """Describe the document open in the running editor, if IPC answers."""
    try:
        kicad = _ipc()
        docs = kicad.get_open_documents(_doc_type(kind))
    except Exception:  # noqa: BLE001
        return None
    if not docs:
        return None
    doc = docs[0]
    filename = (
        getattr(doc, "board_filename", None)
        or getattr(doc, "schematic_filename", None)
        or ""
    )
    root = None
    try:
        path = getattr(kicad.get_project(doc), "path", "") or ""
        if path:
            candidate = Path(path)
            # KiCad may report the project directory or the .kicad_pro file.
            root = candidate if candidate.is_dir() else candidate.parent
    except Exception:  # noqa: BLE001
        root = None
    if root is None:
        root = root_for_document(filename)
    return {"filename": filename, "root": root}


def _descend_to_workspace(root: Path) -> Path:
    """If the resolved directory is not an HWF workspace, look one level down."""
    if (root / "hw" / "hw.json").exists():
        return root
    try:
        children = [child for child in root.iterdir() if child.is_dir() and (child / "hw" / "hw.json").exists()]
    except OSError:
        return root
    if len(children) == 1:
        return children[0]
    for child in children:
        if child.name.lower() == root.name.lower():
            return child
    return root


def project_root(kind: str = "pcb") -> Path | None:
    doc = open_document(kind)
    if doc and doc.get("root") and Path(doc["root"]).exists():
        return Path(doc["root"]).resolve()
    return None


def resolve(kind: str = "pcb", explicit: str | None = None) -> tuple[Path | None, str]:
    """Return (root, source) where source explains where the answer came from."""
    if explicit and Path(explicit).exists():
        path = Path(explicit)
        return (path.parent if path.is_file() else path).resolve(), "参数"

    env = os.environ.get("HWF_PROJECT")
    if env and Path(env).exists():
        return Path(env).resolve(), "环境变量"

    doc = open_document(kind)
    if doc and doc.get("root") and Path(doc["root"]).exists():
        root = Path(doc["root"]).resolve()
        return _descend_to_workspace(root), f"KiCad 当前文件（{doc.get('filename')}）"

    recents = recent_projects()
    if recents:
        return recents[0].parent.resolve(), "KiCad 最近工程"

    state_name = "pcb-window.json" if kind == "pcb" else "sch-window.json"
    last = wslib.read_state(state_name).get("root")
    if last and Path(last).exists():
        return Path(last).resolve(), "上次使用"

    return None, "未找到"
