"""Locate and activate the console window owned by an Edge profile."""

import ctypes
from ctypes import wintypes
from pathlib import Path
import time


class ConsoleWindows:
    def __init__(self):
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        self._callback = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        user32.FindWindowExW.argtypes = (
            wintypes.HWND, wintypes.HWND, wintypes.LPCWSTR, wintypes.LPCWSTR,
        )
        user32.FindWindowExW.restype = wintypes.HWND
        user32.GetWindowThreadProcessId.argtypes = (
            wintypes.HWND, ctypes.POINTER(wintypes.DWORD),
        )
        user32.GetWindowThreadProcessId.restype = wintypes.DWORD
        user32.EnumWindows.argtypes = (self._callback, wintypes.LPARAM)
        user32.GetClassNameW.argtypes = (wintypes.HWND, wintypes.LPWSTR, ctypes.c_int)
        user32.GetWindowTextW.argtypes = (wintypes.HWND, wintypes.LPWSTR, ctypes.c_int)
        user32.IsWindowVisible.argtypes = (wintypes.HWND,)
        user32.IsIconic.argtypes = (wintypes.HWND,)
        user32.ShowWindowAsync.argtypes = (wintypes.HWND, ctypes.c_int)
        user32.GetForegroundWindow.argtypes = ()
        user32.GetForegroundWindow.restype = wintypes.HWND
        user32.SetForegroundWindow.argtypes = (wintypes.HWND,)
        user32.FlashWindow.argtypes = (wintypes.HWND, wintypes.BOOL)
        self._user32 = user32

    def _pid(self, window: int) -> int:
        pid = wintypes.DWORD()
        self._user32.GetWindowThreadProcessId(window, ctypes.byref(pid))
        return pid.value

    def find(self, profile: Path, title: str) -> int | None:
        """Match the visible Edge app to Chromium's profile singleton process."""
        user32 = self._user32
        # Chromium names its message-only singleton window after the user data directory.
        owner = user32.FindWindowExW(wintypes.HWND(-3), None, "Chrome_MessageWindow", str(profile))
        if not owner:
            return None
        pid = self._pid(owner)
        if not pid:
            return None
        found = None
        class_name = ctypes.create_unicode_buffer(64)
        window_title = ctypes.create_unicode_buffer(512)

        @self._callback
        def visit(window, _):
            nonlocal found
            if self._pid(window) != pid or not user32.IsWindowVisible(window):
                return True
            if not user32.GetClassNameW(window, class_name, len(class_name)):
                return True
            if class_name.value != "Chrome_WidgetWin_1":
                return True
            if user32.GetWindowTextW(window, window_title, len(window_title)) and title in window_title.value:
                found = window
                return False
            return True

        user32.EnumWindows(visit, 0)
        return found

    def activate(self, window: int) -> bool:
        """Restore a minimized window and verify that Windows moved it to the foreground."""
        user32 = self._user32
        if user32.IsIconic(window):
            user32.ShowWindowAsync(window, 9)  # SW_RESTORE
        if user32.GetForegroundWindow() != window:
            user32.SetForegroundWindow(window)
        # A window in another process may become active asynchronously.
        deadline = time.monotonic() + 0.25
        while True:
            if user32.GetForegroundWindow() == window and not user32.IsIconic(window):
                return True
            if time.monotonic() >= deadline:
                break
            time.sleep(0.025)
        user32.FlashWindow(window, True)
        return False
