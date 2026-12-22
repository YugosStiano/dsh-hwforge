"""PCB 侧审计与回滚：所有写操作留事件，layout.json 每次覆盖前留备份。

事件落在 `hw/events.jsonl`（一行一个 JSON），备份落在 `hw/backup/layout-*.json`。
回滚：`python -m hwforge.audit restore --root <工程>` 取最近一份备份覆盖 layout.json。
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
import time
from pathlib import Path

MAX_BACKUPS = 20


def record(root: Path, kind: str, detail: dict | None = None) -> None:
    events = root / "hw" / "events.jsonl"
    events.parent.mkdir(parents=True, exist_ok=True)
    payload = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S"), "kind": kind, "detail": detail or {}}
    with events.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(payload, ensure_ascii=False) + "\n")


def backup(root: Path, path: Path) -> Path | None:
    if not path.exists():
        return None
    folder = root / "hw" / "backup"
    folder.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    target = folder / f"layout-{stamp}.json"
    if target.exists():
        target = folder / f"layout-{stamp}-{int(time.time() * 1000) % 1000:03d}.json"
    shutil.copy2(path, target)
    backups = sorted(folder.glob("layout-*.json"))
    for stale in backups[:-MAX_BACKUPS]:
        stale.unlink(missing_ok=True)
    return target


def latest_backup(root: Path) -> Path | None:
    backups = sorted((root / "hw" / "backup").glob("layout-*.json"))
    return backups[-1] if backups else None


def restore(root: Path) -> dict:
    backup_file = latest_backup(root)
    if not backup_file:
        return {"ok": False, "error": "没有可回滚的备份"}
    layout = root / "hw" / "pcb" / "layout.json"
    layout.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(backup_file, layout)
    record(root, "layout.restore", {"from": backup_file.name})
    return {"ok": True, "restored": str(layout), "from": backup_file.name}


def main(argv: list[str] | None = None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass
    parser = argparse.ArgumentParser(prog="hwforge.audit")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_restore = sub.add_parser("restore", help="回滚 layout.json 到最近备份")
    p_restore.add_argument("--root", required=True)
    p_events = sub.add_parser("events", help="打印最近事件")
    p_events.add_argument("--root", required=True)
    p_events.add_argument("--limit", type=int, default=20)
    args = parser.parse_args(argv)

    root = Path(args.root).resolve()
    if args.cmd == "restore":
        print(json.dumps(restore(root), ensure_ascii=False))
        return 0
    events_file = root / "hw" / "events.jsonl"
    if not events_file.exists():
        print("没有事件记录")
        return 0
    lines = events_file.read_text(encoding="utf-8").splitlines()[-args.limit:]
    for line in lines:
        print(line)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
