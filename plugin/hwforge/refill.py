"""在 KiCad 里重填铺铜并保存（IPC）。

只有"板子正开在 pcbnew 里、且 IPC 可用"时才能这么做：refill 作用于 KiCad 内存里的板，
保存后才会写回文件。预览板（没在 KiCad 里打开）无法这样重填 —— 那种情况只能用
`kicad-cli pcb drc --refill-zones` 预演填充结果，不落盘。
"""

from __future__ import annotations

import subprocess
from pathlib import Path

KICAD_PYTHON = (
    r"D:\Program Files\KiCad\10.0\bin\python.exe",
    r"C:\Program Files\KiCad\10.0\bin\python.exe",
    r"E:\Program Files\KiCad\10.0\bin\python.exe",
)


def fill_board_file(board_path: str | Path) -> dict:
    """Refill a board file headlessly with KiCad's own `pcbnew` module.

    不需要打开 KiCad，也不占用 IPC：LoadBoard → BuildConnectivity → ZONE_FILLER.Fill → SaveBoard。
    跑完后文件里会带 filled_polygon，等价于在 pcbnew 里按 B 再保存。
    """
    helper = Path(__file__).resolve().parent / "pcb" / "fill_headless.py"
    if not helper.exists():
        return {"ok": False, "reason": f"缺少 {helper}"}
    last = ""
    for python in KICAD_PYTHON:
        if not Path(python).exists():
            continue
        try:
            proc = subprocess.run(
                [python, str(helper), str(board_path)],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except Exception as exc:  # noqa: BLE001
            last = f"{type(exc).__name__}: {exc}"
            continue
        if proc.returncode == 0:
            return {"ok": True, "reason": (proc.stdout or "").strip()}
        last = (proc.stdout or "") + (proc.stderr or "")
    return {"ok": False, "reason": last or "找不到 KiCad 的 python.exe"}


def refill_open_board() -> dict:
    """Refill all zones on the board open in pcbnew, then save it."""
    try:
        from hwforge.pcb import model
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "reason": f"导入 model 失败：{exc}"}

    try:
        kicad, board = model.connect()
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "reason": f"IPC 不可用（KiCad 未开板或未启用 API）：{exc}"}

    try:
        board.refill_zones(block=True)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "reason": f"refill 失败：{type(exc).__name__}: {exc}"}
    try:
        board.save()
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "reason": f"保存失败：{type(exc).__name__}: {exc}"}
    return {"ok": True, "reason": "已重填并保存"}
