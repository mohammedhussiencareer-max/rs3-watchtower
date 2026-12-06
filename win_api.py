"""Win32 and COM helpers for RS3 Multi-Client Alert Watcher (Windows 11)."""

from __future__ import annotations

import ctypes
from ctypes import wintypes
from dataclasses import dataclass
import threading
from typing import Callable, List, Optional, Tuple

import numpy as np
import psutil

user32 = ctypes.windll.user32
gdi32 = ctypes.windll.gdi32
kernel32 = ctypes.windll.kernel32

# FlashWindowEx flags
FLASHW_STOP = 0x00000000
FLASHW_CAPTION = 0x00000001
FLASHW_TRAY = 0x00000002
FLASHW_ALL = FLASHW_CAPTION | FLASHW_TRAY
FLASHW_TIMER = 0x00000004
FLASHW_TIMERNOFG = 0x0000000C

# ShowWindow flags
SW_RESTORE = 9
SW_SHOW = 5

# PrintWindow flags
PW_RENDERFULLCONTENT = 0x00000002

# ITaskbarList3 progress states
TBPF_NOPROGRESS = 0x0
TBPF_INDETERMINATE = 0x1
TBPF_NORMAL = 0x2
TBPF_ERROR = 0x4
TBPF_PAUSED = 0x8

# GetWindowLong
GWL_EXSTYLE = -20
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_TRANSPARENT = 0x00000020
WS_EX_LAYERED = 0x00080000
WS_EX_NOACTIVATE = 0x08000000

# RegisterHotKey modifiers & message
MOD_ALT = 0x0001
MOD_CONTROL = 0x0002
MOD_SHIFT = 0x0004
MOD_NOREPEAT = 0x4000
WM_HOTKEY = 0x0312
WM_QUIT = 0x0012

HOTKEY_OPTIONS = {
    "Alt+Q": (MOD_ALT, 0x51),
    "Alt+E": (MOD_ALT, 0x45),
    "Alt+W": (MOD_ALT, 0x57),
    "Alt+Space": (MOD_ALT, 0x20),
    "F8": (0, 0x77),
    "F9": (0, 0x78),
    "F10": (0, 0x79),
    "F12": (0, 0x7B),
    "Ctrl+Shift+Q": (MOD_CONTROL | MOD_SHIFT, 0x51),
    "None": (0, 0),
}

# BITMAPINFOHEADER
BI_RGB = 0
DIB_RGB_COLORS = 0


class FLASHWINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.UINT),
        ("hwnd", wintypes.HWND),
        ("dwFlags", wintypes.DWORD),
        ("uCount", wintypes.UINT),
        ("dwTimeout", wintypes.DWORD),
    ]


class BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", wintypes.DWORD),
        ("biWidth", wintypes.LONG),
        ("biHeight", wintypes.LONG),
        ("biPlanes", wintypes.WORD),
        ("biBitCount", wintypes.WORD),
        ("biCompression", wintypes.DWORD),
        ("biSizeImage", wintypes.DWORD),
        ("biXPelsPerMeter", wintypes.LONG),
        ("biYPelsPerMeter", wintypes.LONG),
        ("biClrUsed", wintypes.DWORD),
        ("biClrImportant", wintypes.DWORD),
    ]


class BITMAPINFO(ctypes.Structure):
    _fields_ = [
        ("bmiHeader", BITMAPINFOHEADER),
        ("bmiColors", wintypes.DWORD * 3),
    ]


user32.FlashWindowEx.argtypes = [ctypes.POINTER(FLASHWINFO)]
user32.FlashWindowEx.restype = wintypes.BOOL
user32.GetForegroundWindow.restype = wintypes.HWND
user32.IsWindow.argtypes = [wintypes.HWND]
user32.IsWindow.restype = wintypes.BOOL
user32.IsIconic.argtypes = [wintypes.HWND]
user32.IsIconic.restype = wintypes.BOOL
user32.IsWindowVisible.argtypes = [wintypes.HWND]
user32.IsWindowVisible.restype = wintypes.BOOL
user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
user32.GetWindowRect.restype = wintypes.BOOL
user32.GetClientRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
user32.GetClientRect.restype = wintypes.BOOL
user32.PrintWindow.argtypes = [wintypes.HWND, wintypes.HDC, wintypes.UINT]
user32.PrintWindow.restype = wintypes.BOOL


