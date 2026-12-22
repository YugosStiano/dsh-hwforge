"""HWF 原理图伴生窗（M2）。

KiCad 10 没有原理图插件 API，所以这是独立 wx 窗口：
左：单元列表 + 工作区树；中：关键信号 / 环路 / 电源脚 / 网络 四个页签；右：单元上下文 + 提示词 + 动作。

关键数据模型（与智能体/提示词一致）：
- 关键信号：一个网络 + 有序节点路径（如 U2.8 → L1.1）+ 处理策略 + 约束
- 环路：一条闭合/近似闭合的**逐节点路径**（如 输入电容正 → 上管D → 上管S → 电感1 → 电感2 → 输出电容正 → 输出电容负 → 输入电容负）+ 处理策略
- 电源脚：某器件的电源引脚 + 网络 + 处理策略

节点路径由「勾选节点 → 加入路径」逐个累积，顺序可上下调整；处理策略是可选常用项 + 自由输入。
窗口只读写工程目录（hw/units/*/unit.json、hw/tasks/*.json），从不直接改 KiCad 正在编辑的内存。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

try:  # the plugin venv has no wx; KiCad ships one under its own site-packages
    import wx
except ModuleNotFoundError:  # pragma: no cover - depends on the interpreter
    _base = getattr(sys, "base_prefix", None) or os.path.dirname(os.path.dirname(sys.executable))
    _candidate = os.path.abspath(os.path.join(_base, "Lib", "site-packages"))
    if os.path.isdir(_candidate) and _candidate not in sys.path:
        sys.path.append(_candidate)
    import wx

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from hwforge import nets as netlib  # noqa: E402
from hwforge import presets as presetlib  # noqa: E402
from hwforge import sch as schlib  # noqa: E402
from hwforge.paths import node_net_map, node_ref, validate_path  # noqa: E402

KINDA = {
    "criticalSignals": ("关键信号", ["序号", "网络", "节点路径", "处理策略", "校验"]),
    "loops": ("环路", ["序号", "名称", "节点路径", "处理策略", "校验"]),
    "powerPins": ("电源脚", ["位号", "引脚", "网络", "处理策略"]),
}
KIND_ORDER = ["criticalSignals", "loops", "powerPins"]


def now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S")


def read_json(path: Path, default=None):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return default


def write_json(path: Path, value) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def pad_label(pad: dict) -> str:
    """Human label for one pad: `C1.1 [GND]` plus the pin name when it is meaningful."""
    ref = pad.get("ref", "?")
    pin = pad.get("pin", "?")
    name = (pad.get("pinfunction") or "").strip()
    net = pad.get("net", "")
    suffix = f" {name}" if name and name not in ("~", "-") else ""
    return f"{ref}.{pin}{suffix}  [{net}]"


def node_of(pad_label_text: str) -> str:
    """`C1.1  +  [GND]` -> `C1.1` (the node identity stored in unit.json)."""
    return pad_label_text.split()[0] if pad_label_text else ""


class Project:
    """工程目录的只读写层。"""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.hw = read_json(root / "hw" / "hw.json", {}) or {}

    @property
    def name(self) -> str:
        return self.hw.get("name") or self.root.name

    def unit_dirs(self) -> list[Path]:
        base = self.root / "hw" / "units"
        return sorted([p for p in base.iterdir() if p.is_dir()]) if base.exists() else []

    def unit_dir(self, unit_id: str) -> Path | None:
        for d in self.unit_dirs():
            if d.name == unit_id or d.name.startswith(f"{unit_id}_"):
                return d
        return None

    def _unit_mtime(self, unit_id: str) -> float | None:
        d = self.unit_dir(unit_id)
        if not d:
            return None
        try:
            return (d / "unit.json").stat().st_mtime
        except OSError:
            return None

    def unit(self, unit_id: str) -> dict:
        d = self.unit_dir(unit_id)
        if not d:
            return {}
        self._mtimes[unit_id] = self._unit_mtime(unit_id)
        return read_json(d / "unit.json", {})

    def save_unit(self, unit_id: str, unit: dict) -> bool:
        """Write the unit; refuse when the file changed outside this window."""
        d = self.unit_dir(unit_id)
        if not d:
            return False
        current = self._unit_mtime(unit_id)
        known = self._mtimes.get(unit_id)
        if known is not None and current is not None and current > known + 0.001:
            # Someone else (cleanup script, agent, another window) wrote this unit.
            self._mtimes[unit_id] = current
            return False
        history = unit.get("history") or []
        history.append({"at": now(), "by": "hwf-sch", "summary": "companion save"})
        unit["history"] = history[-20:]
        write_json(d / "unit.json", unit)
        self._mtimes[unit_id] = self._unit_mtime(unit_id)
        return True

    def sheet(self, unit_id: str) -> Path | None:
        """Resolve the unit's schematic file (attached projects keep sheets at the root)."""
        unit = self.unit(unit_id)
        for key in ("sheet", "sheetPath"):
            rel = (unit.get(key) or "").strip()
            if not rel:
                continue
            rel = rel.lstrip("/")
            for candidate in (self.root / rel, self.root / f"{rel}.kicad_sch"):
                if candidate.is_file():
                    return candidate
            stem = rel.rsplit("/", 1)[-1]
            candidate = self.root / "units" / f"{stem}.kicad_sch"
            if candidate.is_file():
                return candidate
        candidate = self.root / "units" / f"{unit_id}.kicad_sch"
        return candidate if candidate.is_file() else None

    def create_task(self, kind: str, unit_id: str, instruction: str, guard: dict) -> str:
        task_id = f"req-{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"
        write_json(
            self.root / "hw" / "tasks" / f"{task_id}.json",
            {
                "schema": "hwforge/task@1",
                "id": task_id,
                "type": kind,
                "unitId": unit_id,
                "requestedBy": "kicad-sch",
                "state": "pending",
                "instruction": instruction,
                "guard": guard,
                "createdAt": now(),
            },
        )
        return task_id


