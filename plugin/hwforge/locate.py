"""Locate a project directory from a document filename (IPC fallback)."""

from __future__ import annotations

from pathlib import Path

from hwforge.workspace import discover


def find_by_filename(filename: str, roots: list[Path] | None = None) -> Path | None:
    if not filename:
        return None
    candidates = []
    for item in discover(roots, limit=200, max_depth=4):
        root = Path(item["root"])
        if root.name == filename:
            candidates.append(root)
            continue
        try:
            if any(p.name == filename for p in root.iterdir() if p.is_file()):
                candidates.append(root)
        except OSError:
            continue
    return candidates[0] if candidates else None