@dataclass
class RSClientWindow:
    hwnd: int
    pid: int
    process_name: str
    title: str
    create_time: float


def get_foreground_hwnd() -> int:
    return int(user32.GetForegroundWindow() or 0)


def get_cursor_pos() -> Tuple[int, int]:
    pt = wintypes.POINT()
    if user32.GetCursorPos(ctypes.byref(pt)):
        return (int(pt.x), int(pt.y))
    return (0, 0)


def make_window_clickthrough(tk_hwnd: int) -> None:
    """Make an overrideredirect Tkinter window 100% click-through and non-activating."""
    try:
        hwnd = int(user32.GetParent(tk_hwnd) or tk_hwnd)
        style = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
        new_style = style | WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW
        user32.SetWindowLongW(hwnd, GWL_EXSTYLE, new_style)
    except Exception:
        pass


def is_window_valid(hwnd: int) -> bool:
    return bool(hwnd and user32.IsWindow(hwnd))


def is_window_minimized(hwnd: int) -> bool:
    return bool(hwnd and user32.IsIconic(hwnd))


def get_window_size(hwnd: int) -> Tuple[int, int]:
    rect = wintypes.RECT()
    if not user32.GetWindowRect(hwnd, ctypes.byref(rect)):
        return (0, 0)
    return (max(0, rect.right - rect.left), max(0, rect.bottom - rect.top))


def find_rs3_windows(process_filter: str = "rs2client") -> List[RSClientWindow]:
    """Find all visible top-level RS3 client windows sorted stably by creation time."""
    target_sub = process_filter.strip().lower()
    pid_info = {}
    for proc in psutil.process_iter(["pid", "name", "create_time"]):
        try:
            name = (proc.info.get("name") or "").lower()
            if target_sub and target_sub in name:
                pid_info[proc.info["pid"]] = (
                    proc.info.get("name") or "rs2client.exe",
                    float(proc.info.get("create_time") or 0.0),
                )
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue

    found: List[RSClientWindow] = []
    EnumWindowsProc = ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)

    def callback(hwnd, _lparam):
        if not user32.IsWindowVisible(hwnd):
            return True
        ex_style = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
        if ex_style & WS_EX_TOOLWINDOW:
            return True
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        p_val = int(pid.value)
        if p_val not in pid_info:
            return True
        length = user32.GetWindowTextLengthW(hwnd)
        buf = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, buf, length + 1)
        title = buf.value.strip()
        w, h = get_window_size(hwnd)
        # Filter out hidden helper / tiny zero-size windows
        if w < 100 or h < 100:
            return True
        pname, ctime = pid_info[p_val]
        found.append(
            RSClientWindow(
                hwnd=int(hwnd),
                pid=p_val,
                process_name=pname,
                title=title or "RuneScape",
                create_time=ctime,
            )
        )
        return True

    user32.EnumWindows(EnumWindowsProc(callback), 0)

    # Deduplicate by PID (keep largest window per PID just in case)
    by_pid = {}
    for item in found:
        w, h = get_window_size(item.hwnd)
        area = w * h
        if item.pid not in by_pid or area > by_pid[item.pid][0]:
            by_pid[item.pid] = (area, item)

    clients = [pair[1] for pair in by_pid.values()]
    clients.sort(key=lambda c: (c.create_time, c.pid, c.hwnd))
    return clients


def flash_taskbar(hwnd: int, count: int = 5, continuous: bool = False) -> bool:
    """Flash the client's Windows taskbar button (turns it red/crimson on Win 11 until focused)."""
    if not is_window_valid(hwnd):
        return False
    info = FLASHWINFO()
    info.cbSize = ctypes.sizeof(FLASHWINFO)
    info.hwnd = hwnd
    if continuous:
        info.dwFlags = FLASHW_TRAY | FLASHW_TIMERNOFG
        info.uCount = 0
    else:
        # Flashing N times with FLASHW_TIMERNOFG leaves Win 11 taskbar button solid red until clicked
        info.dwFlags = FLASHW_TRAY | FLASHW_TIMERNOFG
        info.uCount = max(1, int(count))
    info.dwTimeout = 0
    return bool(user32.FlashWindowEx(ctypes.byref(info)))


def stop_flash_taskbar(hwnd: int) -> bool:
    if not is_window_valid(hwnd):
        return False
    info = FLASHWINFO()
    info.cbSize = ctypes.sizeof(FLASHWINFO)
    info.hwnd = hwnd
    info.dwFlags = FLASHW_STOP
    info.uCount = 0
    info.dwTimeout = 0
    return bool(user32.FlashWindowEx(ctypes.byref(info)))


