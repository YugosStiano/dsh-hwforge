"""用 KiCad 自带的 pcbnew 模块给板文件做无头重填（不需要打开 KiCad）。

用法（必须用 KiCad 的 python，不是插件 venv）：
    "D:\\Program Files\\KiCad\\10.0\\bin\\python.exe" fill_headless.py <board.kicad_pcb>

原理：LoadBoard → BuildConnectivity → ZONE_FILLER.Fill(zones) → SaveBoard。
这一步结束后文件里会带上每个 zone 的 filled_polygon，等于在 pcbnew 里按了 B 并保存。
"""

from __future__ import annotations

import sys
from pathlib import Path


def fill(path: str | Path) -> dict:
    import pcbnew  # noqa: E402

    board_path = str(Path(path))
    board = pcbnew.LoadBoard(board_path)
    zones = list(board.Zones())
    board.BuildConnectivity()
    filler = pcbnew.ZONE_FILLER(board)
    filler.Fill(zones)
    pcbnew.SaveBoard(board_path, board)
    return {"ok": True, "board": board_path, "zones": len(zones)}


def main(argv: list[str]) -> int:
    if len(argv) < 2:
        print("usage: fill_headless.py <board.kicad_pcb>")
        return 2
    try:
        result = fill(argv[1])
    except Exception as exc:  # noqa: BLE001
        print(f"ERROR {type(exc).__name__}: {exc}")
        return 1
    print(f"OK zones={result['zones']} board={result['board']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
