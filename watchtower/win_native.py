"""Pure Win32 OS primitives for RS3 Watchtower (no AttachThreadInput, no PrintWindow, no synthetic input)."""

from __future__ import annotations

import ctypes
from ctypes import wintypes
from dataclasses import dataclass
import os
import threading
import time
from typing import Callable, Dict, List, Optional, Tuple

user32 = ctypes.windll.user32
kernel32 = ctypes.windll.kernel32
dwmapi = ctypes.windll.dwmapi

# FlashWindowEx flags
FLASHW_STOP = 0x00000000
FLASHW_TRAY = 0x00000002
FLASHW_TIMERNOFG = 0x0000000C

# ShowWindow
SW_RESTORE = 9

# Window styles
GWL_EXSTYLE = -20
WS_EX_TOOLWINDOW = 0x00000080

# Process query
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000

# ITaskbarList3
TBPF_NOPROGRESS = 0x0
TBPF_ERROR = 0x4

# Hotkey modifiers & messages
MOD_ALT = 0x0001
MOD_CONTROL = 0x0002
MOD_SHIFT = 0x0004
MOD_NOREPEAT = 0x4000
WM_HOTKEY = 0x0312
WM_QUIT = 0x0012
WM_USER = 0x0400
WM_USER_RELOAD_HOTKEYS = WM_USER + 17

HOTKEY_OPTIONS: Dict[str, Tuple[int, int]] = {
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

# DWM Thumbnail properties
DWM_TNP_RECTDESTINATION = 0x00000001
DWM_TNP_OPACITY = 0x00000004
DWM_TNP_VISIBLE = 0x00000008
DWM_TNP_SOURCECLIENTAREAONLY = 0x00000010


class FLASHWINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.UINT),
        ("hwnd", wintypes.HWND),
        ("dwFlags", wintypes.DWORD),
        ("uCount", wintypes.UINT),
        ("dwTimeout", wintypes.DWORD),
    ]


class LASTINPUTINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.UINT),
        ("dwTime", wintypes.DWORD),
    ]