# --------------------------------------------------------------------------- dialogs
class NodePathDialog(wx.Dialog):
    """逐节点搭建路径（关键信号 / 环路），并填写处理策略。"""

    def __init__(
        self,
        parent,
        title: str,
        pads: list[dict],
        kind: str,
        initial: dict | None = None,
        name_label: str = "网络",
        name_choices: list[str] | None = None,
    ) -> None:
        super().__init__(parent, title=title, size=(880, 600))
        self.kind = kind
        self.pads = pads
        self.net_of = node_net_map(pads)
        self.validation: dict = {"nets": [], "closed": False, "issues": []}
        initial = initial or {}
        self._initial_nodes = list(initial.get("nodes") or [])

        panel = wx.Panel(self)
        root = wx.BoxSizer(wx.VERTICAL)

        top = wx.BoxSizer(wx.HORIZONTAL)
        top.Add(wx.StaticText(panel, label=name_label), 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 6)
        self.name_box = wx.ComboBox(panel, value=str(initial.get("net") or initial.get("name") or ""),
                                    choices=name_choices or [], style=wx.CB_DROPDOWN, size=(320, -1))
        top.Add(self.name_box, 1)
        root.Add(top, 0, wx.EXPAND | wx.ALL, 8)

        middle = wx.BoxSizer(wx.HORIZONTAL)

        left = wx.BoxSizer(wx.VERTICAL)
        left.Add(wx.StaticText(panel, label="本页可用节点（勾选后可一次加入）"), 0, wx.BOTTOM, 4)
        self.search = wx.SearchCtrl(panel, size=(360, -1), style=wx.TE_PROCESS_ENTER)
        self.search.SetDescriptiveText("搜索节点：位号 / 引脚 / 网络")
        self.search.ShowCancelButton(True)
        self.search.Bind(wx.EVT_TEXT, lambda event: self.apply_filter(event.GetString()))
        self.search.Bind(wx.EVT_SEARCHCTRL_CANCEL_BTN, self.clear_filter)
        left.Add(self.search, 0, wx.EXPAND | wx.BOTTOM, 4)
        self.available = wx.CheckListBox(panel, size=(360, 310))
        labels = [pad_label(p) for p in pads]
        self.all_labels = labels
        self.available.Set(labels)
        left.Add(self.available, 1, wx.EXPAND)
        middle.Add(left, 1, wx.EXPAND | wx.RIGHT, 6)

        buttons = wx.BoxSizer(wx.VERTICAL)
        b_add = wx.Button(panel, label="加入路径 →")
        b_del = wx.Button(panel, label="← 移除")
        b_up = wx.Button(panel, label="上移")
        b_down = wx.Button(panel, label="下移")
        b_add.Bind(wx.EVT_BUTTON, self.on_add)
        b_del.Bind(wx.EVT_BUTTON, self.on_remove)
        b_up.Bind(wx.EVT_BUTTON, self.on_up)
        b_down.Bind(wx.EVT_BUTTON, self.on_down)
        for button in (b_add, b_del, b_up, b_down):
            buttons.Add(button, 0, wx.BOTTOM, 6)
        middle.Add(buttons, 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 6)

        right = wx.BoxSizer(wx.VERTICAL)
        right.Add(wx.StaticText(panel, label="路径（按顺序）"), 0, wx.BOTTOM, 4)
        self.path = wx.ListBox(panel, size=(360, 280))
        right.Add(self.path, 1, wx.EXPAND)
        self.preview = wx.StaticText(panel, label="", size=(360, 54), style=wx.ST_NO_AUTORESIZE)
        right.Add(self.preview, 0, wx.EXPAND | wx.TOP, 4)
        self.check = wx.StaticText(panel, label="", size=(360, 54), style=wx.ST_NO_AUTORESIZE)
        right.Add(self.check, 0, wx.EXPAND | wx.TOP, 4)
        middle.Add(right, 1, wx.EXPAND)

        root.Add(middle, 1, wx.EXPAND | wx.LEFT | wx.RIGHT, 8)

        bottom = wx.BoxSizer(wx.HORIZONTAL)
        bottom.Add(wx.StaticText(panel, label="处理策略"), 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 6)
        self.treatment = wx.ComboBox(
            panel,
            value=str(initial.get("treatment") or ""),
            choices=presetlib.KIND_PRESETS.get(kind, []),
            style=wx.CB_DROPDOWN,
        )
        bottom.Add(self.treatment, 1)
        root.Add(bottom, 0, wx.EXPAND | wx.ALL, 8)
        root.Add(
            wx.StaticText(panel, label="提示：下拉里是常用策略；也可以直接输入自定义策略，会原样写进提示词。"),
            0,
            wx.LEFT | wx.BOTTOM,
            8,
        )
        panel.SetSizer(root)

        # The OK/Cancel buttons belong to the dialog, not to the content panel, so this
        # sizer must live on the dialog itself.
        outer = wx.BoxSizer(wx.VERTICAL)
        outer.Add(panel, 1, wx.EXPAND)
        outer.Add(self.CreateSeparatedButtonSizer(wx.OK | wx.CANCEL), 0, wx.EXPAND | wx.ALL, 8)
        self.SetSizer(outer)

        for node in self._initial_nodes:
            self.path.Append(node)
        self.on_path_changed(None)

    # ---- path editing
    def apply_filter(self, text: str) -> None:
        """Filter the candidate list by 位号/引脚/网络 while keeping existing ticks."""
        checked = set(self.available.GetCheckedStrings())
        needle = (text or "").strip().lower()
        shown = [label for label in self.all_labels if not needle or needle in label.lower()]
        self.available.Set(shown)
        for index, label in enumerate(shown):
            if label in checked:
                self.available.Check(index, True)

    def clear_filter(self, _evt=None) -> None:
        self.search.SetValue("")
        self.apply_filter("")

    def on_add(self, _evt) -> None:
        checked = [i for i in range(self.available.GetCount()) if self.available.IsChecked(i)]
        for index in checked:
            node = node_of(self.available.GetString(index))
            self.path.Append(node)
            self.available.Check(index, False)
        self.on_path_changed(None)

    def on_remove(self, _evt) -> None:
        sel = self.path.GetSelection()
        if sel >= 0:
            self.path.Delete(sel)
            self.on_path_changed(None)

    def on_up(self, _evt) -> None:
        sel = self.path.GetSelection()
        if sel > 0:
            items = list(self.path.GetStrings())
            items[sel - 1], items[sel] = items[sel], items[sel - 1]
            self.path.Set(items)
            self.path.SetSelection(sel - 1)
            self.on_path_changed(None)

    def on_down(self, _evt) -> None:
        sel = self.path.GetSelection()
        items = list(self.path.GetStrings())
        if 0 <= sel < len(items) - 1:
            items[sel + 1], items[sel] = items[sel], items[sel + 1]
            self.path.Set(items)
            self.path.SetSelection(sel + 1)
            self.on_path_changed(None)

    def on_path_changed(self, _evt) -> None:
        nodes = list(self.path.GetStrings())
        self.validation = validate_path(nodes, self.net_of)
        nets = self.validation["nets"]
        if nodes:
            self.preview.SetLabel(" → ".join(f"{node}[{net}]" for node, net in zip(nodes, nets)))
        else:
            self.preview.SetLabel("（还没有节点：在左侧勾选后点「加入路径」）")

        if not nodes:
            self.check.SetLabel("")
            return
        if self.kind == "loops" and self.validation["closed"]:
            self.check.SetForegroundColour(wx.Colour(0, 110, 40))
            self.check.SetLabel(f"✓ 环路闭合（首尾都在 {nets[0]}）")
        elif self.validation["issues"]:
            self.check.SetForegroundColour(wx.Colour(170, 40, 40))
            self.check.SetLabel("⚠ " + "；".join(self.validation["issues"][:3]))
        else:
            self.check.SetForegroundColour(wx.Colour(60, 60, 60))
            self.check.SetLabel("路径连续，无跨网跳变" if self.kind != "loops" else "路径连续；环路首尾建议同网闭合")

    # ---- result
    def nodes(self) -> list[str]:
        return list(self.path.GetStrings())

    def value(self) -> dict:
        nodes = self.nodes()
        name = self.name_box.GetValue().strip()
        treatment = self.treatment.GetValue().strip()
        validation = validate_path(nodes, self.net_of)
        common = {
            "nodes": nodes,
            "path": " → ".join(nodes),
            "treatment": treatment,
            "netPath": validation["nets"],
            "closed": validation["closed"],
            "issues": validation["issues"],
        }
        if self.kind == "loops":
            return {"name": name or "未命名环路", "id": f"lp-{uuid.uuid4().hex[:6]}", **common}
        return {"net": name, "id": f"cs-{(name or uuid.uuid4().hex[:6]).lower().replace('/', '-')}", **common}


