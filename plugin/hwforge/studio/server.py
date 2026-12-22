"""HWF Studio：在 DSH 里打开的原生交互界面（本地 HTTP 服务）。

不依赖 KiCad 插件：直接读写工程里的 hw/ 数据，需要时调 kicad-cli / IPC。
启动：python -m hwforge.studio.server [--port 8766]
"""

from __future__ import annotations

import json
import mimetypes
import hashlib
import tempfile
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

HERE = Path(__file__).resolve().parent
PLUGIN_ROOT = HERE.parent.parent
sys.path.insert(0, str(PLUGIN_ROOT))

from hwforge import audit as auditlib  # noqa: E402
from hwforge import projectprefs  # noqa: E402
from hwforge import workspace as wslib  # noqa: E402
from hwforge.pcb import prefs as preflib
from hwforge.studio import units as unitlib  # noqa: E402
from hwforge.pcb import scopeprompt  # noqa: E402

STATE_FILE = Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "hwforge" / "studio.json"
def _find_kicad_bin(exe_name: str, env_name: str) -> str:
    """Locate KiCad's binary: env override, standard install dirs, PATH."""
    env = os.environ.get(env_name)
    if env and Path(env).exists():
        return env
    candidates = []
    for root in (Path(r"C:\Program Files\KiCad"), Path(r"D:\Program Files\KiCad")):
        if root.exists():
            for version_dir in sorted(root.iterdir(), reverse=True):
                binary = version_dir / "bin" / exe_name
                if binary.exists():
                    candidates.append(str(binary))
    found = shutil.which(exe_name)
    if found:
        candidates.append(found)
    return candidates[0] if candidates else f"{exe_name}"


KICAD_CLI = _find_kicad_bin("kicad-cli.exe", "HWF_KICAD_CLI")
KICAD_EXE = _find_kicad_bin("kicad.exe", "HWF_KICAD_EXE")
_lock = threading.Lock()
CREATE_NO_WINDOW = 0x08000000
_EDA_LOCK = threading.Lock()
_EDA_STATE = {"spawned": False, "checked": 0.0}


def editor_target(root, scope):
    if not isinstance(scope, dict) or scope.get('target') not in ('pcb', 'sch') or scope.get('kind') not in ('unit', 'global', 'custom'):
        raise ValueError('请选择有效的提示词目标和范围')
    unit = scope.get('unitId')
    if scope['kind'] == 'unit':
        if not isinstance(unit, str) or not unit or unit not in unit_dirs(root):
            raise ValueError('请重新选择有效单元')
    elif unit:
        raise ValueError('当前范围不接受单元编号')
    path = scopeprompt.prompt_path(root, scope)
    if path.resolve().parent != root.resolve() / 'hw' / 'prompts' or path.is_symlink():
        raise ValueError('提示词路径无效')
    return path


def editor_version(data):
    return hashlib.sha256(data).hexdigest() if data is not None else 'missing'


def save_editor(root, body):
    if body.get('root') != str(root):
        raise ValueError('工程已切换，请重新预览')
    target = editor_target(root, body.get('scope'))
    text = body.get('text')
    if not isinstance(text, str) or not text.strip():
        raise ValueError('提示词不能为空，原文件未改动')
    old = target.read_bytes() if target.exists() else None
    if body.get('version') != editor_version(old) or body.get('target') != target.name:
        raise ValueError('文件或范围已变化，编辑内容已保留。请复制修改后重新预览')
    data = text.encode('utf-8')
    target.parent.mkdir(parents=True, exist_ok=True)
    if old != data:
        if old is not None:
            directory = root / 'hw' / 'backup' / 'prompt-edits'
            directory.mkdir(parents=True, exist_ok=True)
            with (directory / f'{time.time_ns()}-{target.name}').open('xb') as out:
                out.write(old)
        with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as tmp:
            tmp.write(data)
        staged = Path(tmp.name)
        try:
            if (target.read_bytes() if target.exists() else None) != old:
                raise ValueError('保存期间文件发生变化，请复制修改后重新预览')
            staged.replace(target)
        finally:
            staged.unlink(missing_ok=True)
    return {'ok': True, 'target': target.name, 'chars': len(text), 'version': editor_version(data)}


def run_hidden(args, **kwargs):
    """subprocess.run without a console window (Windows)."""
    kwargs["creationflags"] = CREATE_NO_WINDOW
    kwargs.pop("windowsHide", None)
    return subprocess.run(args, **kwargs)


def popen_hidden(args, **kwargs):
    kwargs["creationflags"] = CREATE_NO_WINDOW
    kwargs.pop("windowsHide", None)
    return subprocess.Popen(args, **kwargs)


# ----------------------------------------------------------------- helpers
def read_json(path: Path, default=None):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return default


def write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def current_root() -> Path | None:
    raw = read_json(STATE_FILE, {}).get("root")
    if raw and Path(raw).exists():
        return Path(raw)
    return None


def set_root(root: Path) -> None:
    write_json(STATE_FILE, {"root": str(root)})


def unit_dirs(root: Path) -> dict[str, Path]:
    found = {}
    for entry in sorted((root / "hw" / "units").glob("*")):
        if not entry.is_dir():
            continue
        data = read_json(entry / "unit.json", {})
        uid = data.get("id") or entry.name
        found[uid] = entry
    return found


def layout_file(root: Path) -> Path:
    return root / "hw" / "pcb" / "layout.json"


def hw_file(root: Path) -> Path:
    return root / "hw" / "hw.json"