class DWM_THUMBNAIL_PROPERTIES(ctypes.Structure):
    _fields_ = [
        ("dwFlags", wintypes.DWORD),
        ("rcDestination", wintypes.RECT),
        ("rcSource", wintypes.RECT),
        ("opacity", ctypes.c_ubyte),
        ("fVisible", wintypes.BOOL),
        ("fSourceClientAreaOnly", wintypes.BOOL),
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
user32.ShowWindowAsync.argtypes = [wintypes.HWND, ctypes.c_int]
user32.ShowWindowAsync.restype = wintypes.BOOL
user32.SetForegroundWindow.argtypes = [wintypes.HWND]
user32.SetForegroundWindow.restype = wintypes.BOOL
user32.AllowSetForegroundWindow.argtypes = [wintypes.DWORD]
user32.AllowSetForegroundWindow.restype = wintypes.BOOL
user32.GetLastInputInfo.argtypes = [ctypes.POINTER(LASTINPUTINFO)]
user32.GetLastInputInfo.restype = wintypes.BOOL
user32.GetAsyncKeyState.argtypes = [ctypes.c_int]
user32.GetAsyncKeyState.restype = ctypes.c_short
user32.GetDoubleClickTime.restype = wintypes.UINT

kernel32.GetTickCount.restype = wintypes.DWORD
kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
kernel32.OpenProcess.restype = wintypes.HANDLE
kernel32.QueryFullProcessImageNameW.argtypes = [
    wintypes.HANDLE,
    wintypes.DWORD,
    wintypes.LPWSTR,
    ctypes.POINTER(wintypes.DWORD),
]
kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
kernel32.GetProcessTimes.argtypes = [
    wintypes.HANDLE,
    ctypes.POINTER(wintypes.FILETIME),
    ctypes.POINTER(wintypes.FILETIME),
    ctypes.POINTER(wintypes.FILETIME),
    ctypes.POINTER(wintypes.FILETIME),
]
kernel32.GetProcessTimes.restype = wintypes.BOOL
kernel32.CloseHandle.argtypes = [wintypes.HANDLE]


def set_per_monitor_v2_dpi() -> None:
    """Enable Per-Monitor-V2 DPI awareness before creating any window."""
    try:
        # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = -4
        user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
        return
    except Exception:
        pass
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        pass


def get_foreground_hwnd() -> int:
    return int(user32.GetForegroundWindow() or 0)


def get_cursor_pos() -> Tuple[int, int]:
    pt = wintypes.POINT()
    if user32.GetCursorPos(ctypes.byref(pt)):
        return (int(pt.x), int(pt.y))
    return (0, 0)


def get_last_input_age_sec() -> float:
    """Seconds since the last real mouse or keyboard input anywhere on Windows."""
    lii = LASTINPUTINFO()
    lii.cbSize = ctypes.sizeof(LASTINPUTINFO)
    if not user32.GetLastInputInfo(ctypes.byref(lii)):
        return 0.0
    now_tick = int(kernel32.GetTickCount())
    # Handle 32-bit unsigned wraparound cleanly
    diff_ms = (now_tick - int(lii.dwTime)) & 0xFFFFFFFF
    return diff_ms / 1000.0


def is_key_down(vk: int) -> bool:
    return bool(user32.GetAsyncKeyState(vk) & 0x8000)


def is_window_valid(hwnd: int) -> bool:
    return bool(hwnd and user32.IsWindow(hwnd))


def is_window_minimized(hwnd: int) -> bool:
    return bool(hwnd and user32.IsIconic(hwnd))


def get_window_size(hwnd: int) -> Tuple[int, int]:
    rect = wintypes.RECT()
    if not user32.GetWindowRect(hwnd, ctypes.byref(rect)):
        return (0, 0)
    return (max(0, rect.right - rect.left), max(0, rect.bottom - rect.top))


def get_double_click_ms() -> int:
    try:
        return max(200, min(1000, int(user32.GetDoubleClickTime())))
    except Exception:
        return 500


def allow_foreground_for_pid(pid: int) -> bool:
    try:
        return bool(user32.AllowSetForegroundWindow(int(pid)))
    except Exception:
        return False


def _query_process_name_and_ctime(pid: int) -> Tuple[str, int]:
    """Fast Win32 lookup of process basename and creation FILETIME (avoids psutil scan)."""
    hproc = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
    if not hproc:
        return ("", 0)
    try:
        size = wintypes.DWORD(512)
        buf = ctypes.create_unicode_buffer(512)
        name = ""
        if kernel32.QueryFullProcessImageNameW(hproc, 0, buf, ctypes.byref(size)):
            name = os.path.basename(buf.value)
        c_ft = wintypes.FILETIME()
        e_ft = wintypes.FILETIME()
        k_ft = wintypes.FILETIME()
        u_ft = wintypes.FILETIME()
        ctime = 0
        if kernel32.GetProcessTimes(
            hproc, ctypes.byref(c_ft), ctypes.byref(e_ft), ctypes.byref(k_ft), ctypes.byref(u_ft)
        ):
            ctime = (int(c_ft.dwHighDateTime) << 32) | int(c_ft.dwLowDateTime)
        return (name, ctime)
    finally:
        kernel32.CloseHandle(hproc)


@dataclass(frozen=True)
class RSClientWindow:
    hwnd: int
    pid: int
    process_name: str
    title: str
    create_time: int


def find_rs3_windows(process_filter: str = "rs2client") -> List[RSClientWindow]:
    """Enumerate visible top-level windows first, then query only matching PIDs."""
    target_sub = process_filter.strip().lower()
    pid_cache: Dict[int, Tuple[str, int]] = {}
    found: List[RSClientWindow] = []
    EnumWindowsProc = ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)

    def callback(hwnd, _lparam):
        if not user32.IsWindowVisible(hwnd):
            return True
        ex_style = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
        if ex_style & WS_EX_TOOLWINDOW:
            return True
        w, h = get_window_size(hwnd)
        if w < 100 or h < 100:
            return True
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        p_val = int(pid.value)
        if p_val not in pid_cache:
            pid_cache[p_val] = _query_process_name_and_ctime(p_val)
        pname, ctime = pid_cache[p_val]
        if not pname or (target_sub and target_sub not in pname.lower()):
            return True
        length = user32.GetWindowTextLengthW(hwnd)
        buf = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, buf, length + 1)
        title = buf.value.strip() or "RuneScape"
        found.append(
            RSClientWindow(
                hwnd=int(hwnd),
                pid=p_val,
                process_name=pname,
                title=title,
                create_time=ctime,
            )
        )
        return True

    user32.EnumWindows(EnumWindowsProc(callback), 0)

    by_pid: Dict[int, Tuple[int, RSClientWindow]] = {}
    for item in found:
        w, h = get_window_size(item.hwnd)
        area = w * h
        if item.pid not in by_pid or area > by_pid[item.pid][0]:
            by_pid[item.pid] = (area, item)

    clients = [pair[1] for pair in by_pid.values()]
    clients.sort(key=lambda c: (c.create_time, c.pid, c.hwnd))
    return clients