def focus_window(hwnd: int) -> bool:
    """Bring the specified RS3 window cleanly to the foreground."""
    if not is_window_valid(hwnd):
        return False
    try:
        if is_window_minimized(hwnd):
            user32.ShowWindow(hwnd, SW_RESTORE)
        fg = user32.GetForegroundWindow()
        cur_tid = kernel32.GetCurrentThreadId()
        fg_tid = user32.GetWindowThreadProcessId(fg, None) if fg else 0
        target_tid = user32.GetWindowThreadProcessId(hwnd, None)

        attached_fg = False
        attached_target = False
        if fg_tid and fg_tid != cur_tid:
            attached_fg = bool(user32.AttachThreadInput(cur_tid, fg_tid, True))
        if target_tid and target_tid != cur_tid:
            attached_target = bool(user32.AttachThreadInput(cur_tid, target_tid, True))

        try:
            user32.BringWindowToTop(hwnd)
            user32.SetForegroundWindow(hwnd)
        finally:
            if attached_target:
                user32.AttachThreadInput(cur_tid, target_tid, False)
            if attached_fg:
                user32.AttachThreadInput(cur_tid, fg_tid, False)
        return True
    except Exception:
        try:
            user32.SetForegroundWindow(hwnd)
            return True
        except Exception:
            return False


class TaskbarProgressHelper:
    """Optional ITaskbarList3 helper to set TBPF_ERROR (red taskbar fill) on an HWND."""

    def __init__(self) -> None:
        self._tb = None
        self._initialized = False

    def _ensure_init(self) -> bool:
        if self._initialized:
            return self._tb is not None
        self._initialized = True
        try:
            import comtypes
            from comtypes import COMMETHOD, GUID, HRESULT, IUnknown

            class ITaskbarList(IUnknown):
                _iid_ = GUID("{56FDF342-FD6D-11d0-958A-006097C9A090}")
                _methods_ = [
                    COMMETHOD([], HRESULT, "HrInit"),
                    COMMETHOD([], HRESULT, "AddTab", (["in"], wintypes.HWND, "hwnd")),
                    COMMETHOD([], HRESULT, "DeleteTab", (["in"], wintypes.HWND, "hwnd")),
                    COMMETHOD([], HRESULT, "ActivateTab", (["in"], wintypes.HWND, "hwnd")),
                    COMMETHOD([], HRESULT, "SetActiveAlt", (["in"], wintypes.HWND, "hwnd")),
                ]

            class ITaskbarList2(ITaskbarList):
                _iid_ = GUID("{602D4995-B13A-429b-A66E-1935E44F4317}")
                _methods_ = [
                    COMMETHOD(
                        [],
                        HRESULT,
                        "MarkFullscreenWindow",
                        (["in"], wintypes.HWND, "hwnd"),
                        (["in"], wintypes.BOOL, "fFullscreen"),
                    ),
                ]

            class ITaskbarList3(ITaskbarList2):
                _iid_ = GUID("{EA1AFB91-9E28-4B86-90E9-9E9F8A5EEFAF}")
                _methods_ = [
                    COMMETHOD(
                        [],
                        HRESULT,
                        "SetProgressValue",
                        (["in"], wintypes.HWND, "hwnd"),
                        (["in"], ctypes.c_ulonglong, "ullCompleted"),
                        (["in"], ctypes.c_ulonglong, "ullTotal"),
                    ),
                    COMMETHOD(
                        [],
                        HRESULT,
                        "SetProgressState",
                        (["in"], wintypes.HWND, "hwnd"),
                        (["in"], ctypes.c_int, "tbpFlags"),
                    ),
                ]

            try:
                comtypes.CoInitialize()
            except Exception:
                pass
            clsid = GUID("{56FDF344-FD6D-11d0-958A-006097C9A090}")
            tb = comtypes.CoCreateInstance(clsid, interface=ITaskbarList3)
            tb.HrInit()
            self._tb = tb
            return True
        except Exception:
            self._tb = None
            return False

    def set_red(self, hwnd: int) -> bool:
        if not is_window_valid(hwnd) or not self._ensure_init():
            return False
        try:
            self._tb.SetProgressValue(hwnd, 100, 100)
            self._tb.SetProgressState(hwnd, TBPF_ERROR)
            return True
        except Exception:
            return False

    def clear(self, hwnd: int) -> bool:
        if not is_window_valid(hwnd) or not self._ensure_init():
            return False
        try:
            self._tb.SetProgressState(hwnd, TBPF_NOPROGRESS)
            return True
        except Exception:
            return False


