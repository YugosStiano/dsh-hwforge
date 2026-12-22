"""让 KiCad 动作入口不再在前台留一个命令行窗口。

KiCad 用 `python.exe` 拉起动作入口，GUI 进程会一直带着那个控制台。这里做两件事：

1. 能拿到 `pythonw.exe`（KiCad 自带）时，用它重新拉起自己并立刻退出——控制台随之消失；
2. 拿不到时，直接隐藏当前控制台窗口。

用环境变量防重入；子进程的 stdout/stderr 重定向到插件目录的 `hwforge.log`，
这样即使 pythonw 下崩了也有日志可查（pythonw 没有控制台，异常不会弹窗）。
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

MARKER_ENV = "HWF_GUI_CHILD"
LOG_NAME = "hwforge.log"

# KiCad 的动作跑在自己的 venv 里（include-system-site-packages=false），拿不到 wx。
# wx 实际装在 KiCad 自带的 python 目录下，这几个候选覆盖了 Windows/Linux 的常见布局。
WX_SUBPATHS = (
    "Lib/site-packages",
    "bin/Lib/site-packages",
    "lib/python3.11/site-packages",
    "bin/lib/python3.11/site-packages",
)


def import_wx():
    """Import wx, adding the KiCad-bundled site-packages first when needed."""
    ensure_wx_path()
    import wx  # noqa: F811

    return wx


def ensure_wx_path() -> list[str]:
    """Make the KiCad-bundled wx importable from the plugin venv. Returns added paths."""
    added: list[str] = []
    try:
        import wx  # noqa: F401
        return added
    except Exception:  # noqa: BLE001
        pass

    base = Path(getattr(sys, "base_prefix", None) or Path(sys.executable).parent.parent)
    candidates = [base.joinpath(*sub.split("/")) for sub in WX_SUBPATHS]
    candidates.append(Path(sys.prefix).joinpath("Lib", "site-packages"))

    if sys.platform == "win32" and hasattr(os, "add_dll_directory"):
        for dll_dir in (base / "bin", base / "lib", base / "bin" / "Lib"):
            try:
                if dll_dir.is_dir():
                    os.add_dll_directory(str(dll_dir))
            except OSError:
                continue

    for candidate in candidates:
        if not candidate.is_dir() or str(candidate) in sys.path:
            continue
        sys.path.append(str(candidate))
        try:
            import wx  # noqa: F401
        except Exception:  # noqa: BLE001
            sys.path.remove(str(candidate))
            continue
        added.append(str(candidate))
        break
    return added


ensure_wx_path()


def log_path(entry: str | Path) -> Path:
    return Path(entry).resolve().parent / LOG_NAME


def hide_console() -> None:
    """Hide (and detach) the console this process got from KiCad."""
    if sys.platform != "win32":
        return
    try:
        import ctypes

        kernel32 = ctypes.windll.kernel32
        hwnd = kernel32.GetConsoleWindow()
        if hwnd:
            ctypes.windll.user32.ShowWindow(hwnd, 0)  # SW_HIDE
        kernel32.FreeConsole()
    except Exception:  # noqa: BLE001
        pass


def log_line(entry: str | Path, message: str) -> None:
    """Append one line to the plugin log (pythonw 下没有控制台，只能落文件)."""
    try:
        with open(log_path(entry), "a", encoding="utf-8", errors="replace") as handle:
            handle.write(f"[{time.strftime('%H:%M:%S')}] {message}\n")
    except Exception:  # noqa: BLE001
        pass


def console_hwnd() -> int:
    if sys.platform != "win32":
        return 0
    try:
        import ctypes

        return int(ctypes.windll.kernel32.GetConsoleWindow() or 0)
    except Exception:  # noqa: BLE001
        return 0


def ensure_gui_process(entry: str | Path) -> None:
    """Hand the GUI off to a detached pythonw process and exit immediately.

    KiCad 的动作是按"进程活多久"记账的：如果窗口就是这个动作进程，那么关窗时那一笔
    才算结束，期间再点同插件的另一个动作就会被 KiCad 拦住（实测：开过原理图伴生窗
    再关掉，PCB 助手就再也点不开，只能重启 KiCad）。所以入口只做一件事——把窗口交给
    一个脱离的 pythonw 进程，然后自己 0 退出，KiCad 每次点击都看到"立即成功"。
    """
    if sys.platform != "win32":
        return
    log_line(entry, f"动作入口 pid={os.getpid()} exe={sys.executable} console={console_hwnd()} child={os.environ.get(MARKER_ENV)}")
    hide_console()
    if os.environ.get(MARKER_ENV) == "1":
        return

    pythonw = Path(sys.executable)
    if pythonw.name.lower() != "pythonw.exe":
        pythonw = pythonw.with_name("pythonw.exe")
    if not pythonw.exists():
        return
    env = dict(os.environ)
    env[MARKER_ENV] = "1"
    # 子进程的 print() 默认按系统本地编码写我们重定向的日志，会变成乱码；强制 UTF-8。
    env["PYTHONIOENCODING"] = "utf-8"
    flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        with open(log_path(entry), "a", encoding="utf-8", errors="replace") as log:
            subprocess.Popen(
                [str(pythonw), str(Path(entry).resolve()), *sys.argv[1:]],
                env=env,
                cwd=str(Path(entry).resolve().parent),
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=log,
                creationflags=flags,
                close_fds=True,
            )
    except Exception:  # noqa: BLE001
        # 起不来就留在当前进程继续跑：宁可多个控制台，也不要按钮变哑巴。
        return
    os._exit(0)