def focus_client_safe(hwnd: int) -> bool:
    """
    TOS-safe Win32 focus switch (no AttachThreadInput, no synthetic keys).
    Must be called directly inside the input handler (WM_LBUTTONUP / WM_HOTKEY) or after AllowSetForegroundWindow.
    """
    if not is_window_valid(hwnd):
        return False
    if is_window_minimized(hwnd):
        user32.ShowWindowAsync(hwnd, SW_RESTORE)
    ok = bool(user32.SetForegroundWindow(hwnd))
    if ok or get_foreground_hwnd() == hwnd:
        return True
    # Retry once with SwitchToThisWindow (standard Win32 alt-tab equivalent)
    try:
        user32.SwitchToThisWindow(wintypes.HWND(hwnd), wintypes.BOOL(True))
    except Exception:
        pass
    if get_foreground_hwnd() == hwnd:
        return True
    # Last resort: highlight taskbar so user sees it immediately
    flash_taskbar(hwnd, count=1, continuous=False)
    return False


def flash_taskbar(hwnd: int, count: int = 1, continuous: bool = False) -> bool:
    if not is_window_valid(hwnd):
        return False
    info = FLASHWINFO()
    info.cbSize = ctypes.sizeof(FLASHWINFO)
    info.hwnd = hwnd
    info.dwFlags = FLASHW_TRAY | FLASHW_TIMERNOFG
    info.uCount = 0 if continuous else max(1, int(count))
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


class TaskbarProgressHelper:
    """ITaskbarList3 helper for optional TBPF_ERROR solid red taskbar fill."""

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