def tasks_of(root: Path) -> list[dict]:
    rows = []
    for path in sorted((root / "hw" / "tasks").glob("req-*.json")):
        data = read_json(path, {})
        if data:
            rows.append(
                {
                    "id": data.get("id") or path.stem,
                    "type": data.get("type"),
                    "unitId": data.get("unitId"),
                    "state": data.get("state"),
                    "attempts": data.get("attempts", 0),
                    "lastError": data.get("lastError"),
                    "createdAt": data.get("createdAt"),
                }
            )
    return sorted(rows, key=lambda item: item.get("createdAt") or "", reverse=True)


def _copper_layers(board_file: Path) -> list[str]:
    """Copper layers declared in the board file, in stack order."""
    try:
        text = board_file.read_text(encoding="utf-8", errors="replace")[:30000]
    except Exception:  # noqa: BLE001
        return []
    names = []
    for match in re.finditer(r'\(\d+\s+"(F\.Cu|In\d+\.Cu|B\.Cu)"', text):
        if match.group(1) not in names:
            names.append(match.group(1))
    if not names:
        for match in re.finditer(r'\(layer[^)]*"(In\d+\.Cu)"', text):
            if match.group(1) not in names:
                names.append(match.group(1))

    def order(name: str) -> tuple:
        return (0 if name == "F.Cu" else 2 if name == "B.Cu" else 1, name)

    return sorted(names, key=order)


def build_scope_state(root: Path) -> dict:
    layout = read_json(layout_file(root), {}) or {}
    hw = read_json(hw_file(root), {}) or {}
    units = []
    for uid, folder in unit_dirs(root).items():
        unit = read_json(folder / "unit.json", {}) or {}
        units.append(
            {
                "id": uid,
                "title": unit.get("title", ""),
                "sheet": unit.get("sheet", ""),
                "criticalSignals": unit.get("criticalSignals") or [],
                "loops": unit.get("loops") or [],
                "powerPins": unit.get("powerPins") or [],
                "promptVersion": (unit.get("prompt") or {}).get("version", 0),
                "hasPrompt": (folder / "prompt.md").exists(),
            }
        )
    return {
        "root": str(root),
        "name": hw.get("name") or root.name,
        "workflow": hw.get("workflow") or {},
        "binding": hw.get("binding") or {},
        "units": units,
        "projectPreferences": projectprefs.load(hw),
        "preferences": preflib.snapshot_for_prompt(preflib.merge(root, layout)),
        "regions": layout.get("regions") or [],
        "guides": layout.get("guides") or [],
        "boardPreferences": layout.get("boardPrefs") or [],
        "scope": layout.get("scope") or {},
        "tasks": tasks_of(root),
    }


