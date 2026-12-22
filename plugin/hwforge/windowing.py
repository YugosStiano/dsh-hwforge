"""把已有的 HWF 窗口提到最前；没有则返回 False（用于单实例启动）。"""

from __future__ import annotations

import ctypes
import sys


def _windows_with_prefix(prefix: str) -> list[int]:
    if sys.platform != "win32":
        return []
    user32 = ctypes.windll.user32
    handles: list[int] = []

    @ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
    def callback(hwnd, _lparam):
        length = user32.GetWindowTextLengthW(hwnd)
        if length <= 0:
            return True
        buffer = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, buffer, length + 1)
        if buffer.value.startswith(prefix):
            handles.append(int(hwnd))
        return True

    user32.EnumWindows(callback, 0)
    return handles


class _FLASHWINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", ctypes.c_uint),
        ("hwnd", ctypes.c_void_p),
        ("dwFlags", ctypes.c_uint),
        ("uCount", ctypes.c_uint),
        ("dwTimeout", ctypes.c_uint),
    ]


def _flash(hwnd: int) -> None:
    info = _FLASHWINFO()
    info.cbSize = ctypes.sizeof(_FLASHWINFO)
    info.hwnd = hwnd
    info.dwFlags = 3  # FLASHW_ALL
    info.uCount = 3
    ctypes.windll.user32.FlashWindowEx(ctypes.byref(info))


def _alive_windows(prefix: str) -> list[int]:
    """Only windows that still exist and can be seen (a closing window must not win)."""
    if sys.platform != "win32":
        return []
    user32 = ctypes.windll.user32
    alive: list[int] = []
    for hwnd in _windows_with_prefix(prefix):
        if not user32.IsWindow(hwnd):
            continue
        if not (user32.IsWindowVisible(hwnd) or user32.IsIconic(hwnd)):
            continue
        alive.append(hwnd)
    return alive


def activate(prefix: str) -> bool:
    """Bring the first window whose title starts with `prefix` to the front.

    只认"还活着且可见"的窗口——点按钮时若旧窗口正在关闭，它仍然能被枚举到，
    以前会把这种僵尸窗口当成"已有窗口"而直接退出，表现就是点了没反应。
    """
    handles = _alive_windows(prefix)
    if not handles:
        return False
    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    hwnd = handles[0]

    user32.ShowWindow(hwnd, 9)  # SW_RESTORE
    user32.SetWindowPos(hwnd, -1, 0, 0, 0, 0, 0x0001 | 0x0002)  # HWND_TOPMOST, NOSIZE|NOMOVE
    user32.SetWindowPos(hwnd, -2, 0, 0, 0, 0, 0x0001 | 0x0002)  # HWND_NOTOPMOST

    foreground = user32.GetForegroundWindow()
    if foreground and foreground != hwnd:
        try:
            target_thread = user32.GetWindowThreadProcessId(foreground, None)
            our_thread = kernel32.GetCurrentThreadId()
            user32.AttachThreadInput(our_thread, target_thread, True)
            user32.SetForegroundWindow(hwnd)
            user32.AttachThreadInput(our_thread, target_thread, False)
        except Exception:  # noqa: BLE001
            pass
    user32.BringWindowToTop(hwnd)
    if user32.GetForegroundWindow() != hwnd:
        _flash(hwnd)  # 抢不到前台，至少让任务栏闪三下
    return True