class PowerPinDialog(wx.Dialog):
    """电源脚：选一个引脚，填处理策略。"""

    def __init__(self, parent, pads: list[dict], initial: dict | None = None) -> None:
        super().__init__(parent, title="电源脚", size=(620, 260))
        self.pads = pads
        initial = initial or {}
        panel = wx.Panel(self)
        root = wx.BoxSizer(wx.VERTICAL)

        row = wx.BoxSizer(wx.HORIZONTAL)
        row.Add(wx.StaticText(panel, label="引脚"), 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 6)
        self.pin_box = wx.ComboBox(panel, choices=[pad_label(p) for p in pads], style=wx.CB_DROPDOWN)
        row.Add(self.pin_box, 1)
        root.Add(row, 0, wx.EXPAND | wx.ALL, 10)

        current = initial.get("ref")
        if current:
            for index, pad in enumerate(pads):
                if pad.get("ref") == current and str(pad.get("pin")) == str(initial.get("pin")):
                    self.pin_box.SetSelection(index)
                    break
        elif pads:
            self.pin_box.SetSelection(0)

        row2 = wx.BoxSizer(wx.HORIZONTAL)
        row2.Add(wx.StaticText(panel, label="处理策略"), 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 6)
        self.treatment = wx.ComboBox(
            panel, value=str(initial.get("handling") or ""), choices=presetlib.POWER_PRESETS, style=wx.CB_DROPDOWN
        )
        row2.Add(self.treatment, 1)
        root.Add(row2, 0, wx.EXPAND | wx.LEFT | wx.RIGHT, 10)
        panel.SetSizer(root)

        outer = wx.BoxSizer(wx.VERTICAL)
        outer.Add(panel, 1, wx.EXPAND)
        outer.Add(self.CreateSeparatedButtonSizer(wx.OK | wx.CANCEL), 0, wx.EXPAND | wx.ALL, 10)
        self.SetSizer(outer)

    def value(self) -> dict | None:
        index = self.pin_box.GetSelection()
        if index < 0:
            return None
        pad = self.pads[index]
        return {
            "ref": pad.get("ref"),
            "pin": pad.get("pin"),
            "pinName": pad.get("pinfunction") or pad.get("pinName") or "",
            "net": pad.get("net") or "",
            "handling": self.treatment.GetValue().strip(),
        }


# ---------------------------------------------------------------------------- prompt
def render_unit_prompt(unit: dict, project: dict, version: int) -> str:
    def bullets(lines):
        return "\n".join(f"- {line}" for line in lines if line)

    signals = [
        f"`{s.get('net', '?')}`：{s.get('path') or ' → '.join(s.get('nodes') or [])}；处理：{s.get('treatment') or '（未填）'}"
        for s in unit.get("criticalSignals") or []
    ]
    loops = []
    for loop in unit.get("loops") or []:
        path = loop.get("path") or " → ".join(loop.get("nodes") or [])
        closed = loop.get("closed")
        net_path = loop.get("netPath") or []
        marker = f"（闭环：{net_path[0]}）" if closed and net_path else ""
        loops.append(f"{loop.get('name') or loop.get('id')}：{path}{marker}；处理：{loop.get('treatment') or '（未填）'}")
    pins = [
        f"{p.get('ref')}.{p.get('pin')} → {p.get('net')}：{p.get('handling') or '（未填）'}"
        for p in unit.get("powerPins") or []
    ]
    return "\n".join(
        [
            f"# {unit.get('id')} {unit.get('title', '')} 提示词 v{version}",
            "",
            "## 边界",
            bullets([f"本单元只改 {unit.get('sheetPath', '/')} 对应的 sheet；不动其它 sheet；不改已有位号。"]),
            "",
            "## 关键器件",
            bullets([
                f"{p.get('ref')} {p.get('value', '')} — {p.get('role', '')}" for p in unit.get("keyParts") or []
            ]) or "- （待补）",
            "",
            "## 关键信号",
            bullets(signals) or "- （待补）",
            "",
            "## 环路",
            bullets(loops) or "- （待补）",
            "",
            "## 电源",
            bullets(pins) or "- （待补）",
            "",
            "## 网络清单",
            "\n".join(f"- {n}" for n in unit.get("nets") or []) or "- （待补）",
            "",
            "## 布局约束",
            bullets([unit.get("layoutNotes") or "输入电容紧贴电源脚；功率环路最小；连接器靠板边。"]),
            "",
            "## 布线约束",
            bullets([unit.get("routeNotes") or "电源按电流定线宽；关键信号短直；开关节点远离 FB。"]),
            "",
            "## 验收",
            "- ERC 0 error；网络命名清晰。",
            "- 环路面积/路径按上文实现；改动可用一次撤销回退。",
            "",
        ]
    )