# ----------------------------------------------------------------- server
class Handler(BaseHTTPRequestHandler):
    server_version = "HWFStudio/0.3"

    def log_message(self, fmt, *args):  # quieter console
        if os.environ.get("HWF_STUDIO_VERBOSE"):
            super().log_message(fmt, *args)

    # ---- utilities
    def _send(self, status: int, payload, content_type="application/json; charset=utf-8"):
        body = payload if isinstance(payload, bytes) else json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _json_body(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        if not length:
            return {}
        try:
            return json.loads(self.rfile.read(length).decode("utf-8"))
        except Exception:  # noqa: BLE001
            return {}

    def _root_from_query(self, parsed) -> Path | None:
        raw = (parse_qs(parsed.query).get("root") or [""])[0]
        if raw:
            candidate = Path(raw)
            if candidate.exists():
                return candidate
        return current_root()

    def _backup_layout(self, root: Path, layout: dict) -> None:
        """写 layout.json 前留一份快照，避免误覆盖后无从恢复。"""
        try:
            from datetime import datetime

            stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
            target = root / "hw" / "backup" / f"layout-{stamp}.json"
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(json.dumps(layout, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        except Exception:  # noqa: BLE001
            pass

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        path = parsed.path
        try:
            if path in ("/", "/index.html"):
                page = (HERE / "index.html").read_bytes()
                self._send(200, page, "text/html; charset=utf-8")
                return
            if path == "/api/health":
                self._send(200, {"ok": True, "root": str(current_root() or "")})
                return
            if path == "/api/projects":
                items = wslib.discover(limit=60)
                root = current_root()
                if root and all(str(root) != item["root"] for item in items):
                    items.insert(0, {"root": str(root), "name": root.name, "workspace": wslib.is_workspace(root), "kicad": True, "mtime": 0})
                self._send(200, {"projects": items})
                return
            if path == "/api/state":
                root = self._root_from_query(parsed)
                if not root:
                    self._send(200, {"ok": False, "error": "未选择工程"})
                    return
                self._send(200, {"ok": True, **build_scope_state(root)})
                return
            if path == "/api/change/diff":
                query = parse_qs(parsed.query)
                root = current_root()
                cid = (query.get("id") or [""])[0]
                file = Path(root) / "hw" / "changes" / cid / "diff.json" if root and cid else None
                if file and file.exists():
                    self._send(200, {"ok": True, "diff": json.loads(file.read_text(encoding="utf-8"))})
                else:
                    self._send(200, {"ok": False, "error": "没有 diff"})
                return
            if path == "/api/sessions":
                self._send(200, {"ok": True, "binding": self._binding(), "sessions": self._sessions()})
                return
            if path == "/api/fs/list":
                query = parse_qs(parsed.query)
                target = (query.get("path") or [""])[0]
                items = []
                if not target:
                    for letter in "CDEFGHIJ":
                        drive = Path(f"{letter}:\\")
                        if drive.exists():
                            items.append({"name": letter + ":\\", "path": str(drive), "dir": True, "project": False})
                else:
                    base = Path(target)
                    if base.is_dir():
                        for child in sorted(base.iterdir()):
                            if not child.is_dir() or child.name.startswith("."):
                                continue
                            items.append({"name": child.name, "path": str(child), "dir": True,
                                          "project": any(child.glob("*.kicad_pro")) or (child / "hw" / "hw.json").exists()})
                parent = ""
                if target:
                    base = Path(target)
                    parent = str(base.parent) if base.parent != base else ""
                self._send(200, {"ok": True, "path": target, "parent": parent, "items": items[:400]})
                return
            if path == "/api/units/discover":
                root = current_root()
                if not root:
                    self._send(200, {"ok": False, "error": "未选择工程"})
                    return
                self._send(200, {"ok": True, "candidates": unitlib.discover(root)})
                return
            if path == "/api/netcheck":
                root = current_root()
                if not root:
                    self._send(200, {"ok": False, "error": "未选择工程"})
                    return
                sch = self._sch_netlist(root)
                board = self._board(root)
                mismatches = []
                if board.get("ok"):
                    for pad in board["pads"]:
                        key = f"{pad['ref']}.{pad['number']}"
                        want = sch.get(key)
                        have = pad.get("net") or ""
                        if want and have != want:
                            mismatches.append({"pin": key, "schematic": want, "pcb": have})
                        elif not want and have and pad["ref"]:
                            mismatches.append({"pin": key, "schematic": "", "pcb": have})
                self._send(200, {"ok": True, "source": "schematic", "mismatchCount": len(mismatches),
                                 "mismatches": mismatches[:200]})
                return
            if path == "/api/schematic":
                root = current_root()
                if not root:
                    self._send(200, {"ok": False, "error": "未选择工程"})
                    return
                query = parse_qs(parsed.query)
                unit_id = (query.get("unit") or [""])[0]
                state = build_scope_state(root)
                unit = next((u for u in state["units"] if u["id"] == unit_id), None)
                hw = read_json(hw_file(root), {}) or {}
                pro = next(iter(sorted(root.glob("*.kicad_pro"))), None)
                root_name = (pro.stem + ".kicad_sch") if pro and (root / (pro.stem + ".kicad_sch")).exists() else (hw.get("kicad") or {}).get("sch") or ""
                sheet_file = (unit or {}).get("sheet") or root_name
                if sheet_file == root_name and unit:
                    sheet_file = root_name
                if not root_name or not (root / root_name).exists():
                    self._send(200, {"ok": False, "error": "缺少根原理图"})
                    return
                from hwforge.studio import schview

                svg = schview.export_svg(root, root / "hw" / "cache", sheet_file, root_name)
                if not svg:
                    self._send(200, {"ok": False, "error": "原理图导出失败"})
                    return
                nets = self._sch_netlist(root)
                parsed_data = schview.parse_sheet(root / root_name, root / sheet_file, nets)
                self._send(200, {"ok": True, "unit": unit_id, "sheet": sheet_file, "svg": svg, **parsed_data})
                return
            if path == "/api/netlist":
                root = current_root()
                if not root:
                    self._send(200, {"ok": False, "error": "未选择工程"})
                    return
                self._send(200, {"ok": True, "nets": self._sch_netlist(root)})
                return
            if path == "/api/status":
                root = current_root()
                if not root:
                    self._send(200, {"ok": True, "busy": 0, "tasks": []})
                    return
                tasks = []
                for path_item in sorted((Path(root) / "hw" / "tasks").glob("req-*.json")):
                    data = read_json(path_item, {}) or {}
                    tasks.append({"id": data.get("id"), "type": data.get("type"),
                                  "state": data.get("state"), "unitId": data.get("unitId")})
                busy = [x for x in tasks if x["state"] in ("accepted", "running")]
                changes = []
                for change in self._changes(root):
                    if change.get("state") != "requested":
                        continue
                    # 任务已结束的变更单不能再算“待处理”，顺手把状态补齐
                    task_id = change.get("taskId")
                    task_state = None
                    if task_id:
                        task_file = Path(root) / "hw" / "tasks" / f"{task_id}.json"
                        if task_file.exists():
                            task_state = (read_json(task_file, {}) or {}).get("state")
                    if task_state in ("done", "failed"):
                        change["state"] = "ready" if task_state == "done" else "failed"
                        record_file = Path(root) / "hw" / "changes" / f"{change['id']}.json"
                        if record_file.exists():
                            record_file.write_text(json.dumps(change, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                        continue
                    if task_state is None and task_id:
                        # 任务文件都不存在 → 视为失败，避免永久“工作中”
                        change["state"] = "failed"
                        record_file = Path(root) / "hw" / "changes" / f"{change['id']}.json"
                        if record_file.exists():
                            record_file.write_text(json.dumps(change, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                        continue
                    changes.append(change)
                counts = {}
                for item in tasks:
                    counts[item["state"]] = counts.get(item["state"], 0) + 1
                signature = ";".join(f"{k}={v}" for k, v in sorted(counts.items())) + f"|chg={len(changes)}"
                # 最近结束的任务 -> 应切到的界面
                nav = ""
                finished = sorted(
                    (p for p in (Path(root) / "hw" / "tasks").glob("req-*.json")),
                    key=lambda p: p.stat().st_mtime, reverse=True,
                )
                for path_item in finished:
                    item = read_json(path_item, {}) or {}
                    if item.get("state") not in ("done", "failed"):
                        continue
                    kind = item.get("type") or ""
                    if kind == "prompt.rewrite":
                        nav = "prompt"
                    elif kind == "change.apply":
                        scope = {}
                        for change in self._changes(root):
                            if change.get("taskId") == item.get("id"):
                                scope = change.get("scope") or {}
                                break
                        nav = "units" if (scope.get("target") == "sch") else "layout"
                    elif kind.startswith("sch") or kind.startswith("unit") or kind.startswith("schematic"):
                        nav = "units"
                    elif kind == "agent.bootstrap":
                        nav = "units"
                    break
                self._send(200, {"ok": True, "busy": len(busy), "pendingChanges": len(changes),
                                 "counts": counts, "signature": signature, "nav": nav, "tasks": busy[-5:]})
                return
            if path == "/api/change/list":
                root = current_root()
                self._send(200, {"ok": bool(root), "changes": self._changes(root) if root else []})
                return
            if path == "/api/eda/state":
                self._send(200, {"ok": True, "state": self._eda_state()})
                return
            if path == "/api/render":
                root = current_root()
                if not root:
                    self._send(200, {"ok": False, "error": "未选择工程"})
                    return
                query = parse_qs(parsed.query)
                layers = (query.get("layers") or ["F.Cu,B.Cu,F.Silkscreen,B.Silkscreen,Edge.Cuts"])[0]
                preview = (query.get("preview") or [""])[0]
                pour = (query.get("pour") or ["1"])[0] != "0"
                self._send(200, self._render(root, layers, preview, pour))
                return
            if path == "/api/board":
                root = current_root()
                if not root:
                    self._send(200, {"ok": False, "error": "未选择工程"})
                    return
                self._send(200, self._board(root))
                return
            if path == "/api/prompt":
                root = current_root()
                if not root:
                    self._send(200, {"ok": False, "error": "未选择工程"})
                    return
                scope = dict(read_json(layout_file(root), {}).get("scope") or {})
                target = (parse_qs(parsed.query).get("target") or [""])[0]
                if target in ("sch", "pcb"):
                    scope["target"] = target
                query = parse_qs(parsed.query)
                if 'kind' in query:
                    scope['kind'] = query['kind'][0]
                    scope['unitId'] = query.get('unitId', [None])[0]
                    scope['prompt'] = query.get('prompt', [''])[0]
                candidate = editor_target(root, scope)
                raw = candidate.read_bytes() if candidate.exists() else None
                stored = raw.decode('utf-8-sig') if raw is not None else None
                state = build_scope_state(root)
                hw = read_json(hw_file(root), {}) or {}
                hw["_units_detail"] = {u["id"]: u for u in state["units"]}
                hw["projectPreferences"] = projectprefs.load(hw)
                hw["boardPrefs"] = (read_json(layout_file(root), {}) or {}).get("boardPrefs") or []
                built = scopeprompt.build(scope, state["preferences"], state["regions"], state["guides"], hw)
                info = scopeprompt.status(root, scope)
                text = stored if stored is not None else built
                self._send(200, {"ok": True, "text": text, "draft": built,
                                 "root": str(root), "target": candidate.name, "version": editor_version(raw),
                                 "source": "ai" if stored else "draft", "stale": False, **info})
                return
                self._send(404, {"ok": False, "error": "not found"})
        except Exception:  # noqa: BLE001
            self._send(500, {"ok": False, "error": traceback.format_exc()})

    # ---- actions
    def _save_unit(self, root: Path, body: dict) -> None:
        uid = body.get("id")
        folder = unit_dirs(root).get(uid)
        if not folder:
            raise ValueError(f"未知单元 {uid}")
        unit = read_json(folder / "unit.json", {}) or {}
        for key in ("criticalSignals", "loops", "powerPins", "layoutNotes", "routeNotes", "title"):
            if key in body:
                unit[key] = body[key]
        unit.setdefault("history", []).append(
            {"at": time.strftime("%Y-%m-%dT%H:%M:%S"), "by": "hwf-studio", "summary": "studio save"}
        )
        unit["history"] = unit["history"][-20:]
        write_json(folder / "unit.json", unit)

    def _eda_state(self) -> str:
        """Report whether the EDA is running; never spawns anything."""
        try:
            output = run_hidden(
                ["tasklist", "/FI", "IMAGENAME eq kicad.exe", "/NH"],
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10,
            ).stdout or ""
            return "running" if "kicad.exe" in output.lower() else "closed"
        except Exception as exc:  # noqa: BLE001
            return f"unknown: {exc}"

    def _open_eda(self, root: Path) -> dict:
        """Explicit user request: start KiCad once, without console windows."""
        with _EDA_LOCK:
            state = self._eda_state()
            if state == "running":
                return {"ok": True, "state": "running"}
            project = next(iter(sorted(root.glob("*.kicad_pro"))), None)
            target = str(project) if project else str(root)
            try:
                popen_hidden([KICAD_EXE, target], cwd=str(root), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                _EDA_STATE["spawned"] = True
                return {"ok": True, "state": "started"}
            except Exception as exc:  # noqa: BLE001
                return {"ok": False, "state": "error", "error": str(exc)}

    def _render(self, root: Path, layers: str, preview: str = "", pour: bool = True) -> dict:
        """Board picture produced by KiCad itself (kicad-cli svg plot)."""
        board = self._board_file(root)
        if preview:
            candidate = root / "hw" / "changes" / preview / "preview.kicad_pcb"
            if candidate.exists():
                board = candidate
        if not board:
            return {"ok": False, "error": "没有 .kicad_pcb"}
        cache_dir = root / "hw" / "cache"
        cache_dir.mkdir(parents=True, exist_ok=True)
        target = board
        if not pour:
            stripped = cache_dir / "no-zones.kicad_pcb"
            text = board.read_text(encoding="utf-8")
            # 平衡括号删除所有 (zone ...) 块
            out_parts, i = [], 0
            while True:
                j = text.find("(zone", i)
                if j < 0:
                    out_parts.append(text[i:])
                    break
                out_parts.append(text[i:j])
                depth, k = 0, j
                while k < len(text):
                    if text[k] == "(":
                        depth += 1
                    elif text[k] == ")":
                        depth -= 1
                        if depth == 0:
                            break
                    k += 1
                i = k + 1
            text = "".join(out_parts)
            stripped.write_text(text, encoding="utf-8")
            target = stripped
        out = cache_dir / ("render.svg" if pour else "render-nopour.svg")
        key = cache_dir / "render.key"
        signature = f"{layers}|{target.stat().st_mtime_ns}|pour={pour}"
        try:
            if key.exists() and key.read_text(encoding="utf-8") == signature and out.exists():
                svg = out.read_text(encoding="utf-8")
                return {"ok": True, "svg": svg, "cached": True, "empty": len(svg) < 3000, "eda": self._eda_state()}
        except Exception:  # noqa: BLE001
            pass
        proc = run_hidden(
            [KICAD_CLI, "pcb", "export", "svg", "-l", layers, "--exclude-drawing-sheet",
             "--page-size-mode", "2", "--mode-single", "--check-zones", "-o", str(out), str(target)],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
        )
        if not out.exists():
            return {"ok": False, "error": (proc.stderr or proc.stdout or "导出失败")[:400]}
        svg = out.read_text(encoding="utf-8")
        key.write_text(signature, encoding="utf-8")
        return {"ok": True, "svg": svg, "cached": False, "empty": len(svg) < 3000, "eda": self._eda_state()}

    def _prompt_file_for(self, root: Path, scope: dict) -> str:
        target = "sch" if (scope.get("target") or "pcb") == "sch" else "pcb"
        kind = scope.get("kind") or "global"
        if kind == "unit" and scope.get("unitId"):
            key = f"unit-{scope['unitId']}"
        elif kind == "custom":
            key = "custom"
        else:
            key = "global"
        candidate = Path(root) / "hw" / "prompts" / f"{target}-{key}.md"
        return str(candidate.relative_to(root)) if candidate.exists() else "（暂无提示词，按草稿与单位标注执行）"

    # ---------------------------------------------------------- sessions
    def _sessions(self) -> list[dict]:
        folder = Path(os.environ.get("USERPROFILE", "")) / ".dsh" / "storages" / "session_projcache" / "sessions"
        archived = set()
        try:
            store = json.loads((folder.parents[1] / "workspace.json").read_text(encoding="utf-8"))
            archived = set((store.get("global") or {}).get("archivedSessionIds") or [])
        except Exception:  # noqa: BLE001
            archived = set()
        items = []
        for path in sorted(folder.glob("session-*.json")) if folder.exists() else []:
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except Exception:  # noqa: BLE001
                continue
            record = data.get("record") if isinstance(data.get("record"), dict) else data
            title = ""
            rows = record.get("rows") if isinstance(record.get("rows"), dict) else {}
            row_title = rows.get("title") if isinstance(rows.get("title"), dict) else {}
            if isinstance(row_title.get("val"), str) and row_title["val"].strip():
                title = row_title["val"].strip()[:60]
            for key in ("title", "name", "summary"):
                if isinstance(record.get(key), str) and record[key].strip():
                    title = record[key].strip()[:60]
                    break
            if not title:
                messages = record.get("messages") or []
                for message in messages:
                    text = str(message.get("content") or "").strip()
                    if text:
                        title = text.replace("\n", " ")[:50]
                        break
            if not title:
                title = (record.get("modifiedAt") or record.get("updatedAt") or path.stem)[:19]
            session_id = record.get("id") or path.stem
            if session_id in archived or path.stem in archived:
                continue
            items.append({"id": session_id, "title": title})
        return items

    def _binding(self) -> dict:
        root = current_root()
        if not root:
            return {}
        hw = read_json(Path(root) / "hw" / "hw.json", {}) or {}
        return hw.get("binding") or {}

    # ---------------------------------------------------------- changes
    def _changes(self, root: Path) -> list[dict]:
        folder = Path(root) / "hw" / "changes"
        items = []
        for path in sorted(folder.glob("*.json")) if folder.exists() else []:
            try:
                items.append(json.loads(path.read_text(encoding="utf-8")))
            except Exception:  # noqa: BLE001
                continue
        return items

    def _change_start(self, root: Path, payload: dict) -> dict:
        board = self._board_file(root)
        if not board:
            return {"ok": False, "error": "没有 .kicad_pcb"}
        change_id = "chg-" + time.strftime("%Y%m%d-%H%M%S")
        folder = Path(root) / "hw" / "changes" / change_id
        folder.mkdir(parents=True, exist_ok=True)
        shutil.copy2(board, folder / "preview.kicad_pcb")
        record = {
            "id": change_id, "state": "requested",
            "note": payload.get("note") or "",
            "scope": payload.get("scope") or {},
            "board": board.name,
            "preview": f"{change_id}/preview.kicad_pcb",
            "createdAt": time.strftime("%Y-%m-%dT%H:%M:%S"),
        }
        # Mailbox task so the bound Session actually performs the change.
        tasks = Path(root) / "hw" / "tasks"
        tasks.mkdir(parents=True, exist_ok=True)
        task_id = "req-" + time.strftime("%Y%m%d-%H%M%S") + "-" + f"{int(time.time() * 1000) % 1000:03d}"
        prompt_file = self._prompt_file_for(root, record.get("scope") or {})
        task = {
            "schema": "hwforge/task@1",
            "id": task_id,
            "type": "change.apply",
            "unitId": (record.get("scope") or {}).get("unitId") or "",
            "instruction": (
                f"【应用变更】变更单 {change_id}\n"
                f"目标板：hw/changes/{change_id}/preview.kicad_pcb（只改这个文件，不要动正式板）\n"
                f"提示词：{prompt_file}\n"
                f"说明：{record.get('note') or '（无）'}\n"
                "要求：按提示词在 preview 板上完成布局/布线/铺铜；完成后写 hw/changes/<id>/diff.json"
                "（改动清单 + DRC 结论），并把本任务 state 改为 done。"
            ),
            "state": "pending",
            "attempts": 0,
            "createdAt": record["createdAt"],
            "guard": {"onlyScope": True, "noRefRenumber": True, "onlyPreviewBoard": True},
        }
        (tasks / f"{task_id}.json").write_text(
            json.dumps(task, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        record["taskId"] = task_id
        (Path(root) / "hw" / "changes" / f"{change_id}.json").write_text(
            json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        return {"ok": True, "change": record}

    def _change_finish(self, root: Path, change_id: str | None, accept: bool) -> dict:
        if not change_id:
            return {"ok": False, "error": "缺少 id"}
        folder = Path(root) / "hw" / "changes" / change_id
        record_file = Path(root) / "hw" / "changes" / f"{change_id}.json"
        if not record_file.exists():
            return {"ok": False, "error": "变更单不存在"}
        record = json.loads(record_file.read_text(encoding="utf-8"))
        board = self._board_file(root)
        if accept and board and (folder / "preview.kicad_pcb").exists():
            backup = Path(root) / "hw" / "backup" / f"{board.stem}-{time.strftime('%Y%m%d-%H%M%S')}.kicad_pcb"
            backup.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(board, backup)
            shutil.copy2(folder / "preview.kicad_pcb", board)
            record["backup"] = str(backup.relative_to(root))
            record["state"] = "applied"
        else:
            record["state"] = "discarded" if not accept else "failed"
        record["finishedAt"] = time.strftime("%Y-%m-%dT%H:%M:%S")
        record_file.write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return {"ok": True, "change": record}

    def _sch_netlist(self, root: Path) -> dict:
        """Parse the schematic netlist: authoritative pin -> net mapping."""
        import re as _re

        root_sch = None
        pro = next(iter(sorted(root.glob("*.kicad_pro"))), None)
        if pro and (root / f"{pro.stem}.kicad_sch").exists():
            root_sch = root / f"{pro.stem}.kicad_sch"
        if root_sch is None:
            return {}
        out = Path(root) / "hw" / "cache" / "netlist.net"
        out.parent.mkdir(parents=True, exist_ok=True)
        cache_key = out.with_suffix(".mtime")
        stamp = f"{root_sch.stat().st_mtime_ns}|{out.stat().st_mtime_ns if out.exists() else 0}"
        mapping = {}
        if out.exists() and cache_key.exists() and cache_key.read_text(encoding="utf-8") == stamp:
            text = out.read_text(encoding="utf-8", errors="replace")
        else:
            proc = run_hidden([KICAD_CLI, "sch", "export", "netlist", "--format", "kicadsexpr",
                               "-o", str(out), str(root_sch)],
                              capture_output=True, text=True, encoding="utf-8", errors="replace",
                              timeout=120)
            if not out.exists():
                return {}
            cache_key.write_text(stamp, encoding="utf-8")
            text = out.read_text(encoding="utf-8", errors="replace")
        nets = text[text.find("(nets"):]
        for part in _re.split(r"\(net\s+", nets)[1:]:
            name = _re.search(r'\(name "([^"]+)"\)', part)
            if not name:
                continue
            for ref, pin in _re.findall(r'\(ref "([^"]+)"\)\s*\(pin "([^"]+)"\)', part):
                mapping[f"{ref}.{pin}"] = name.group(1)
        return mapping

    def _board(self, root: Path) -> dict:
        """Board geometry for the canvas: live IPC when KiCad is open, else parse the file."""
        board_file = self._board_file(root)
        if not board_file:
            return {"ok": False, "error": "没有 .kicad_pcb"}
        source = "file"
        info = None
        try:
            from hwforge.pcb import model as board_model

            kicad, board = board_model.connect()
            info = board_model.snapshot(board)
            source = "ipc"
        except Exception:  # noqa: BLE001
            info = None
        if info is None:
            try:
                from hwforge.pcb import pcb_file

                info, _node, _text = pcb_file.read_board(board_file)
                source = "file"
            except Exception as exc:  # noqa: BLE001
                return {"ok": False, "error": f"解析板文件失败：{exc}"}
        pads = []
        for pad in info.pads:
            pads.append(
                {
                    "x": pad.get("x"), "y": pad.get("y"),
                    "w": pad.get("w") or pad.get("size") or 0.8,
                    "h": pad.get("h") or pad.get("size") or 0.8,
                    "shape": pad.get("shape") or "circle",
                    "side": pad.get("side") or "TH",
                    "angle": pad.get("angle") or 0,
                    "ref": pad.get("footprint") or "",
                    "number": pad.get("number") or "",
                    "net": pad.get("net") or "",
                }
            )
        zones = []
        for zone in info.zones:
            polygons = zone.get("polygons") or []
            if polygons:
                for polygon in polygons[:2]:
                    zones.append({"layer": polygon.get("layer"), "points": polygon.get("points")})
            elif zone.get("box"):
                (x0, y0), (x1, y1) = zone["box"][0], zone["box"][1]
                zones.append({"layer": (zone.get("layers") or ["F.Cu"])[0],
                              "points": [[x0, y0], [x1, y0], [x1, y1], [x0, y1]]})
        silk = []
        for footprint in info.footprints or []:
            for entry in footprint.get("silk") or []:
                silk.append({"layer": entry.get("layer"), "points": entry.get("points")})
        if not silk:
            # File mode has no footprint graphics; approximate the component body
            # with the bounding box of its pads so the canvas still shows packages.
            groups = {}
            for pad in info.pads:
                ref = pad.get("footprint") or ""
                if not ref:
                    continue
                groups.setdefault(ref, []).append(pad)
            for group in groups.values():
                xs = [p["x"] for p in group]
                ys = [p["y"] for p in group]
                side = "B" if all((p.get("side") or "TH") == "B" for p in group) else "F"
                x0, x1 = min(xs) - 0.4, max(xs) + 0.4
                y0, y1 = min(ys) - 0.4, max(ys) + 0.4
                silk.append({
                    "layer": f"{side}.SilkS",
                    "points": [[round(x0, 2), round(y0, 2)], [round(x1, 2), round(y0, 2)],
                               [round(x1, 2), round(y1, 2)], [round(x0, 2), round(y1, 2)],
                               [round(x0, 2), round(y0, 2)]],
                })
        return {
            "ok": True, "source": source, "file": board_file.name,
            "layers": _copper_layers(board_file),
            "bounds": list(info.bounds),
            "outline": info.outline or [],
            "silk": silk,
            "tracks": info.tracks,
            "pads": pads,
            "zones": zones,
        }

    def _board_file(self, root: Path) -> Path | None:
        boards = sorted(root.glob("*.kicad_pcb"))
        return boards[0] if boards else None

    def _run_drc(self, root: Path) -> dict:
        board = self._board_file(root)
        if not board:
            return {"ok": False, "error": "没有 .kicad_pcb"}
        report = root / "hw" / "backup" / f"drc-{time.strftime('%Y%m%d-%H%M%S')}.json"
        report.parent.mkdir(parents=True, exist_ok=True)
        proc = run_hidden(
            [KICAD_CLI, "pcb", "drc", "--format", "json", "-o", str(report), str(board)],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
        )
        if not report.exists():
            return {"ok": False, "error": (proc.stderr or "DRC 失败")[:400]}
        data = read_json(report, {}) or {}
        violations = data.get("violations") or []
        errors = [v for v in violations if v.get("severity") == "error"]
        return {
            "ok": True,
            "report": str(report),
            "violations": len(violations),
            "errors": len(errors),
            "items": [f"[{v.get('severity')}] {v.get('type')}: {v.get('description')}" for v in violations[:20]],
        }

    def _run_flow(self, root: Path) -> dict:
        target = root.parent / f"{root.name}-flow"
        proc = run_hidden(
            [sys.executable, "-m", "hwforge.flow", "run", "--root", str(root), "--copy", str(target), "--route-nets", "2"],
            cwd=str(PLUGIN_ROOT), capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=600,
        )
        tail = [line for line in (proc.stdout or "").splitlines() if line.strip()][-12:]
        return {"ok": proc.returncode == 0, "exit": proc.returncode, "tail": tail, "target": str(target)}



def _hwf_do_post(self) -> None:  # noqa: N802
    parsed = urlparse(self.path)
    path = parsed.path
    try:
        body = self._json_body()
    except Exception:  # noqa: BLE001
        body = {}
    try:
        with _lock:
            if path == "/api/select":
                root = Path((body or {}).get("root") or "")
                if not root.exists():
                    self._send(200, {"ok": False, "error": "目录不存在"})
                    return
                if not wslib.is_workspace(root):
                    wslib.create_workspace(root)
                set_root(root)
                self._send(200, {"ok": True, **build_scope_state(root)})
                return
            if path == "/api/init":
                root = Path((body or {}).get("root") or "")
                if not root.exists():
                    self._send(200, {"ok": False, "error": "目录不存在"})
                    return
                created = wslib.create_workspace(root) if not wslib.is_workspace(root) else None
                set_root(root)
                self._send(200, {"ok": True, "created": created, **build_scope_state(root)})
                return
            root = current_root()
            if not root:
                self._send(200, {"ok": False, "error": "未选择工程"})
                return
            if path == "/api/unit/save":
                self._save_unit(root, body or {})
                self._send(200, {"ok": True, **build_scope_state(root)})
                return
            if path == "/api/project-prefs":
                hw = read_json(hw_file(root), {}) or {}
                projectprefs.save(hw, (body or {}).get("items") or [])
                write_json(hw_file(root), hw)
                self._send(200, {"ok": True, **build_scope_state(root)})
                return
            if path == "/api/prefs/import":
                layout = read_json(layout_file(root), {}) or {}
                merged = preflib.merge(root, layout)
                layout["preferences"] = preflib.snapshot_for_prompt(merged)
                write_json(layout_file(root), layout)
                self._send(200, {"ok": True, "count": len(merged), **build_scope_state(root)})
                return
            if path == "/api/layout":
                layout = read_json(layout_file(root), {}) or {}
                old = json.loads(json.dumps(layout))
                guarded = []
                for key in ("regions", "guides", "scope"):
                    if key in (body or {}):
                        layout[key] = body[key]
                # 防止页面拿着空状态整份回写，把已有区域/指引清空
                if not (body or {}).get("force"):
                    for key in ("regions", "guides"):
                        if old.get(key) and not layout.get(key):
                            layout[key] = old[key]
                            guarded.append(key)
                if layout != old:
                    self._backup_layout(root, old)
                    write_json(layout_file(root), layout)
                payload = {"ok": True, **build_scope_state(root)}
                if guarded:
                    payload["guarded"] = guarded
                self._send(200, payload)
                return
            if path == "/api/prompt/save":
                try:
                    result = save_editor(root, body or {})
                except (ValueError, OSError) as exc:
                    result = {"ok": False, "error": str(exc)}
                self._send(200, result)
                return
            if path == "/api/prompt/task":
                scope = (body or {}).get("scope") or {}
                layout = read_json(layout_file(root), {}) or {}
                layout["scope"] = scope
                write_json(layout_file(root), layout)
                state = build_scope_state(root)
                hw = read_json(hw_file(root), {}) or {}
                hw["_units_detail"] = {u["id"]: u for u in state["units"]}
                hw["projectPreferences"] = projectprefs.load(hw)
                hw["boardPrefs"] = layout.get("boardPrefs") or []
                text = scopeprompt.build(scope, state["preferences"], state["regions"], state["guides"], hw)
                scopeprompt.save_draft(root, scope, text)
                task = scopeprompt.write_task(root, scope, text)
                self._send(200, {"ok": True, "task": task["id"], "target": scopeprompt.prompt_path(root, scope).name})
                return
            if path == "/api/board-prefs/save":
                items = (body or {}).get("items") or []
                layout = read_json(layout_file(root), {}) or {}
                old = json.loads(json.dumps(layout))
                layout["boardPrefs"] = items
                if layout != old:
                    self._backup_layout(root, old)
                    write_json(layout_file(root), layout)
                self._send(200, {"ok": True, "boardPreferences": items})
                return
            if path == "/api/units/apply":
                units = unitlib.apply(root, (body or {}).get("units") or None)
                self._send(200, {"ok": True, "units": units, **build_scope_state(root)})
                return
            if path == "/api/bind":
                session_id = (body or {}).get("sessionId") or ""
                hw = read_json(hw_file(root), {}) or {}
                binding = hw.get("binding") or {}
                binding.update({"sessionId": session_id, "status": "idle",
                                "heartbeatAt": time.strftime("%Y-%m-%dT%H:%M:%S")})
                hw["binding"] = binding
                write_json(hw_file(root), hw)
                self._send(200, {"ok": True, "binding": binding})
                return
            if path == "/api/agent/bind":
                session_id = (body or {}).get("sessionId") or ""
                if not session_id:
                    self._send(200, {"ok": False, "error": "请先选择一个会话"})
                    return
                soul_src = Path(__file__).resolve().parents[2] / "agents" / "hwf-agent.md"
                soul_dir = root / "hw" / "agents"
                soul_dir.mkdir(parents=True, exist_ok=True)
                soul = soul_dir / "hwf-agent.md"
                if soul_src.exists():
                    soul.write_text(soul_src.read_text(encoding="utf-8"), encoding="utf-8")
                hw = read_json(hw_file(root), {}) or {}
                binding = hw.get("binding") or {}
                binding.update({"sessionId": session_id, "status": "idle",
                                "heartbeatAt": time.strftime("%Y-%m-%dT%H:%M:%S")})
                hw["binding"] = binding
                write_json(hw_file(root), hw)
                self._send(200, {"ok": True, "soul": str(soul), "sessionId": session_id})
                return
            if path == "/api/agent/create":
                soul_src = Path(__file__).resolve().parents[2] / "agents" / "hwf-agent.md"
                soul_dir = root / "hw" / "agents"
                soul_dir.mkdir(parents=True, exist_ok=True)
                soul = soul_dir / "hwf-agent.md"
                if soul_src.exists():
                    soul.write_text(soul_src.read_text(encoding="utf-8"), encoding="utf-8")
                self._send(200, {"ok": True, "soul": str(soul)})
                return
            if path == "/api/change/start":
                self._send(200, self._change_start(root, body or {}))
                return
            if path == "/api/change/confirm":
                self._send(200, self._change_finish(root, (body or {}).get("id"), True))
                return
            if path == "/api/change/discard":
                self._send(200, self._change_finish(root, (body or {}).get("id"), False))
                return
            if path == "/api/eda/open":
                self._send(200, self._open_eda(root))
                return
            self._send(200, {"ok": False, "error": f"未知接口 {path}"})
    except Exception as exc:  # noqa: BLE001
        self._send(200, {"ok": False, "error": f"{type(exc).__name__}: {exc}"})


Handler.do_POST = _hwf_do_post

def main(argv: list[str] | None = None) -> int:
    argv = argv or sys.argv[1:]
    port = 8766
    for index, item in enumerate(argv):
        if item == "--port" and index + 1 < len(argv):
            port = int(argv[index + 1])
    server = ThreadingHTTPServer((os.environ.get("HWF_STUDIO_HOST", "127.0.0.1"), port), Handler)
    print(f"HWF Studio: http://127.0.0.1:{port}/  (root={current_root()})")
    server.serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