def capture_window_printwindow(hwnd: int) -> Optional[np.ndarray]:
    """Capture a window via PrintWindow(PW_RENDERFULLCONTENT). Returns BGRA numpy array or None."""
    if not is_window_valid(hwnd) or is_window_minimized(hwnd):
        return None
    w, h = get_window_size(hwnd)
    if w < 16 or h < 16:
        return None

    hwnd_dc = user32.GetWindowDC(hwnd)
    if not hwnd_dc:
        return None
    mem_dc = gdi32.CreateCompatibleDC(hwnd_dc)
    bmp = gdi32.CreateCompatibleBitmap(hwnd_dc, w, h)
    old_obj = gdi32.SelectObject(mem_dc, bmp)
    try:
        ok = user32.PrintWindow(hwnd, mem_dc, PW_RENDERFULLCONTENT)
        if not ok:
            ok = user32.PrintWindow(hwnd, mem_dc, 0)
        if not ok:
            return None

        bmi = BITMAPINFO()
        bmi.bmiHeader.biSize = ctypes.sizeof(BITMAPINFOHEADER)
        bmi.bmiHeader.biWidth = w
        bmi.bmiHeader.biHeight = -h  # top-down
        bmi.bmiHeader.biPlanes = 1
        bmi.bmiHeader.biBitCount = 32
        bmi.bmiHeader.biCompression = BI_RGB

        buf = np.empty((h, w, 4), dtype=np.uint8)
        lines = gdi32.GetDIBits(
            mem_dc, bmp, 0, h, buf.ctypes.data_as(ctypes.c_void_p), ctypes.byref(bmi), DIB_RGB_COLORS
        )
        if lines != h:
            return None
        return buf
    finally:
        gdi32.SelectObject(mem_dc, old_obj)
        gdi32.DeleteObject(bmp)
        gdi32.DeleteDC(mem_dc)
        user32.ReleaseDC(hwnd, hwnd_dc)


class GlobalHotkeyListener:
    """Win32 RegisterHotKey listener running on a lightweight message-loop thread."""

    def __init__(self, on_pressed: Callable[[], None]) -> None:
        self._on_pressed = on_pressed
        self._thread: Optional[threading.Thread] = None
        self._tid: int = 0
        self._stop_evt = threading.Event()
        self._hotkey_name = "None"
        self.registered_ok = False
        self.last_error = ""

    def start(self, hotkey_name: str) -> None:
        self.stop()
        self._hotkey_name = hotkey_name
        if not hotkey_name or hotkey_name == "None" or hotkey_name not in HOTKEY_OPTIONS:
            self.registered_ok = False
            self.last_error = ""
            return
        mods, vk = HOTKEY_OPTIONS[hotkey_name]
        if vk == 0:
            return
        self._stop_evt.clear()
        ready_evt = threading.Event()
        self._thread = threading.Thread(
            target=self._loop, args=(mods, vk, ready_evt), name="RS3GlobalHotkey", daemon=True
        )
        self._thread.start()
        ready_evt.wait(timeout=1.0)

    def stop(self) -> None:
        self._stop_evt.set()
        if self._tid:
            try:
                user32.PostThreadMessageW(self._tid, WM_QUIT, 0, 0)
            except Exception:
                pass
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=1.0)
        self._thread = None
        self._tid = 0
        self.registered_ok = False

    def _loop(self, mods: int, vk: int, ready_evt: threading.Event) -> None:
        self._tid = int(kernel32.GetCurrentThreadId())
        hk_id = 101
        ok = bool(user32.RegisterHotKey(None, hk_id, mods | MOD_NOREPEAT, vk))
        self.registered_ok = ok
        if not ok:
            self.last_error = f"Hotkey {self._hotkey_name} already used by another app"
            ready_evt.set()
            return
        self.last_error = ""
        ready_evt.set()

        msg = wintypes.MSG()
        try:
            while not self._stop_evt.is_set():
                ret = user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
                if ret <= 0:
                    break
                if msg.message == WM_HOTKEY and msg.wParam == hk_id:
                    try:
                        self._on_pressed()
                    except Exception:
                        pass
        finally:
            try:
                user32.UnregisterHotKey(None, hk_id)
            except Exception:
                pass


