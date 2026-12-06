"""Disposable Edge WebView2 dashboard process for RS3 Watchtower."""

from __future__ import annotations

import ctypes
import os
import sys

# Ensure repo root is on sys.path when launched directly via pythonw
ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

from watchtower.win_native import allow_foreground_for_pid, set_per_monitor_v2_dpi


def _apply_win11_dark_titlebar(window) -> None:
    """Apply native Windows 11 dark titlebar + basalt caption tint to WebView2 host window."""
    try:
        native = getattr(window, "native", None)
        hwnd = int(native.Handle.ToInt64()) if native is not None else 0
        if not hwnd:
            return
        dwmapi = ctypes.windll.dwmapi
        val = ctypes.c_int(1)
        # DWMWA_USE_IMMERSIVE_DARK_MODE = 20
        dwmapi.DwmSetWindowAttribute(hwnd, 20, ctypes.byref(val), ctypes.sizeof(val))
        # DWMWA_CAPTION_COLOR = 35 (COLORREF = 0x00BBGGRR for #14191A -> 0x001A1914)
        cap = ctypes.c_int(0x001A1914)
        dwmapi.DwmSetWindowAttribute(hwnd, 35, ctypes.byref(cap), ctypes.sizeof(cap))
    except Exception:
        pass


class DashboardBridge:
    """Minimal JS API bridge for Win32 foreground permission and native audio file picker."""

    def __init__(self, core_pid: int) -> None:
        self._core_pid = int(core_pid)
        self._window = None

    def set_window(self, win) -> None:
        self._window = win

    def allow_core_focus(self) -> bool:
        """Grant core.pyw permission to call SetForegroundWindow on an RS3 client."""
        if self._core_pid > 0:
            return allow_foreground_for_pid(self._core_pid)
        return False

    def browse_audio(self) -> str:
        """Open native Windows file picker for custom MP3/WAV alert sounds."""
        if self._window is None:
            return ""
        try:
            import webview

            res = self._window.create_file_dialog(
                webview.FileDialog.OPEN,
                allow_multiple=False,
                file_types=("Audio Files (*.wav;*.mp3)", "All Files (*.*)"),
            )
            if res and len(res) > 0:
                return str(res[0])
        except Exception:
            pass
        return ""


def main() -> None:
    set_per_monitor_v2_dpi()
    port = int(os.environ.get("WT_PORT", "0") or 0)
    boot_token = os.environ.get("WT_BOOT_TOKEN", "")
    core_pid = int(os.environ.get("WT_CORE_PID", "0") or 0)
    if port <= 0 or not boot_token:
        return

    import webview

    bridge = DashboardBridge(core_pid)
    url = f"http://127.0.0.1:{port}/?boot={boot_token}"
    win = webview.create_window(
        "The Watchtower — RS3 Multi-Client",
        url=url,
        width=1180,
        height=780,
        min_size=(920, 620),
        background_color="#14191A",
        js_api=bridge,
    )
    bridge.set_window(win)
    win.events.shown += lambda: _apply_win11_dark_titlebar(win)
    webview.start(gui="edgechromium", debug=False)


if __name__ == "__main__":
    main()