# ----------------------------------------------------------------------------- frame
class Frame(wx.Frame):
    def __init__(self, root: Path) -> None:
        super().__init__(None, title="HWF 原理图伴生窗", size=(900, 620))
        scale = self.GetContentScaleFactor() or 1.0
        area = wx.Display(0).GetClientArea()
        width = min(1240, max(900, int(area.width / scale) - 40))
        height = min(820, max(560, int(area.height / scale) - 40))
        self.SetSize(width, height)

        self.project = Project(root)
        self.unit_id: str | None = None
        self.unit: dict = {}
        self.discovered: dict = {}
        self.cli = self._find_cli()

        self._closing = False
        self.Bind(wx.EVT_CLOSE, self.on_close)
        self._build()
        self.reload_units()
        self._watch_sig = 0
        self.timer = wx.Timer(self)
        self.Bind(wx.EVT_TIMER, lambda _e: self.on_watch(), self.timer)
        self.timer.Start(2000)
        self.stamp_watch()
        tab = os.environ.get("HWF_TAB")
        if tab and tab.isdigit():
            self.book.SetSelection(min(int(tab), self.book.GetPageCount() - 1))
        self.SetPosition((int(area.x / scale) + 20, int(area.y / scale) + 20))
        self.Show()

    def _build(self) -> None:
        panel = wx.Panel(self)
        main = wx.BoxSizer(wx.HORIZONTAL)

        left = wx.BoxSizer(wx.VERTICAL)
        left.Add(wx.StaticText(panel, label="单元"), 0, wx.ALL, 4)
        pref_row = wx.BoxSizer(wx.HORIZONTAL)
        b_project_prefs = wx.Button(panel, label="工程偏好…")
        b_project_prefs.Bind(wx.EVT_BUTTON, lambda _e: self.open_project_prefs())
        pref_row.Add(b_project_prefs, 1)
        left.Add(pref_row, 0, wx.EXPAND | wx.ALL, 4)

        self.project._mtimes = getattr(self.project, "_mtimes", {})
        self.unit_list = wx.ListBox(panel, size=(240, 200))
        self.unit_list.Bind(wx.EVT_LISTBOX, self.on_unit)
        left.Add(self.unit_list, 0, wx.EXPAND | wx.LEFT | wx.RIGHT, 4)

        left.Add(wx.StaticText(panel, label="工作区"), 0, wx.ALL, 4)
        self.tree = wx.TreeCtrl(panel, size=(240, 300))
        left.Add(self.tree, 1, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, 4)

        row = wx.BoxSizer(wx.HORIZONTAL)
        b_open = wx.Button(panel, label="打开目录")
        b_sch = wx.Button(panel, label="eeschema")
        b_refresh = wx.Button(panel, label="刷新")
        b_open.Bind(wx.EVT_BUTTON, lambda _e: self.open_dir(self.project.root))
        b_sch.Bind(wx.EVT_BUTTON, lambda _e: self.open_in_eeschema())
        b_refresh.Bind(wx.EVT_BUTTON, lambda _e: (self.reload_units(), self.refresh_tree()))
        row.Add(b_open, 1, wx.RIGHT, 4)
        row.Add(b_sch, 1, wx.RIGHT, 4)
        row.Add(b_refresh, 1)
        left.Add(row, 0, wx.EXPAND | wx.ALL, 4)

        self.book = wx.Notebook(panel)
        self.tables: dict[str, wx.ListCtrl] = {}
        for key, (title, columns) in KINDA.items():
            page = wx.Panel(self.book)
            ctrl = wx.ListCtrl(page, style=wx.LC_REPORT | wx.LC_SINGLE_SEL)
            widths = [40, 110, 250, 170, 80]
            for index, col in enumerate(columns):
                ctrl.InsertColumn(index, col, width=widths[index] if index < len(widths) else 100)
            ctrl.Bind(wx.EVT_LIST_ITEM_ACTIVATED, lambda _e, k=key: self.on_edit_row(k))
            sizer = wx.BoxSizer(wx.VERTICAL)
            sizer.Add(ctrl, 1, wx.EXPAND)
            page.SetSizer(sizer)
            self.book.AddPage(page, title)
            self.tables[key] = ctrl

        net_page = wx.Panel(self.book)
        self.net_table = wx.ListCtrl(net_page, style=wx.LC_REPORT | wx.LC_SINGLE_SEL)
        for index, (col, width_) in enumerate((("网络", 250), ("类别", 80), ("焊盘", 460))):
            self.net_table.InsertColumn(index, col, width=width_)
        net_sizer = wx.BoxSizer(wx.VERTICAL)
        net_sizer.Add(self.net_table, 1, wx.EXPAND)
        net_page.SetSizer(net_sizer)
        self.book.AddPage(net_page, "网络")
        self.book.Bind(wx.EVT_NOTEBOOK_PAGE_CHANGED, lambda _e: self.refresh_actions())

        actions = wx.BoxSizer(wx.HORIZONTAL)
        self.action_buttons = []
        for label, handler in (
            ("新建/添加", self.on_new_object),
            ("编辑", lambda _e: self.on_edit_row(self.current_key())),
            ("删除", lambda _e: self.on_delete_row()),
            ("上移", lambda _e: self.on_move(-1)),
            ("下移", lambda _e: self.on_move(1)),
        ):
            b = wx.Button(panel, label=label)
            b.Bind(wx.EVT_BUTTON, handler)
            actions.Add(b, 1, wx.RIGHT, 4)
            self.action_buttons.append(b)

        center = wx.BoxSizer(wx.VERTICAL)
        center.Add(self.book, 1, wx.EXPAND | wx.ALL, 4)
        center.Add(actions, 0, wx.LEFT | wx.RIGHT | wx.BOTTOM, 4)

        right = wx.BoxSizer(wx.VERTICAL)
        right.Add(wx.StaticText(panel, label="单元上下文"), 0, wx.ALL, 4)
        self.context = wx.TextCtrl(panel, size=(330, 150), style=wx.TE_MULTILINE | wx.TE_READONLY)
        right.Add(self.context, 0, wx.EXPAND | wx.LEFT | wx.RIGHT, 4)

        right.Add(wx.StaticText(panel, label="提示词预览"), 0, wx.ALL, 4)
        self.prompt = wx.TextCtrl(panel, size=(330, 320), style=wx.TE_MULTILINE | wx.TE_READONLY)
        right.Add(self.prompt, 1, wx.EXPAND | wx.LEFT | wx.RIGHT, 4)

        rrow = wx.BoxSizer(wx.HORIZONTAL)
        b_prompt = wx.Button(panel, label="生成/更新提示词")
        b_write = wx.Button(panel, label="写回注释")
        b_prompt.Bind(wx.EVT_BUTTON, self.on_build_prompt)
        b_write.Bind(wx.EVT_BUTTON, self.on_write_notes)
        rrow.Add(b_prompt, 1, wx.RIGHT, 4)
        rrow.Add(b_write, 1)
        right.Add(rrow, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.TOP, 4)

        rrow2 = wx.BoxSizer(wx.HORIZONTAL)
        b_agent = wx.Button(panel, label="让智能体改本页")
        b_reload = wx.Button(panel, label="重载提示")
        b_agent.Bind(wx.EVT_BUTTON, self.on_ask_agent)
        b_reload.Bind(wx.EVT_BUTTON, self.on_reload_hint)
        rrow2.Add(b_agent, 1, wx.RIGHT, 4)
        rrow2.Add(b_reload, 1)
        right.Add(rrow2, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, 4)

        main.Add(left, 0, wx.EXPAND)
        main.Add(center, 1, wx.EXPAND)
        main.Add(right, 0, wx.EXPAND)
        panel.SetSizer(main)

        self.CreateStatusBar(2)
        self.SetStatusWidths([-2, -3])

    def _find_cli(self) -> str | None:
        for candidate in (
            r"D:\Program Files\KiCad\10.0\bin\kicad-cli.exe",
            r"C:\Program Files\KiCad\10.0\bin\kicad-cli.exe",
        ):
            if Path(candidate).exists():
                return candidate
        return None

    # ----------------------------------------------------------------- data
    def reload_units(self, keep: str | None = None) -> None:
        self.unit_list.Clear()
        self.project.hw = read_json(self.project.root / "hw" / "hw.json", {}) or {}
        ids: list[str] = []
        for unit in self.project.hw.get("units") or []:
            ids.append(unit.get("id"))
            self.unit_list.Append(f"{unit.get('id')} {unit.get('title', '')}")
        if self.unit_list.GetCount():
            index = ids.index(keep) if keep in ids else 0
            self.unit_list.SetSelection(index)
            self.on_unit(None)
        self.refresh_tree()

    # --------------------------------------------------- external change watch
    def watch_signature(self) -> int:
        """mtime 指纹：unit.json / hw.json / 任务信箱，任何一处被外部改写都要刷新。"""
        root = self.project.root
        latest = 0
        paths = list((root / "hw" / "units").glob("*/unit.json"))
        paths.append(root / "hw" / "hw.json")
        paths.extend((root / "hw" / "tasks").glob("*.json"))
        for path in paths:
            try:
                latest = max(latest, path.stat().st_mtime_ns)
            except OSError:
                continue
        return latest

    def stamp_watch(self) -> None:
        self._watch_sig = self.watch_signature()

    def on_watch(self) -> None:
        """DSH 写完单元标注/记忆后自动刷新，不用用户关窗重开。"""
        focus = wx.Window.FindFocus()
        if isinstance(focus, wx.TextCtrl):
            return  # 用户正在输入，别打断
        sig = self.watch_signature()
        if sig == getattr(self, "_watch_sig", None):
            return
        self._watch_sig = sig
        keep = self.unit_id
        self.reload_units(keep)
        self.SetStatusText("检测到外部改动（DSH/标注），已自动刷新", 0)

    def refresh_tree(self) -> None:
        self.tree.DeleteAllItems()
        root = self.tree.AddRoot(self.project.name)
        hw_dir = self.project.root / "hw"
        for sub in ("memory", "units", "pcb", "tasks", "events"):
            path = hw_dir / sub
            if not path.exists():
                continue
            count = len(list(path.glob("*")))
            node = self.tree.AppendItem(root, f"{sub}  ({count})")
            for child in list(path.glob("*"))[:8]:
                self.tree.AppendItem(node, child.name)
        self.tree.Expand(root)
        self.SetStatusText(f"工程：{self.project.root}", 0)

    def open_project_prefs(self) -> None:
        """Project-wide preferences (library, process, electrical rules...)."""
        from hwforge import projectprefs

        root = Path(self.project.root)
        hw_file = root / "hw" / "hw.json"
        try:
            hw = json.loads(hw_file.read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001
            wx.MessageBox(f"读取 hw.json 失败：{exc}", "HWF")
            return
        dialog = ProjectPrefsDialog(self, projectprefs.load(hw))
        if dialog.ShowModal() == wx.ID_OK:
            items = dialog.items()
            dialog.Destroy()
            projectprefs.save(hw, items)
            hw_file.write_text(json.dumps(hw, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            self.SetStatusText(f"已保存 {len(items)} 条工程偏好", 1)
        else:
            dialog.Destroy()

    def on_unit(self, _evt) -> None:
        sel = self.unit_list.GetSelection()
        units = self.project.hw.get("units") or []
        if sel < 0 or sel >= len(units):
            return
        self.unit_id = units[sel]["id"]
        self.unit = self.project.unit(self.unit_id)
        self.discovered = {}
        self.refresh_tables()
        self.net_table.DeleteAllItems()
        self.refresh_context()
        self.on_build_prompt(None, quiet=True)
        self.start_discovery(self.unit_id)

    def current_key(self) -> str | None:
        index = self.book.GetSelection()
        return KIND_ORDER[index] if 0 <= index < len(KIND_ORDER) else None

    def refresh_actions(self) -> None:
        key = self.current_key()
        editable = key is not None
        for button in self.action_buttons:
            button.Enable(editable)
        if not editable:
            self.SetStatusText("网络页签是只读的；切到关键信号/环路/电源脚再编辑", 1)

    def refresh_tables(self) -> None:
        for key, ctrl in self.tables.items():
            ctrl.DeleteAllItems()
            for index, row in enumerate(self.unit.get(key) or []):
                if key == "criticalSignals":
                    values = [
                        str(index + 1), row.get("net", ""), row.get("path") or " → ".join(row.get("nodes") or []),
                        row.get("treatment", ""), self.validity_text(row),
                    ]
                elif key == "loops":
                    values = [
                        str(index + 1), row.get("name", ""), row.get("path") or " → ".join(row.get("nodes") or []),
                        row.get("treatment", ""), self.validity_text(row),
                    ]
                else:
                    values = [row.get("ref", ""), row.get("pin", ""), row.get("net", "") or "", row.get("handling", "")]
                ctrl.InsertItem(index, values[0])
                for col, value in enumerate(values[1:], start=1):
                    ctrl.SetItem(index, col, str(value))
        self.refresh_actions()

    @staticmethod
    def validity_text(item: dict) -> str:
        if item.get("closed"):
            return "✓ 闭合"
        issues = item.get("issues") or []
        if issues:
            return f"⚠ {len(issues)} 处"
        return "—"

    def refresh_context(self) -> None:
        unit = self.unit
        parts = "\n".join(f"{p.get('ref')} {p.get('value', '')} {p.get('role', '')}" for p in unit.get("keyParts") or [])
        self.context.SetValue(
            "\n".join(
                [
                    f"{unit.get('id')} {unit.get('title', '')}",
                    f"状态：{unit.get('status', '?')}   提示词 v{(unit.get('prompt') or {}).get('version', 0)}",
                    f"标注：信号 {len(unit.get('criticalSignals') or [])} / 环路 {len(unit.get('loops') or [])} / 电源脚 {len(unit.get('powerPins') or [])}",
                    "",
                    f"网络 {len(unit.get('nets') or [])} 个",
                    parts or "（未登记关键器件）",
                ]
            )
        )

    # ------------------------------------------------------------- discovery
    def start_discovery(self, unit_id: str) -> None:
        if not self.cli:
            self.SetStatusText("未找到 kicad-cli，无法识别网络", 1)
            return
        self.SetStatusText("正在识别网络…", 1)

        def worker() -> None:
            try:
                wx.CallAfter(self.apply_discovery, unit_id, self.discover_sync(unit_id), None)
            except Exception as exc:  # noqa: BLE001
                wx.CallAfter(self.apply_discovery, unit_id, None, exc)

        threading.Thread(target=worker, daemon=True).start()

    def discover_sync(self, unit_id: str) -> dict:
        sheet = self.project.sheet(unit_id)
        if not sheet:
            raise RuntimeError(f"找不到 {unit_id} 的原理图文件")
        return netlib.discover(self.cli, sheet, self.project.root / "hw" / "backup")

    def on_close(self, event) -> None:
        """关窗先把标志立起来：后台线程的回调不能再碰已销毁的控件。"""
        self._closing = True
        try:
            self.timer.Stop()
        except Exception:  # noqa: BLE001
            pass
        event.Skip()

    def alive(self) -> bool:
        if getattr(self, "_closing", False):
            return False
        try:
            return bool(self) and self.GetHandle() is not None
        except Exception:  # noqa: BLE001
            return False

    def apply_discovery(self, unit_id: str, data: dict | None, error: Exception | None) -> None:
        if getattr(self, "_closing", False):
            return
        if unit_id != self.unit_id:
            return
        if error is not None:
            self.SetStatusText(f"网络识别失败：{error}", 1)
            return
        if not data or not data.get("ok"):
            self.SetStatusText(f"网络识别失败：{(data or {}).get('stderr', '')[:120]}", 1)
            return
        self.discovered = data
        nets = data.get("nets") or {}
        self.unit["nets"] = sorted(nets)
        if not self.unit.get("powerPins"):
            self.unit["powerPins"] = [
                {**pin, "handling": ""}
                for pin in (data.get("powerPins") or [])
                if not str(pin.get("ref", "")).startswith("#")
            ]
        self.persist()
        self.refresh_nets(nets, data.get("classes") or {})
        self.refresh_tables()
        self.refresh_context()
        self.SetStatusText(f"网络 {len(nets)} 个，器件 {len(data.get('components') or {})} 个，节点 {len(self.pads())} 个", 1)

    def refresh_nets(self, nets: dict, classes: dict) -> None:
        self.net_table.DeleteAllItems()
        for index, name in enumerate(sorted(nets)):
            pads = nets[name]
            text = ", ".join(f"{p.get('ref')}.{p.get('pin')}" for p in pads[:8])
            if len(pads) > 8:
                text += f" … (+{len(pads) - 8})"
            self.net_table.InsertItem(index, name)
            self.net_table.SetItem(index, 1, classes.get(name, ""))
            self.net_table.SetItem(index, 2, text)

    def pads(self) -> list[dict]:
        """Every pad on the sheet, with its net, for the node picker."""
        out: list[dict] = []
        for name, pads in sorted((self.discovered.get("nets") or {}).items()):
            for pad in pads:
                out.append({**pad, "net": name})
        return out

    # ---------------------------------------------------------------- edits
    def on_new_object(self, _evt) -> None:
        key = self.current_key()
        if not key or not self.unit_id:
            return
        if key == "powerPins":
            dialog = PowerPinDialog(self, self.pads())
            if dialog.ShowModal() == wx.ID_OK:
                value = dialog.value()
                dialog.Destroy()
                if value:
                    self.unit.setdefault("powerPins", []).append(value)
                    self.persist()
                    self.refresh_tables()
            else:
                dialog.Destroy()
            return

        net_choices = sorted((self.discovered.get("nets") or {}).keys())
        dialog = NodePathDialog(
            self,
            "关键信号" if key == "criticalSignals" else "环路",
            self.pads(),
            kind=key,
            name_label="网络" if key == "criticalSignals" else "名称",
            name_choices=net_choices if key == "criticalSignals" else presetlib.LOOP_NAMES,
        )
        if dialog.ShowModal() == wx.ID_OK:
            value = dialog.value()
            dialog.Destroy()
            self.unit.setdefault(key, []).append(value)
            self.persist()
            self.refresh_tables()
        else:
            dialog.Destroy()

    def on_edit_row(self, key: str | None) -> None:
        if not key:
            return
        row = self.tables[key].GetFirstSelected()
        if row < 0:
            return
        item = (self.unit.get(key) or [])[row]
        if key == "powerPins":
            dialog = PowerPinDialog(self, self.pads() or [item], initial=item)
            if dialog.ShowModal() == wx.ID_OK:
                value = dialog.value()
                dialog.Destroy()
                if value:
                    item.update(value)
                    self.persist()
                    self.refresh_tables()
            else:
                dialog.Destroy()
            return

        dialog = NodePathDialog(
            self,
            "编辑关键信号" if key == "criticalSignals" else "编辑环路",
            self.pads(),
            kind=key,
            initial=item,
            name_label="网络" if key == "criticalSignals" else "名称",
            name_choices=sorted((self.discovered.get("nets") or {}).keys()) if key == "criticalSignals" else presetlib.LOOP_NAMES,
        )
        if dialog.ShowModal() == wx.ID_OK:
            item.update(dialog.value())
            dialog.Destroy()
            self.persist()
            self.refresh_tables()
        else:
            dialog.Destroy()

    def on_delete_row(self) -> None:
        key = self.current_key()
        if not key:
            return
        row = self.tables[key].GetFirstSelected()
        if row < 0:
            return
        rows = self.unit.get(key) or []
        rows.pop(row)
        self.unit[key] = rows
        self.persist()
        self.refresh_tables()

    def on_move(self, delta: int) -> None:
        key = self.current_key()
        if not key:
            return
        ctrl = self.tables[key]
        row = ctrl.GetFirstSelected()
        rows = self.unit.get(key) or []
        target = row + delta
        if row < 0 or not (0 <= target < len(rows)):
            return
        rows[row], rows[target] = rows[target], rows[row]
        self.persist()
        self.refresh_tables()
        ctrl.Select(target)

    def persist(self) -> None:
        if self.unit_id:
            saved = self.project.save_unit(self.unit_id, self.unit)
        if saved is False:
            wx.MessageBox(
                "该单元文件已被外部修改（清理脚本或智能体写入），已保留磁盘版本。请切换单元后重新查看再改。",
                "HWF",
                wx.ICON_INFORMATION,
            )
            return
            self.stamp_watch()
            try:
                self.refresh_context()
            except RuntimeError:
                pass  # 窗口已销毁，文件已保存

    # --------------------------------------------------------------- actions
    def on_build_prompt(self, _evt, quiet: bool = False) -> None:
        if not self.unit_id:
            return
        stored = int((self.unit.get("prompt") or {}).get("version", 0))
        version = stored if quiet else stored + 1
        text = render_unit_prompt(self.unit, self.project.hw, version)
        if not quiet:
            folder = self.project.unit_dir(self.unit_id)
            if folder:
                (folder / "prompt.md").write_text(text, encoding="utf-8")
                self.unit["prompt"] = {"version": version, "file": "prompt.md", "hash": None}
                self.persist()
            self.SetStatusText(f"提示词 v{version} 已写入", 1)
        self.prompt.SetValue(text)

    def notes(self) -> list[str]:
        out = []
        for signal in self.unit.get("criticalSignals") or []:
            out.append(f"HWF 关键信号 {signal.get('net', '?')}：{signal.get('path') or ''}｜{signal.get('treatment') or ''}")
        for loop in self.unit.get("loops") or []:
            out.append(f"HWF 环路 {loop.get('name') or loop.get('id')}：{loop.get('path') or ''}｜{loop.get('treatment') or ''}")
        for pin in self.unit.get("powerPins") or []:
            out.append(f"HWF 电源 {pin.get('ref')}.{pin.get('pin')} → {pin.get('net')}：{pin.get('handling') or ''}")
        return out

    def on_write_notes(self, _evt, confirm: bool = True) -> None:
        if not self.unit_id:
            return
        sheet = self.project.sheet(self.unit_id)
        if not sheet:
            wx.MessageBox("找不到本单元的原理图文件。", "HWF")
            return
        notes = self.notes()
        if not notes:
            wx.MessageBox("还没有可写回的标注。", "HWF")
            return
        inserted = 0
        try:
            anchor_x, anchor_y = schlib.suggest_note_anchor(sheet)
        except Exception:  # noqa: BLE001
            anchor_x, anchor_y = 40.0, 140.0
        for index, note in enumerate(notes):
            x = anchor_x + (index % 2) * 120.0
            y = anchor_y + (index // 2) * 6.0
            try:
                result = schlib.add_note(sheet, note, (x, y), self.project.root / "hw" / "backup")
                inserted += 1 if result.get("inserted") else 0
            except Exception as exc:  # noqa: BLE001
                wx.MessageBox(f"写回失败：{exc}", "HWF")
                return
        self.SetStatusText(f"已写回 {inserted} 条注释到 {sheet.name}", 1)
        if confirm:
            wx.MessageBox(
                f"已写回 {inserted} 条注释到 {sheet.name}。\n\n"
                "eeschema 不会自动刷新：请在 KiCad 里 文件 → 放弃变更（Revert）后才会看到。",
                "HWF",
            )

    def on_reload_hint(self, _evt) -> None:
        wx.MessageBox(
            "原理图侧没有插件 API，外部改文件后 eeschema 不会自动重载。\n\n"
            "请在 KiCad 原理图编辑器里执行：文件 → 放弃变更（Revert）。",
            "HWF 重载提示",
        )

    def on_ask_agent(self, _evt) -> None:
        if not self.unit_id:
            return
        instruction = self.prompt.GetValue()
        if not instruction.strip():
            wx.MessageBox("先生成提示词。", "HWF")
            return
        task_id = self.project.create_task(
            "sch.edit", self.unit_id, instruction,
            {"onlyThisSheet": True, "noRefRenumber": True, "maxNewItems": 40},
        )
        self.refresh_tree()
        wx.MessageBox(
            f"已下发任务 {task_id}\nDSH 会唤醒绑定会话；改完请在 eeschema 里 文件→放弃变更 重载。", "HWF"
        )
        self.SetStatusText(f"任务 {task_id} 已写入 hw/tasks", 1)

    def open_dir(self, path: Path) -> None:
        try:
            os.startfile(str(path))  # noqa: S606
        except Exception as exc:  # noqa: BLE001
            wx.MessageBox(f"打开失败：{exc}", "HWF")

    def open_in_eeschema(self) -> None:
        sheet = self.project.sheet(self.unit_id or "")
        if not sheet:
            wx.MessageBox("找不到本单元的原理图文件。", "HWF")
            return
        eeschema = Path(self.cli).with_name("eeschema.exe") if self.cli else None
        if not eeschema or not eeschema.exists():
            wx.MessageBox("找不到 eeschema.exe。", "HWF")
            return
        try:
            from hwforge.proc import hidden as _hidden

            subprocess.Popen([str(eeschema), str(sheet)], **_hidden())  # noqa: S603
            self.SetStatusText(f"已用 eeschema 打开 {sheet.name}", 1)
        except Exception as exc:  # noqa: BLE001
            wx.MessageBox(f"启动失败：{exc}", "HWF")


# ---------------------------------------------------------------------------- main
def main(argv: list[str]) -> int:
    root = Path(argv[1]) if len(argv) > 1 else Path.cwd()
    app = wx.App(False)
    Frame(root)
    app.MainLoop()
    return 0


def selftest(argv: list[str]) -> int:
    """Drive the window and its dialogs without a human, then report each step."""
    root = Path(argv[2]) if len(argv) > 2 else Path.cwd()
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass
    app = wx.App(False)
    frame = Frame(root)
    report: list[dict] = []

    # The canonical buck switching loop the user described: pins alternate between
    # same-net (wire) and same-part (through the component) steps.
    case_pads = [
        {"ref": "C1", "pin": "1", "net": "VIN_24V"},
        {"ref": "C1", "pin": "2", "net": "GND"},
        {"ref": "Q1", "pin": "D", "net": "VIN_24V"},
        {"ref": "Q1", "pin": "S", "net": "SW_5V"},
        {"ref": "L1", "pin": "1", "net": "SW_5V"},
        {"ref": "L1", "pin": "2", "net": "VOUT_5V"},
        {"ref": "C2", "pin": "1", "net": "VOUT_5V"},
        {"ref": "C2", "pin": "2", "net": "GND"},
    ]
    case_nodes = ["C1.1", "Q1.D", "Q1.S", "L1.1", "L1.2", "C2.1", "C2.2", "C1.2"]
    case = validate_path(case_nodes, node_net_map(case_pads))
    validation_case = {"closed": case["closed"], "issues": case["issues"], "nodes": len(case_nodes)}

    for index, unit in enumerate(frame.project.hw.get("units") or []):
        frame.unit_list.SetSelection(index)
        frame.on_unit(None)
        steps: dict = {"unit": unit.get("id")}

        try:
            data = frame.discover_sync(unit.get("id"))
            frame.apply_discovery(unit.get("id"), data, None)
            steps["discovery"] = "ok" if data.get("ok") else "failed"
            steps["nets"] = len(data.get("nets") or {})
            steps["nodes"] = len(frame.pads())
        except Exception as exc:  # noqa: BLE001
            steps["discovery"] = f"error: {exc}"

        pads = frame.pads()
        # dialog-level test: seed a signal path the way a user would build it
        if pads:
            first, last = pads[0], pads[-1]
            dialog = NodePathDialog(
                frame, "自测关键信号", pads, kind="criticalSignals",
                name_label="网络", name_choices=sorted(frame.discovered.get("nets") or {}),
            )
            dialog.name_box.SetValue(first.get("net", ""))
            dialog.path.Append(f"{first.get('ref')}.{first.get('pin')}")
            dialog.path.Append(f"{last.get('ref')}.{last.get('pin')}")
            dialog.on_path_changed(None)
            dialog.treatment.SetValue("短直优先，避免绕远")
            value = dialog.value()
            steps["dialogNodes"] = len(value["nodes"])
            steps["dialogPath"] = value["path"]
            steps["dialogTreatment"] = value["treatment"]
            dialog.Destroy()
            frame.unit.setdefault("criticalSignals", []).append(value)
            frame.persist()
            frame.refresh_tables()

            loop_dialog = NodePathDialog(
                frame, "自测环路", pads, kind="loops", name_label="名称", name_choices=presetlib.LOOP_NAMES
            )
            loop_dialog.name_box.SetValue("功率环路（开关交流环路）")
            # build a closed path: two pads on the same net bracket one foreign pad
            by_net: dict[str, list[dict]] = {}
            for pad in pads:
                by_net.setdefault(pad.get("net") or "", []).append(pad)
            group = max(by_net.values(), key=len)
            first = group[0]
            last = group[-1]
            middle = next((p for p in pads if p.get("net") != first.get("net")), first)
            for pad in (first, middle, last):
                loop_dialog.path.Append(f"{pad.get('ref')}.{pad.get('pin')}")
            loop_dialog.on_path_changed(None)
            loop_dialog.treatment.SetValue("面积最小（电容紧贴开关器件）")
            loop_value = loop_dialog.value()
            steps["loopNodes"] = len(loop_value["nodes"])
            steps["loopTreatment"] = loop_value["treatment"]
            steps["loopValidation"] = {"closed": loop_value["closed"], "issues": len(loop_value["issues"])}
            loop_dialog.Destroy()
            frame.unit.setdefault("loops", []).append(loop_value)
            frame.persist()
            frame.refresh_tables()

            pin_dialog = PowerPinDialog(frame, pads)
            pin_dialog.pin_box.SetSelection(0)
            pin_dialog.treatment.SetValue("就近去耦（100nF 贴脚 + 过孔下地）")
            pin_value = pin_dialog.value()
            pin_dialog.Destroy()
            if pin_value:
                frame.unit.setdefault("powerPins", []).append(pin_value)
                frame.persist()
                frame.refresh_tables()
            steps["powerPin"] = bool(pin_value)

        frame.on_build_prompt(None)
        folder = frame.project.unit_dir(unit.get("id"))
        prompt_file = folder / "prompt.md" if folder else None
        text = prompt_file.read_text(encoding="utf-8") if prompt_file and prompt_file.exists() else ""
        steps["prompt"] = len(text) > 300
        steps["promptHasLoop"] = "环路" in text and "→" in text
        steps["promptVersion"] = (frame.unit.get("prompt") or {}).get("version")

        sheet = frame.project.sheet(unit.get("id"))
        before = len(schlib.inspect(sheet)["texts"]) if sheet else 0
        frame.on_write_notes(None, confirm=False)
        after = len(schlib.inspect(sheet)["texts"]) if sheet else 0
        steps["notesAdded"] = after - before

        task_id = frame.project.create_task(
            "sch.review", unit.get("id"), f"自测任务：复核 {unit.get('id')}", {"onlyThisSheet": True}
        )
        steps["task"] = (frame.project.root / "hw" / "tasks" / f"{task_id}.json").exists()
        report.append(steps)

    frame.Destroy()
    app.ProcessPendingEvents()
    ok = (
        validation_case["closed"]
        and not validation_case["issues"]
        and all(r.get("discovery") == "ok" and r.get("prompt") and r.get("notesAdded", 0) >= 0 for r in report)
    )
    print(json.dumps({"ok": ok, "validationCase": validation_case, "units": report}, ensure_ascii=False, indent=2))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))


class ProjectPrefsDialog(wx.Dialog):
    """工程整体偏好：器件库 / 封装库 / 工艺 / 电气约束 / 命名 / 供应链。"""

    def __init__(self, parent, items: list[dict]):
        super().__init__(parent, title="工程整体偏好", size=(620, 460))
        from hwforge import projectprefs

        self._items = list(items)
        panel = wx.Panel(self)
        root = wx.BoxSizer(wx.VERTICAL)
        root.Add(
            wx.StaticText(panel, label="适用于整个工程（写进提示词）：器件库、封装库、工艺、电气约束、命名、供应链"),
            0, wx.ALL, 8,
        )
        self.list_box = wx.ListBox(panel, size=(-1, 220))
        root.Add(self.list_box, 1, wx.EXPAND | wx.LEFT | wx.RIGHT, 8)

        row = wx.BoxSizer(wx.HORIZONTAL)
        for label, handler in (
            ("添加", lambda _e: self.add_item()),
            ("编辑", lambda _e: self.edit_item()),
            ("删除", lambda _e: self.delete_item()),
        ):
            button = wx.Button(panel, label=label)
            button.Bind(wx.EVT_BUTTON, handler)
            row.Add(button, 1, wx.RIGHT, 6)
        root.Add(row, 0, wx.EXPAND | wx.ALL, 8)

        panel.SetSizer(root)
        outer = wx.BoxSizer(wx.VERTICAL)
        outer.Add(panel, 1, wx.EXPAND)
        outer.Add(self.CreateSeparatedButtonSizer(wx.OK | wx.CANCEL), 0, wx.EXPAND | wx.ALL, 8)
        self.SetSizer(outer)
        self.refresh()

    def refresh(self) -> None:
        from hwforge import projectprefs

        self.list_box.Set([projectprefs.describe(item) for item in self._items])

    def items(self) -> list[dict]:
        return self._items

    def add_item(self) -> None:
        dialog = ProjectPrefDialog(self)
        if dialog.ShowModal() == wx.ID_OK:
            from hwforge import projectprefs

            self._items.append(projectprefs.new_item(dialog.kind(), dialog.value()))
            self.refresh()
        dialog.Destroy()

    def edit_item(self) -> None:
        index = self.list_box.GetSelection()
        if index < 0 or index >= len(self._items):
            return
        item = self._items[index]
        dialog = ProjectPrefDialog(self, item)
        if dialog.ShowModal() == wx.ID_OK:
            from hwforge import projectprefs

            self._items[index] = projectprefs.new_item(dialog.kind(), dialog.value())
            self._items[index]["id"] = item.get("id")
            self.refresh()
        dialog.Destroy()

    def delete_item(self) -> None:
        index = self.list_box.GetSelection()
        if 0 <= index < len(self._items):
            del self._items[index]
            self.refresh()


class ProjectPrefDialog(wx.Dialog):
    """添加 / 编辑一条工程偏好。"""

    def __init__(self, parent, item: dict | None = None):
        super().__init__(parent, title="工程偏好", size=(560, 300))
        from hwforge import projectprefs

        item = item or {}
        panel = wx.Panel(self)
        root = wx.BoxSizer(wx.VERTICAL)

        row = wx.BoxSizer(wx.HORIZONTAL)
        row.Add(wx.StaticText(panel, label="分类"), 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 6)
        kinds = [f"{key} {label}" for key, label in projectprefs.KINDS.items()]
        self.kind_box = wx.ComboBox(panel, choices=kinds, style=wx.CB_DROPDOWN | wx.CB_READONLY)
        current = item.get("kind") or projectprefs.DEFAULT_KIND
        for entry in kinds:
            if entry.split()[0] == current:
                self.kind_box.SetValue(entry)
                break
        if not self.kind_box.GetValue():
            self.kind_box.SetValue(kinds[0])
        self.kind_box.Bind(wx.EVT_COMBOBOX, lambda _e: self.reload_presets())
        row.Add(self.kind_box, 1)
        root.Add(row, 0, wx.EXPAND | wx.ALL, 8)

        row2 = wx.BoxSizer(wx.HORIZONTAL)
        row2.Add(wx.StaticText(panel, label="内容"), 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 6)
        self.value_box = wx.ComboBox(panel, style=wx.CB_DROPDOWN)
        self.value_box.SetValue(item.get("value") or "")
        row2.Add(self.value_box, 1)
        root.Add(row2, 0, wx.EXPAND | wx.LEFT | wx.RIGHT, 8)
        root.Add(wx.StaticText(panel, label="下拉是常用写法，也可以直接输入自己的"), 0, wx.LEFT | wx.TOP, 8)

        panel.SetSizer(root)
        outer = wx.BoxSizer(wx.VERTICAL)
        outer.Add(panel, 1, wx.EXPAND)
        outer.Add(self.CreateSeparatedButtonSizer(wx.OK | wx.CANCEL), 0, wx.EXPAND | wx.ALL, 8)
        self.SetSizer(outer)
        self.reload_presets()

    def kind(self) -> str:
        return self.kind_box.GetValue().split()[0]

    def value(self) -> str:
        return self.value_box.GetValue().strip()

    def reload_presets(self) -> None:
        from hwforge import projectprefs

        self.value_box.Set(projectprefs.PRESETS.get(self.kind(), []))