_STARTUP_REG_PATH = r"Software\Microsoft\Windows\CurrentVersion\Run"
_STARTUP_VAL_NAME = "RS3AlertWatcher"
_MUTEX_NAME = "Local\\RS3MultiClientAlertWatcher_SingleInstance"
_SHOW_EVENT_NAME = "Local\\RS3MultiClientAlertWatcher_ShowWindow"
ERROR_ALREADY_EXISTS = 183
EVENT_MODIFY_STATE = 0x0002
WAIT_OBJECT_0 = 0x00000000


class SingleInstanceGuard:
    """Ensures strictly one running instance via Win32 Named Mutex + Show-Existing Event."""

    def __init__(self) -> None:
        self._mutex = None
        self._show_event = None
        self._stop_evt = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self.is_primary = False

    def acquire_or_signal_existing(self) -> bool:
        """
        Returns True if this process is the primary (first) instance.
        Returns False if another instance is already running (and signals it to show itself).
        """
        kernel32.CreateMutexW.restype = wintypes.HANDLE
        kernel32.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
        kernel32.GetLastError.restype = wintypes.DWORD
        kernel32.CreateEventW.restype = wintypes.HANDLE
        kernel32.CreateEventW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR]
        kernel32.OpenEventW.restype = wintypes.HANDLE
        kernel32.OpenEventW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
        kernel32.SetEvent.argtypes = [wintypes.HANDLE]
        kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        kernel32.WaitForSingleObject.restype = wintypes.DWORD
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]

        self._mutex = kernel32.CreateMutexW(None, False, _MUTEX_NAME)
        last_err = int(kernel32.GetLastError())
        if not self._mutex or last_err == ERROR_ALREADY_EXISTS:
            # Signal already-running instance to pop up to foreground
            ev = kernel32.OpenEventW(EVENT_MODIFY_STATE, False, _SHOW_EVENT_NAME)
            if ev:
                kernel32.SetEvent(ev)
                kernel32.CloseHandle(ev)
            if self._mutex:
                kernel32.CloseHandle(self._mutex)
                self._mutex = None
            self.is_primary = False
            return False

        self._show_event = kernel32.CreateEventW(None, False, False, _SHOW_EVENT_NAME)
        self.is_primary = True
        return True

    def start_show_listener(self, on_show_requested: Callable[[], None]) -> None:
        if not self.is_primary or not self._show_event:
            return
        self._stop_evt.clear()

        def _wait_loop():
            while not self._stop_evt.is_set() and self._show_event:
                res = int(kernel32.WaitForSingleObject(self._show_event, 300))
                if res == WAIT_OBJECT_0 and not self._stop_evt.is_set():
                    try:
                        on_show_requested()
                    except Exception:
                        pass

        self._thread = threading.Thread(target=_wait_loop, name="RS3SingleInstanceWatch", daemon=True)
        self._thread.start()

    def release(self) -> None:
        self._stop_evt.set()
        if self._show_event:
            try:
                kernel32.SetEvent(self._show_event)
            except Exception:
                pass
            if self._thread is not None and self._thread.is_alive():
                self._thread.join(timeout=0.8)
            try:
                kernel32.CloseHandle(self._show_event)
            except Exception:
                pass
            self._show_event = None
        if self._mutex:
            try:
                kernel32.CloseHandle(self._mutex)
            except Exception:
                pass
            self._mutex = None


def is_autostart_enabled() -> bool:
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _STARTUP_REG_PATH, 0, winreg.KEY_READ) as key:
            val, _ = winreg.QueryValueEx(key, _STARTUP_VAL_NAME)
            return bool(val)
    except Exception:
        return False


def set_autostart_enabled(enabled: bool, pythonw_path: str, app_py_path: str) -> bool:
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _STARTUP_REG_PATH, 0, winreg.KEY_SET_VALUE) as key:
            if enabled:
                cmd = f'"{pythonw_path}" "{app_py_path}" --minimized'
                winreg.SetValueEx(key, _STARTUP_VAL_NAME, 0, winreg.REG_SZ, cmd)
            else:
                try:
                    winreg.DeleteValue(key, _STARTUP_VAL_NAME)
                except FileNotFoundError:
                    pass
        return True
    except Exception:
        return False