class GlobalHotkeyManager:
    """Multi-hotkey Win32 RegisterHotKey manager (executes callbacks on hotkey thread for focus rights)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._bindings: Dict[int, Tuple[int, int, Callable[[], None]]] = {}
        self._registered_ids: set[int] = set()
        self._thread: Optional[threading.Thread] = None
        self._tid: int = 0
        self._stop_evt = threading.Event()
        self.errors: Dict[int, str] = {}

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_evt.clear()
        ready = threading.Event()
        self._thread = threading.Thread(target=self._loop, args=(ready,), name="WatchtowerHotkeys", daemon=True)
        self._thread.start()
        ready.wait(timeout=1.0)

    def set_hotkey(self, hk_id: int, name: str, callback: Callable[[], None]) -> None:
        with self._lock:
            if not name or name == "None" or name not in HOTKEY_OPTIONS:
                self._bindings.pop(hk_id, None)
            else:
                mods, vk = HOTKEY_OPTIONS[name]
                if vk == 0:
                    self._bindings.pop(hk_id, None)
                else:
                    self._bindings[hk_id] = (mods, vk, callback)
        self._notify_reload()

    def set_raw_hotkey(self, hk_id: int, mods: int, vk: int, callback: Optional[Callable[[], None]]) -> None:
        with self._lock:
            if callback is None or vk == 0:
                self._bindings.pop(hk_id, None)
            else:
                self._bindings[hk_id] = (mods, vk, callback)
        self._notify_reload()

    def _notify_reload(self) -> None:
        if self._tid:
            try:
                user32.PostThreadMessageW(self._tid, WM_USER_RELOAD_HOTKEYS, 0, 0)
            except Exception:
                pass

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

    def _sync_registrations(self) -> None:
        for old_id in list(self._registered_ids):
            try:
                user32.UnregisterHotKey(None, old_id)
            except Exception:
                pass
        self._registered_ids.clear()
        self.errors.clear()

        with self._lock:
            items = list(self._bindings.items())
        for hk_id, (mods, vk, _cb) in items:
            ok = bool(user32.RegisterHotKey(None, hk_id, mods | MOD_NOREPEAT, vk))
            if ok:
                self._registered_ids.add(hk_id)
            else:
                self.errors[hk_id] = f"Hotkey id={hk_id} already in use"

    def _loop(self, ready: threading.Event) -> None:
        self._tid = int(kernel32.GetCurrentThreadId())
        # Force message queue creation before signalling ready
        msg = wintypes.MSG()
        user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 0)
        self._sync_registrations()
        ready.set()

        try:
            while not self._stop_evt.is_set():
                ret = user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
                if ret <= 0:
                    break
                if msg.message == WM_USER_RELOAD_HOTKEYS:
                    self._sync_registrations()
                elif msg.message == WM_HOTKEY:
                    hk_id = int(msg.wParam)
                    with self._lock:
                        entry = self._bindings.get(hk_id)
                    if entry is not None:
                        try:
                            entry[2]()
                        except Exception:
                            pass
        finally:
            for old_id in list(self._registered_ids):
                try:
                    user32.UnregisterHotKey(None, old_id)
                except Exception:
                    pass
            self._registered_ids.clear()


# Shared Single-Instance Mutex (same name as v1 so v1 and v2 cannot collide)
_MUTEX_NAME = "Local\\RS3MultiClientAlertWatcher_SingleInstance"
_SHOW_EVENT_NAME = "Local\\RS3MultiClientAlertWatcher_ShowWindow"
ERROR_ALREADY_EXISTS = 183
EVENT_MODIFY_STATE = 0x0002
WAIT_OBJECT_0 = 0x00000000


class SingleInstanceGuard:
    """Strictly one Watchtower instance via Win32 Named Mutex + Show-Existing Event."""

    def __init__(self) -> None:
        self._mutex = None
        self._show_event = None
        self._stop_evt = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self.is_primary = False

    def acquire_or_signal_existing(self) -> bool:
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

        self._mutex = kernel32.CreateMutexW(None, False, _MUTEX_NAME)
        last_err = int(kernel32.GetLastError())
        if not self._mutex or last_err == ERROR_ALREADY_EXISTS:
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

        self._thread = threading.Thread(target=_wait_loop, name="WatchtowerSingleInst", daemon=True)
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


_STARTUP_REG_PATH = r"Software\Microsoft\Windows\CurrentVersion\Run"
_STARTUP_VAL_NAME = "RS3AlertWatcher"


def is_autostart_enabled() -> bool:
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _STARTUP_REG_PATH, 0, winreg.KEY_READ) as key:
            val, _ = winreg.QueryValueEx(key, _STARTUP_VAL_NAME)
            return bool(val)
    except Exception:
        return False


def set_autostart_enabled(enabled: bool, pythonw_path: str, script_path: str) -> bool:
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _STARTUP_REG_PATH, 0, winreg.KEY_SET_VALUE) as key:
            if enabled:
                cmd = f'"{pythonw_path}" "{script_path}" --minimized'
                winreg.SetValueEx(key, _STARTUP_VAL_NAME, 0, winreg.REG_SZ, cmd)
            else:
                try:
                    winreg.DeleteValue(key, _STARTUP_VAL_NAME)
                except FileNotFoundError:
                    pass
        return True
    except Exception:
        return False


class DwmThumbnail:
    """Wrapper for DwmRegisterThumbnail (GPU-accelerated live preview onto a non-layered HWND)."""

    def __init__(self, dest_hwnd: int, src_hwnd: int) -> None:
        self.dest_hwnd = int(dest_hwnd)
        self.src_hwnd = int(src_hwnd)
        self._handle = ctypes.c_void_p(0)

    def register(self) -> bool:
        try:
            dwmapi.DwmRegisterThumbnail.argtypes = [
                wintypes.HWND,
                wintypes.HWND,
                ctypes.POINTER(ctypes.c_void_p),
            ]
            dwmapi.DwmRegisterThumbnail.restype = ctypes.HRESULT
            hr = dwmapi.DwmRegisterThumbnail(self.dest_hwnd, self.src_hwnd, ctypes.byref(self._handle))
            return hr == 0 and bool(self._handle.value)
        except Exception:
            return False

    def update(self, left: int, top: int, right: int, bottom: int, opacity: int = 255) -> bool:
        if not self._handle.value:
            return False
        try:
            props = DWM_THUMBNAIL_PROPERTIES()
            props.dwFlags = (
                DWM_TNP_RECTDESTINATION
                | DWM_TNP_OPACITY
                | DWM_TNP_VISIBLE
                | DWM_TNP_SOURCECLIENTAREAONLY
            )
            props.rcDestination = wintypes.RECT(int(left), int(top), int(right), int(bottom))
            props.opacity = max(0, min(255, int(opacity)))
            props.fVisible = True
            props.fSourceClientAreaOnly = True
            dwmapi.DwmUpdateThumbnailProperties.argtypes = [
                ctypes.c_void_p,
                ctypes.POINTER(DWM_THUMBNAIL_PROPERTIES),
            ]
            dwmapi.DwmUpdateThumbnailProperties.restype = ctypes.HRESULT
            return dwmapi.DwmUpdateThumbnailProperties(self._handle, ctypes.byref(props)) == 0
        except Exception:
            return False

    def unregister(self) -> None:
        if self._handle.value:
            try:
                dwmapi.DwmUnregisterThumbnail.argtypes = [ctypes.c_void_p]
                dwmapi.DwmUnregisterThumbnail(self._handle)
            except Exception:
                pass
            self._handle = ctypes.c_void_p(0)
