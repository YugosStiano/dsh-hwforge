"""启动子进程时别给用户弹黑窗口。

插件自己是 GUI（pythonw，没有控制台），而 `kicad-cli` / `python.exe` 是控制台程序：
父进程没有控制台时，Windows 会给子进程**新建一个控制台窗口**，于是每次切换单元
（会触发网表/ERC 提取）就闪一个黑框。所有 GUI 进程发起的子进程都要带上这个。

用法：
    from hwforge.proc import hidden
    subprocess.run([cli, ...], capture_output=True, **hidden())
"""

from __future__ import annotations

import subprocess
import sys


def hidden() -> dict:
    """subprocess kwargs that stop Windows from creating a console for the child."""
    if sys.platform != "win32":
        return {}
    info = subprocess.STARTUPINFO()
    info.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    info.wShowWindow = 0  # SW_HIDE
    return {
        "startupinfo": info,
        "creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000),
    }
