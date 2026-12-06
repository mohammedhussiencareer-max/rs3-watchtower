"""Pure Win32 zero-focus overlays (Pillow + UpdateLayeredWindow) & DWM GPU Hover Peek / Wall."""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import os
import queue
import threading
import time
from dataclasses import dataclass
from typing import Callable, Dict, List, Optional, Tuple

from PIL import Image, ImageDraw, ImageFont

from watchtower.events import ALERT_META, AlertItem, AlertKind
from watchtower.store import get_logger
from watchtower.win_native import (
    DwmThumbnail,
    get_cursor_pos,
    get_double_click_ms,
    is_key_down,
    is_window_minimized,
    is_window_valid,
)

LOG = get_logger("watchtower.overlay")

user32 = ctypes.windll.user32
gdi32 = ctypes.windll.gdi32
kernel32 = ctypes.windll.kernel32

# Win32 Constants
WS_POPUP = 0x80000000
WS_VISIBLE = 0x10000000
WS_EX_TOPMOST = 0x00000008
WS_EX_TRANSPARENT = 0x00000020
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_LAYERED = 0x00080000
WS_EX_NOACTIVATE = 0x08000000

SW_HIDE = 0
SW_SHOWNOACTIVATE = 4
SWP_NOSIZE = 0x0001
SWP_NOMOVE = 0x0002
SWP_NOZORDER = 0x0004
SWP_NOACTIVATE = 0x0010
SWP_SHOWWINDOW = 0x0040
HWND_TOPMOST = -1

WM_DESTROY = 0x0002
WM_PAINT = 0x000F
WM_MOUSEACTIVATE = 0x0021
WM_TIMER = 0x0113
WM_MOUSEMOVE = 0x0200
WM_LBUTTONDOWN = 0x0201
WM_LBUTTONUP = 0x0202
WM_RBUTTONUP = 0x0205
WM_MOUSELEAVE = 0x02A3
WM_QUIT = 0x0012
WM_USER_SYNC = 0x0400 + 41
WM_USER_TOGGLE_WALL = 0x0400 + 42

MA_NOACTIVATE = 3
ULW_ALPHA = 0x00000002
AC_SRC_OVER = 0x00
AC_SRC_ALPHA = 0x01
BI_RGB = 0
DIB_RGB_COLORS = 0
TME_LEAVE = 0x00000002
CS_HREDRAW = 0x0002
CS_VREDRAW = 0x0001
IDC_ARROW = 32512
IDC_HAND = 32649
VK_MENU = 0x12
VK_ESCAPE = 0x1B

WNDPROC = ctypes.WINFUNCTYPE(ctypes.c_longlong, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)


class WNDCLASSEXW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.UINT),
        ("style", wintypes.UINT),
        ("lpfnWndProc", WNDPROC),
        ("cbClsExtra", ctypes.c_int),
        ("cbWndExtra", ctypes.c_int),
        ("hInstance", wintypes.HINSTANCE),
        ("hIcon", wintypes.HICON),
        ("hCursor", wintypes.HANDLE),
        ("hbrBackground", wintypes.HBRUSH),
        ("lpszMenuName", wintypes.LPCWSTR),
        ("lpszClassName", wintypes.LPCWSTR),
        ("hIconSm", wintypes.HICON),
    ]


class BLENDFUNCTION(ctypes.Structure):
    _fields_ = [
        ("BlendOp", ctypes.c_ubyte),
        ("BlendFlags", ctypes.c_ubyte),
        ("SourceConstantAlpha", ctypes.c_ubyte),
        ("AlphaFormat", ctypes.c_ubyte),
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


class TRACKMOUSEEVENT(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("hwndTrack", wintypes.HWND),
        ("dwHoverTime", wintypes.DWORD),
    ]


class PAINTSTRUCT(ctypes.Structure):
    _fields_ = [
        ("hdc", wintypes.HDC),
        ("fErase", wintypes.BOOL),
        ("rcPaint", wintypes.RECT),
        ("fRestore", wintypes.BOOL),
        ("fIncUpdate", wintypes.BOOL),
        ("rgbReserved", ctypes.c_ubyte * 32),
    ]


user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
user32.DefWindowProcW.restype = ctypes.c_longlong
user32.CreateWindowExW.argtypes = [
    wintypes.DWORD,
    wintypes.LPCWSTR,
    wintypes.LPCWSTR,
    wintypes.DWORD,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    wintypes.HWND,
    wintypes.HMENU,
    wintypes.HINSTANCE,
    wintypes.LPVOID,
]
user32.CreateWindowExW.restype = wintypes.HWND
user32.GetDC.argtypes = [wintypes.HWND]
user32.GetDC.restype = wintypes.HDC
user32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
user32.ReleaseDC.restype = ctypes.c_int
user32.BeginPaint.argtypes = [wintypes.HWND, ctypes.POINTER(PAINTSTRUCT)]
user32.BeginPaint.restype = wintypes.HDC
user32.EndPaint.argtypes = [wintypes.HWND, ctypes.POINTER(PAINTSTRUCT)]
user32.EndPaint.restype = wintypes.BOOL
user32.DrawTextW.argtypes = [wintypes.HDC, wintypes.LPCWSTR, ctypes.c_int, ctypes.POINTER(wintypes.RECT), wintypes.UINT]
user32.DrawTextW.restype = ctypes.c_int
user32.InvalidateRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT), wintypes.BOOL]
user32.InvalidateRect.restype = wintypes.BOOL
user32.ShowWindowAsync.argtypes = [wintypes.HWND, ctypes.c_int]
user32.ShowWindowAsync.restype = wintypes.BOOL
user32.DestroyWindow.argtypes = [wintypes.HWND]
user32.DestroyWindow.restype = wintypes.BOOL
user32.SetCapture.argtypes = [wintypes.HWND]
user32.SetCapture.restype = wintypes.HWND
user32.ReleaseCapture.restype = wintypes.BOOL
user32.SetTimer.argtypes = [wintypes.HWND, ctypes.c_size_t, wintypes.UINT, ctypes.c_void_p]
user32.SetTimer.restype = ctypes.c_size_t
user32.LoadCursorW.argtypes = [wintypes.HINSTANCE, ctypes.c_void_p]
user32.LoadCursorW.restype = wintypes.HANDLE
user32.UpdateLayeredWindow.argtypes = [
    wintypes.HWND,
    wintypes.HDC,
    ctypes.POINTER(wintypes.POINT),
    ctypes.POINTER(wintypes.SIZE),
    wintypes.HDC,
    ctypes.POINTER(wintypes.POINT),
    wintypes.COLORREF,
    ctypes.POINTER(BLENDFUNCTION),
    wintypes.DWORD,
]
user32.UpdateLayeredWindow.restype = wintypes.BOOL
user32.SetWindowPos.argtypes = [
    wintypes.HWND,
    wintypes.HWND,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    wintypes.UINT,
]
user32.TrackMouseEvent.argtypes = [ctypes.POINTER(TRACKMOUSEEVENT)]

gdi32.CreateCompatibleDC.argtypes = [wintypes.HDC]
gdi32.CreateCompatibleDC.restype = wintypes.HDC
gdi32.DeleteDC.argtypes = [wintypes.HDC]
gdi32.DeleteDC.restype = wintypes.BOOL
gdi32.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
gdi32.SelectObject.restype = wintypes.HGDIOBJ
gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
gdi32.DeleteObject.restype = wintypes.BOOL
gdi32.CreateSolidBrush.argtypes = [wintypes.COLORREF]
gdi32.CreateSolidBrush.restype = wintypes.HBRUSH
gdi32.SetBkMode.argtypes = [wintypes.HDC, ctypes.c_int]
gdi32.SetBkMode.restype = ctypes.c_int
gdi32.SetTextColor.argtypes = [wintypes.HDC, wintypes.COLORREF]
gdi32.SetTextColor.restype = wintypes.COLORREF
gdi32.CreateDIBSection.argtypes = [
    wintypes.HDC,
    ctypes.POINTER(BITMAPINFO),
    wintypes.UINT,
    ctypes.POINTER(ctypes.c_void_p),
    wintypes.HANDLE,
    wintypes.DWORD,
]
gdi32.CreateDIBSection.restype = wintypes.HBITMAP
kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
kernel32.GetModuleHandleW.restype = wintypes.HINSTANCE


def _load_font(filename: str, size: int) -> ImageFont.FreeTypeFont:
    p = os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "Fonts", filename)
    try:
        if os.path.isfile(p):
            return ImageFont.truetype(p, size)
    except Exception:
        pass
    try:
        return ImageFont.truetype("segoeui.ttf", size)
    except Exception:
        return ImageFont.load_default()


def _hex_to_rgba(hx: str, alpha: int = 255) -> Tuple[int, int, int, int]:
    h = hx.lstrip("#")
    if len(h) != 6:
        return (108, 155, 234, alpha)
    return (int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16), alpha)


def _upload_pil_to_layered_hwnd(hwnd: int, img: Image.Image, x: int, y: int) -> None:
    """Upload a Pillow RGBA image to a WS_EX_LAYERED HWND with premultiplied alpha."""
    if img.mode != "RGBA":
        img = img.convert("RGBA")
    w, h = img.size
    if w <= 0 or h <= 0:
        return

    # Premultiply RGBA -> BGRA bytes for Win32 UpdateLayeredWindow
    import numpy as np

    arr = np.array(img, dtype=np.uint16)
    alpha = arr[:, :, 3:4]
    rgb_pre = (arr[:, :, :3] * alpha + 127) // 255
    bgra = np.empty((h, w, 4), dtype=np.uint8)
    bgra[:, :, 0] = rgb_pre[:, :, 2]
    bgra[:, :, 1] = rgb_pre[:, :, 1]
    bgra[:, :, 2] = rgb_pre[:, :, 0]
    bgra[:, :, 3] = arr[:, :, 3]
    raw_bytes = bgra.tobytes()

    screen_dc = user32.GetDC(0)
    mem_dc = gdi32.CreateCompatibleDC(screen_dc)
    bmi = BITMAPINFO()
    bmi.bmiHeader.biSize = ctypes.sizeof(BITMAPINFOHEADER)
    bmi.bmiHeader.biWidth = w
    bmi.bmiHeader.biHeight = -h  # top-down
    bmi.bmiHeader.biPlanes = 1
    bmi.bmiHeader.biBitCount = 32
    bmi.bmiHeader.biCompression = BI_RGB

    bits_ptr = ctypes.c_void_p()
    hbmp = gdi32.CreateDIBSection(mem_dc, ctypes.byref(bmi), DIB_RGB_COLORS, ctypes.byref(bits_ptr), None, 0)
    if not hbmp:
        gdi32.DeleteDC(mem_dc)
        user32.ReleaseDC(0, screen_dc)
        return

    old_bmp = gdi32.SelectObject(mem_dc, hbmp)
    try:
        ctypes.memmove(bits_ptr.value, raw_bytes, len(raw_bytes))
        pt_dst = wintypes.POINT(int(x), int(y))
        sz = wintypes.SIZE(w, h)
        pt_src = wintypes.POINT(0, 0)
        blend = BLENDFUNCTION(AC_SRC_OVER, 0, 255, AC_SRC_ALPHA)
        user32.UpdateLayeredWindow(
            hwnd, screen_dc, ctypes.byref(pt_dst), ctypes.byref(sz), mem_dc, ctypes.byref(pt_src), 0, ctypes.byref(blend), ULW_ALPHA
        )
    finally:
        gdi32.SelectObject(mem_dc, old_bmp)
        gdi32.DeleteObject(hbmp)
        gdi32.DeleteDC(mem_dc)
        user32.ReleaseDC(0, screen_dc)


def _signed_loword(lp: int) -> int:
    v = lp & 0xFFFF
    return v - 0x10000 if v >= 0x8000 else v


def _signed_hiword(lp: int) -> int:
    v = (lp >> 16) & 0xFFFF
    return v - 0x10000 if v >= 0x8000 else v


@dataclass
class _ToastEntry:
    toast_id: str
    hwnd: int
    client_name: str
    title: str
    detail: str
    glyph: str
    color_hex: str
    expires_at: float
    swallow_until: float = 0.0  # swallows accidental double-clicks after click!


class WatchtowerOverlays:
    """
    Single Win32 UI thread owning:
    - Watchtower Floating Strip (WM_LBUTTONUP focus, right-click mute, hover -> GPU Peek)
    - Stacked Corner Toasts (double-click swallow guard)
    - Click-through Mouse Cursor Tag (50fps while alerts active)
    - GPU Hover Peek (DwmRegisterThumbnail on non-layered popup)
    - Live GPU Wall (all 5 clients via DwmRegisterThumbnail + temporary Alt+1..5)
    """

    def __init__(
        self,
        engine,
        on_wall_keys: Optional[Callable[[bool], None]] = None,
    ) -> None:
        self.engine = engine
        self._on_wall_keys = on_wall_keys
        self._thread: Optional[threading.Thread] = None
        self._tid: int = 0
        self._stop_evt = threading.Event()
        self._toast_q: "queue.Queue[_ToastEntry]" = queue.Queue()

        self._hinst = kernel32.GetModuleHandleW(None)
        self._font_disp = _load_font("bahnschrift.ttf", 14)
        self._font_disp_sm = _load_font("bahnschrift.ttf", 12)
        self._font_body = _load_font("segoeui.ttf", 12)
        self._font_body_b = _load_font("segoeuib.ttf", 13)

        # Window handles
        self._strip_hwnd = 0
        self._cursor_hwnd = 0
        self._toast_hwnd = 0
        self._peek_hwnd = 0
        self._wall_hwnd = 0

        # Strip state
        self._strip_pos: Tuple[int, int] = (400, 960)
        self._strip_size: Tuple[int, int] = (200, 42)
        self._strip_rects: List[Tuple[int, int, int, int, str, int]] = []  # (x1,y1,x2,y2,cid,hwnd)
        self._dragging = False
        self._drag_off = (0, 0)
        self._down_cid: Optional[str] = None
        self._hover_hwnd: int = 0
        self._hover_rect: Tuple[int, int, int, int] = (0, 0, 0, 0)
        self._tracking_leave = False
        self._strip_visible = False

        # Cursor tag state
        self._cursor_visible = False
        self._cursor_key = ""
        self._cursor_img: Optional[Image.Image] = None

        # Toasts state
        self._toasts: List[_ToastEntry] = []
        self._toast_rects: List[Tuple[int, int, int, int, _ToastEntry]] = []
        self._toast_visible = False
        self._toast_down_id: Optional[str] = None

        # GPU Hover Peek state
        self._peek_thumb: Optional[DwmThumbnail] = None
        self._peek_src_hwnd: int = 0
        self._peek_title: str = ""
        self._peek_visible = False

        # Live GPU Wall state
        self._wall_visible = False
        self._wall_thumbs: List[DwmThumbnail] = []
        self._wall_tiles: List[Tuple[int, int, int, int, int, str, int]] = []  # (x1,y1,x2,y2,hwnd,name,slot)
        self._wall_down_hwnd: int = 0

        # Prevent ctypes GC of WndProcs
        self._procs: List[WNDPROC] = []

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_evt.clear()
        ready = threading.Event()
        self._thread = threading.Thread(target=self._run_thread, args=(ready,), name="WatchtowerWin32UI", daemon=True)
        self._thread.start()
        ready.wait(timeout=2.0)

    def stop(self) -> None:
        self._stop_evt.set()
        if self._tid:
            try:
                user32.PostThreadMessageW(self._tid, WM_QUIT, 0, 0)
            except Exception:
                pass
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=1.5)
        self._thread = None
        self._tid = 0

    def enqueue_toast(self, item: AlertItem, client_name: str) -> None:
        meta = ALERT_META.get(item.kind, ALERT_META[AlertKind.MANUAL])
        entry = _ToastEntry(
            toast_id=item.alert_id,
            hwnd=item.hwnd,
            client_name=client_name,
            title=item.title,
            detail=item.detail,
            glyph=meta["glyph"],
            color_hex=meta["color"],
            expires_at=time.time() + 5.5,
        )
        try:
            self._toast_q.put_nowait(entry)
        except Exception:
            pass

    def toggle_wall(self) -> None:
        if self._tid:
            try:
                user32.PostThreadMessageW(self._tid, WM_USER_TOGGLE_WALL, 0, 0)
            except Exception:
                pass

    def notify_sync(self) -> None:
        if self._tid:
            try:
                user32.PostThreadMessageW(self._tid, WM_USER_SYNC, 0, 0)
            except Exception:
                pass

    # ---------- Win32 Window Registration & Loop ----------
    def _register_class(self, cls_name: str, wndproc_fn) -> None:
        cb = WNDPROC(wndproc_fn)
        self._procs.append(cb)
        wc = WNDCLASSEXW()
        wc.cbSize = ctypes.sizeof(WNDCLASSEXW)
        wc.style = CS_HREDRAW | CS_VREDRAW
        wc.lpfnWndProc = cb
        wc.hInstance = self._hinst
        wc.hCursor = user32.LoadCursorW(None, ctypes.c_void_p(IDC_ARROW))
        wc.hbrBackground = gdi32.CreateSolidBrush(0x001A1914)  # #14191A basalt
        wc.lpszClassName = cls_name
        user32.RegisterClassExW(ctypes.byref(wc))

    def _run_thread(self, ready: threading.Event) -> None:
        self._tid = int(kernel32.GetCurrentThreadId())
        try:
            self._create_windows()
        except Exception as exc:
            LOG.exception("Failed creating Win32 overlays: %s", exc)
            ready.set()
            return

        # Register own overlay HWNDs with engine so Smart Return never returns to an overlay!
        for h in (self._strip_hwnd, self._cursor_hwnd, self._toast_hwnd, self._peek_hwnd, self._wall_hwnd):
            self.engine.register_own_hwnd(h)

        # 200ms render timer (strip, toasts, wall), 20ms cursor follow timer
        user32.SetTimer(self._strip_hwnd, 1, 200, None)
        user32.SetTimer(self._cursor_hwnd, 2, 20, None)
        ready.set()

        msg = wintypes.MSG()
        try:
            while not self._stop_evt.is_set():
                ret = user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
                if ret <= 0:
                    break
                if msg.message == WM_USER_SYNC:
                    self._tick_overlays()
                elif msg.message == WM_USER_TOGGLE_WALL:
                    self._toggle_wall_ui()
                else:
                    user32.TranslateMessage(ctypes.byref(msg))
                    user32.DispatchMessageW(ctypes.byref(msg))
        finally:
            self._hide_peek()
            self._hide_wall()
            for h in (self._strip_hwnd, self._cursor_hwnd, self._toast_hwnd, self._peek_hwnd, self._wall_hwnd):
                if h:
                    try:
                        user32.DestroyWindow(h)
                    except Exception:
                        pass

    def _create_windows(self) -> None:
        sw = int(user32.GetSystemMetrics(0))
        sh = int(user32.GetSystemMetrics(1))
        saved_pos = self.engine.cfg.strip_pos
        if saved_pos is not None:
            self._strip_pos = (max(0, min(sw - 120, saved_pos[0])), max(0, min(sh - 50, saved_pos[1])))
        else:
            self._strip_pos = (max(20, sw // 2 - 260), max(40, sh - 96))

        self._register_class("WatchtowerStripCls", self._strip_wndproc)
        self._register_class("WatchtowerCursorCls", self._cursor_wndproc)
        self._register_class("WatchtowerToastCls", self._toast_wndproc)
        self._register_class("WatchtowerPeekCls", self._peek_wndproc)
        self._register_class("WatchtowerWallCls", self._wall_wndproc)

        ex_layered = WS_EX_LAYERED | WS_EX_TOPMOST | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE
        ex_clickthrough = ex_layered | WS_EX_TRANSPARENT
        ex_dwm_host = WS_EX_TOPMOST | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE  # NON-layered for DwmRegisterThumbnail!

        self._strip_hwnd = user32.CreateWindowExW(
            ex_layered, "WatchtowerStripCls", "WTStrip", WS_POPUP,
            self._strip_pos[0], self._strip_pos[1], 240, 42, None, None, self._hinst, None
        )
        self._cursor_hwnd = user32.CreateWindowExW(
            ex_clickthrough, "WatchtowerCursorCls", "WTCursor", WS_POPUP,
            0, 0, 180, 32, None, None, self._hinst, None
        )
        self._toast_hwnd = user32.CreateWindowExW(
            ex_layered, "WatchtowerToastCls", "WTToast", WS_POPUP,
            sw - 340, sh - 240, 320, 80, None, None, self._hinst, None
        )
        self._peek_hwnd = user32.CreateWindowExW(
            ex_dwm_host, "WatchtowerPeekCls", "WTPeek", WS_POPUP,
            0, 0, 420, 260, None, None, self._hinst, None
        )
        self._wall_hwnd = user32.CreateWindowExW(
            ex_dwm_host, "WatchtowerWallCls", "WTWall", WS_POPUP,
            100, 100, 1280, 720, None, None, self._hinst, None
        )

    # ---------- Periodic 200ms Overlay Sync ----------
    def _tick_overlays(self) -> None:
        snap = self.engine.get_snapshot()
        if not snap:
            return
        cfg = snap.get("config", {})
        act = cfg.get("actions", {})
        clients = snap.get("clients", [])

        # Drain incoming toast notifications
        while True:
            try:
                t = self._toast_q.get_nowait()
                self._toasts.insert(0, t)
                self._toasts = self._toasts[:3]  # max 3 stacked toasts
            except queue.Empty:
                break

        # 1) Watchtower Floating Strip
        if act.get("mini_bar", True):
            self._render_strip(clients)
            if not self._strip_visible:
                user32.ShowWindowAsync(self._strip_hwnd, SW_SHOWNOACTIVATE)
                self._strip_visible = True
        else:
            if self._strip_visible:
                user32.ShowWindowAsync(self._strip_hwnd, SW_HIDE)
                self._strip_visible = False
                self._hide_peek()

        # 2) Stacked Corner Toasts
        if act.get("popup_banner", True):
            self._render_toasts()
        elif self._toast_visible:
            user32.ShowWindowAsync(self._toast_hwnd, SW_HIDE)
            self._toast_visible = False

        # 3) Mouse Cursor Tag
        if act.get("cursor_tooltip", True):
            self._sync_cursor_tag(clients)
        elif self._cursor_visible:
            user32.ShowWindowAsync(self._cursor_hwnd, SW_HIDE)
            self._cursor_visible = False

        # 4) Close Wall on Escape
        if self._wall_visible and is_key_down(VK_ESCAPE):
            self._hide_wall()

    # ---------- 1) Watchtower Floating Strip ----------
    def _render_strip(self, clients: List[dict]) -> None:
        grip_w = 20
        pill_w = 104
        pill_h = 34
        gap = 5
        pad = 5
        n = max(1, len(clients))
        total_w = pad * 2 + grip_w + (n * pill_w) + max(0, n - 1) * gap + 4
        total_h = pill_h + pad * 2

        img = Image.new("RGBA", (total_w, total_h), (0, 0, 0, 0))
        d = ImageDraw.Draw(img)
        # Outer basalt frame with brass hairline top
        d.rounded_rectangle([0, 0, total_w - 1, total_h - 1], radius=6, fill=(16, 20, 21, 244), outline=(58, 70, 69, 255), width=1)
        d.line([6, 1, total_w - 7, 1], fill=(140, 122, 79, 140), width=1)

        # Drag grip dots
        for gy in (13, 19, 25):
            for gx in (9, 14):
                d.rectangle([gx, gy, gx + 1, gy + 1], fill=(149, 160, 154, 180))

        rects: List[Tuple[int, int, int, int, str, int]] = []
        if not clients:
            d.text((grip_w + 10, 13), "Waiting for RS3…", font=self._font_body, fill=(149, 160, 154, 255))
        else:
            x = pad + grip_w + 4
            for c in clients:
                x1, y1, x2, y2 = x, pad, x + pill_w, pad + pill_h
                rects.append((x1, y1, x2, y2, c["client_id"], int(c["hwnd"])))

                top = c.get("top_alert")
                muted = bool(c.get("muted"))
                in_front = bool(c.get("in_front"))
                notches = c.get("notches_left")

                if muted:
                    fill = (20, 25, 26, 235)
                    border = (48, 56, 56, 255)
                    txt_col = (110, 120, 116, 255)
                elif top:
                    ac = _hex_to_rgba(top["color"], 255)
                    fill = (int(ac[0] * 0.28), int(ac[1] * 0.28), int(ac[2] * 0.28), 250)
                    border = ac
                    txt_col = (245, 242, 234, 255)
                elif in_front:
                    fill = (40, 49, 50, 250)
                    border = (230, 224, 207, 230)
                    txt_col = (230, 224, 207, 255)
                else:
                    fill = (29, 36, 37, 245)
                    border = (58, 70, 69, 255)
                    txt_col = (230, 224, 207, 240)

                d.rounded_rectangle([x1, y1, x2, y2], radius=4, fill=fill, outline=border, width=1)

                # Label text
                if muted:
                    label = f"{c['slot']} {c['name'][:7]}"
                elif top:
                    label = f"{top['glyph']} {c['name'][:8]}"
                elif c.get("crafting_active"):
                    label = f"{c['slot']} {c['name'][:6]} {int(c['crafting_pct'])}%"
                else:
                    label = f"{c['slot']} {c['name'][:8]}"
                d.text((x1 + 7, y1 + 5), label, font=self._font_disp, fill=txt_col)

                # Mini 15-notch Logout Fuse along bottom edge of pill!
                fw = (pill_w - 10) / 15.0
                fy1, fy2 = y2 - 6, y2 - 3
                for i in range(15):
                    nx1 = int(x1 + 5 + i * fw)
                    nx2 = max(nx1 + 1, int(x1 + 5 + (i + 1) * fw) - 2)
                    if notches is None:
                        d.rectangle([nx1, fy1, nx2, fy2], outline=(70, 82, 80, 180))
                    elif i < notches:
                        ncol = (240, 89, 75, 255) if notches <= 3 else ((201, 143, 60, 255) if notches <= 6 else (140, 122, 79, 255))
                        d.rectangle([nx1, fy1, nx2, fy2], fill=ncol)
                    else:
                        d.rectangle([nx1, fy1, nx2, fy2], fill=(20, 25, 26, 200))

                x += pill_w + gap

        self._strip_rects = rects
        self._strip_size = (total_w, total_h)
        _upload_pil_to_layered_hwnd(self._strip_hwnd, img, self._strip_pos[0], self._strip_pos[1])

    def _hit_strip_pip(self, lx: int, ly: int) -> Optional[Tuple[int, int, int, int, str, int]]:
        for r in self._strip_rects:
            if r[0] <= lx <= r[2] and r[1] <= ly <= r[3]:
                return r
        return None

    def _strip_wndproc(self, hwnd, msg, wparam, lparam):
        if msg == WM_MOUSEACTIVATE:
            return MA_NOACTIVATE
        if msg == WM_TIMER and wparam == 1:
            self._tick_overlays()
            return 0
        if msg == WM_LBUTTONDOWN:
            lx, ly = _signed_loword(lparam), _signed_hiword(lparam)
            user32.SetCapture(hwnd)
            if lx <= 24:
                self._dragging = True
                cx, cy = get_cursor_pos()
                self._drag_off = (cx - self._strip_pos[0], cy - self._strip_pos[1])
                self._hide_peek()
            else:
                hit = self._hit_strip_pip(lx, ly)
                self._down_cid = hit[4] if hit else None
            return 0
        if msg == WM_MOUSEMOVE:
            if self._dragging:
                cx, cy = get_cursor_pos()
                self._strip_pos = (cx - self._drag_off[0], cy - self._drag_off[1])
                user32.SetWindowPos(
                    hwnd, HWND_TOPMOST, self._strip_pos[0], self._strip_pos[1], 0, 0,
                    SWP_NOSIZE | SWP_NOACTIVATE
                )
                return 0
            if not self._tracking_leave:
                tme = TRACKMOUSEEVENT(ctypes.sizeof(TRACKMOUSEEVENT), TME_LEAVE, hwnd, 0)
                user32.TrackMouseEvent(ctypes.byref(tme))
                self._tracking_leave = True
            lx, ly = _signed_loword(lparam), _signed_hiword(lparam)
            hit = self._hit_strip_pip(lx, ly)
            if hit and self.engine.cfg.peek_enabled:
                self._show_peek(hit[5], hit[4], hit[0], hit[2])
            else:
                self._hide_peek()
            return 0
        if msg == WM_MOUSELEAVE:
            self._tracking_leave = False
            self._hide_peek()
            return 0
        if msg == WM_LBUTTONUP:
            user32.ReleaseCapture()
            if self._dragging:
                self._dragging = False
                self.engine.update_config_patch({"strip_pos": [self._strip_pos[0], self._strip_pos[1]]})
                return 0
            lx, ly = _signed_loword(lparam), _signed_hiword(lparam)
            hit = self._hit_strip_pip(lx, ly)
            target_cid = self._down_cid
            self._down_cid = None
            self._hide_peek()
            # Act on WM_LBUTTONUP directly inside WndProc to retain foreground switch rights!
            if hit and hit[4] == target_cid:
                self.engine.focus_client_by_hwnd(hit[5])
            return 0
        if msg == WM_RBUTTONUP:
            lx, ly = _signed_loword(lparam), _signed_hiword(lparam)
            hit = self._hit_strip_pip(lx, ly)
            if hit:
                self.engine.toggle_mute_client(hit[4])
            return 0
        return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

    # ---------- 2) Click-Through Mouse Cursor Tag ----------
    def _sync_cursor_tag(self, clients: List[dict]) -> None:
        lines: List[Tuple[str, str]] = []
        for c in clients:
            if c.get("muted"):
                continue
            top = c.get("top_alert")
            if top:
                lines.append((f"{top['glyph']} {top['title']} ({c['name']})", top["color"]))

        if not lines:
            if self._cursor_visible:
                user32.ShowWindowAsync(self._cursor_hwnd, SW_HIDE)
                self._cursor_visible = False
                self._cursor_key = ""
            return

        key = "|".join(f"{t}:{col}" for t, col in lines)
        if key != self._cursor_key:
            self._cursor_key = key
            row_h = 20
            max_chars = max(len(t) for t, _ in lines)
            w = max(145, min(320, max_chars * 8 + 20))
            h = len(lines) * row_h + 10
            img = Image.new("RGBA", (w, h), (0, 0, 0, 0))
            d = ImageDraw.Draw(img)
            bcol = _hex_to_rgba(lines[0][1], 255)
            d.rounded_rectangle([0, 0, w - 1, h - 1], radius=4, fill=(16, 20, 21, 240), outline=bcol, width=1)
            y = 5
            for text, col in lines:
                d.text((9, y), text, font=self._font_disp, fill=_hex_to_rgba(col, 255))
                y += row_h
            self._cursor_img = img

        if self._cursor_img is not None:
            cx, cy = get_cursor_pos()
            sw = int(user32.GetSystemMetrics(0))
            sh = int(user32.GetSystemMetrics(1))
            w, h = self._cursor_img.size
            x = cx + 18 if (cx + 18 + w < sw) else max(4, cx - w - 14)
            y = cy + 20 if (cy + 20 + h < sh) else max(4, cy - h - 14)
            _upload_pil_to_layered_hwnd(self._cursor_hwnd, self._cursor_img, x, y)
            if not self._cursor_visible:
                user32.ShowWindowAsync(self._cursor_hwnd, SW_SHOWNOACTIVATE)
                self._cursor_visible = True

    def _cursor_wndproc(self, hwnd, msg, wparam, lparam):
        if msg == WM_MOUSEACTIVATE:
            return MA_NOACTIVATE
        if msg == WM_TIMER and wparam == 2:
            if self._cursor_visible and self._cursor_img is not None:
                cx, cy = get_cursor_pos()
                sw = int(user32.GetSystemMetrics(0))
                sh = int(user32.GetSystemMetrics(1))
                w, h = self._cursor_img.size
                x = cx + 18 if (cx + 18 + w < sw) else max(4, cx - w - 14)
                y = cy + 20 if (cy + 20 + h < sh) else max(4, cy - h - 14)
                user32.SetWindowPos(hwnd, HWND_TOPMOST, x, y, 0, 0, SWP_NOSIZE | SWP_NOACTIVATE)
            return 0
        return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

    # ---------- 3) Stacked Corner Toasts (Double-Click Swallow Guard) ----------
    def _render_toasts(self) -> None:
        now = time.time()
        self._toasts = [
            t for t in self._toasts
            if (t.swallow_until > now) or (t.swallow_until == 0.0 and t.expires_at > now)
        ]
        if not self._toasts:
            if self._toast_visible:
                user32.ShowWindowAsync(self._toast_hwnd, SW_HIDE)
                self._toast_visible = False
            self._toast_rects = []
            return

        w = 310
        card_h = 62
        gap = 8
        total_h = len(self._toasts) * card_h + (len(self._toasts) - 1) * gap
        img = Image.new("RGBA", (w, total_h), (0, 0, 0, 0))
        d = ImageDraw.Draw(img)
        rects = []

        y = 0
        for t in self._toasts:
            # If clicked & swallowing double-clicks, keep invisible hit-box for GetDoubleClickTime()!
            if t.swallow_until > 0.0:
                rects.append((0, y, w, y + card_h, t))
                y += card_h + gap
                continue

            ac = _hex_to_rgba(t.color_hex, 255)
            d.rounded_rectangle([0, y, w - 1, y + card_h - 1], radius=5, fill=(24, 30, 31, 246), outline=ac, width=1)
            d.rectangle([1, y + 4, 5, y + card_h - 5], fill=ac)
            d.text((14, y + 8), f"{t.glyph} {t.title} · {t.client_name}", font=self._font_disp, fill=ac)
            sub = (t.detail[:38] + "…") if len(t.detail) > 39 else t.detail
            d.text((14, y + 30), f"{sub}  ·  Click to jump", font=self._font_body, fill=(210, 206, 194, 240))
            rects.append((0, y, w, y + card_h, t))
            y += card_h + gap

        self._toast_rects = rects
        sw = int(user32.GetSystemMetrics(0))
        sh = int(user32.GetSystemMetrics(1))
        _upload_pil_to_layered_hwnd(self._toast_hwnd, img, sw - w - 18, sh - total_h - 68)
        if not self._toast_visible:
            user32.ShowWindowAsync(self._toast_hwnd, SW_SHOWNOACTIVATE)
            self._toast_visible = True

    def _hit_toast(self, lx: int, ly: int) -> Optional[_ToastEntry]:
        for x1, y1, x2, y2, t in self._toast_rects:
            if x1 <= lx <= x2 and y1 <= ly <= y2:
                return t
        return None

    def _toast_wndproc(self, hwnd, msg, wparam, lparam):
        if msg == WM_MOUSEACTIVATE:
            return MA_NOACTIVATE
        if msg == WM_LBUTTONDOWN:
            user32.SetCapture(hwnd)
            hit = self._hit_toast(_signed_loword(lparam), _signed_hiword(lparam))
            self._toast_down_id = hit.toast_id if (hit and hit.swallow_until == 0.0) else None
            return 0
        if msg == WM_LBUTTONUP:
            user32.ReleaseCapture()
            hit = self._hit_toast(_signed_loword(lparam), _signed_hiword(lparam))
            down_id = self._toast_down_id
            self._toast_down_id = None
            if hit and hit.swallow_until == 0.0 and hit.toast_id == down_id:
                # Keep transparent click-swallow shield for GetDoubleClickTime() so double-clicks never leak into RS3!
                hit.swallow_until = time.time() + (get_double_click_ms() / 1000.0)
                self._render_toasts()
                self.engine.focus_client_by_hwnd(hit.hwnd)
            return 0
        return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

    # ---------- 4) GPU Hover Peek (DwmRegisterThumbnail) ----------
    def _show_peek(self, src_hwnd: int, client_id: str, pip_x1: int, pip_x2: int) -> None:
        if not is_window_valid(src_hwnd) or is_window_minimized(src_hwnd):
            self._hide_peek()
            return
        if self._peek_visible and self._peek_src_hwnd == src_hwnd:
            return

        self._hide_peek()
        snap = self.engine.get_snapshot()
        cl = next((c for c in snap.get("clients", []) if c["client_id"] == client_id), None)
        title = f"{cl['slot']} {cl['name']}" if cl else "RS3 Client"
        if cl and cl.get("top_alert"):
            title += f"  ·  {cl['top_alert']['glyph']} {cl['top_alert']['title']}"
        elif cl and cl.get("crafting_active"):
            title += f"  ·  Crafting {int(cl['crafting_pct'])}%"

        pw, ph = 420, 260
        sw = int(user32.GetSystemMetrics(0))
        sh = int(user32.GetSystemMetrics(1))
        mid_x = self._strip_pos[0] + (pip_x1 + pip_x2) // 2
        px = max(8, min(sw - pw - 8, mid_x - pw // 2))
        py = self._strip_pos[1] - ph - 8
        if py < 8:
            py = min(sh - ph - 8, self._strip_pos[1] + self._strip_size[1] + 8)

        self._peek_title = title
        self._peek_src_hwnd = src_hwnd
        user32.SetWindowPos(self._peek_hwnd, HWND_TOPMOST, px, py, pw, ph, SWP_NOACTIVATE | SWP_SHOWWINDOW)
        user32.InvalidateRect(self._peek_hwnd, None, True)

        thumb = DwmThumbnail(self._peek_hwnd, src_hwnd)
        if thumb.register():
            thumb.update(2, 26, pw - 2, ph - 2)
            self._peek_thumb = thumb
            self._peek_visible = True
        else:
            user32.ShowWindowAsync(self._peek_hwnd, SW_HIDE)

    def _hide_peek(self) -> None:
        if self._peek_thumb is not None:
            self._peek_thumb.unregister()
            self._peek_thumb = None
        if self._peek_visible:
            user32.ShowWindowAsync(self._peek_hwnd, SW_HIDE)
            self._peek_visible = False
        self._peek_src_hwnd = 0

    def _peek_wndproc(self, hwnd, msg, wparam, lparam):
        if msg == WM_MOUSEACTIVATE:
            return MA_NOACTIVATE
        if msg == WM_PAINT:
            ps = PAINTSTRUCT()
            hdc = user32.BeginPaint(hwnd, ctypes.byref(ps))
            try:
                gdi32.SetBkMode(hdc, 1)  # TRANSPARENT
                gdi32.SetTextColor(hdc, 0x00CFE0E6)  # #E6E0CF vellum
                rect = wintypes.RECT(10, 4, 410, 24)
                user32.DrawTextW(hdc, self._peek_title, -1, ctypes.byref(rect), 0x24)
            finally:
                user32.EndPaint(hwnd, ctypes.byref(ps))
            return 0
        return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

    # ---------- 5) Live GPU Wall (All Clients at Once via DwmRegisterThumbnail) ----------
    def _toggle_wall_ui(self) -> None:
        if self._wall_visible:
            self._hide_wall()
            return
        snap = self.engine.get_snapshot()
        clients = [c for c in snap.get("clients", []) if is_window_valid(int(c["hwnd"])) and not is_window_minimized(int(c["hwnd"]))]
        if not clients:
            return

        self._hide_peek()
        sw = int(user32.GetSystemMetrics(0))
        sh = int(user32.GetSystemMetrics(1))
        cols = 3 if len(clients) >= 3 else len(clients)
        rows = (len(clients) + cols - 1) // cols
        tile_w = min(400, (sw - 120) // max(1, cols))
        tile_h = int(tile_w * 9 / 16) + 26
        gap = 14
        pad = 18
        wall_w = pad * 2 + cols * tile_w + (cols - 1) * gap
        wall_h = pad * 2 + 28 + rows * tile_h + (rows - 1) * gap
        wx = max(10, (sw - wall_w) // 2)
        wy = max(10, (sh - wall_h) // 2)

        user32.SetWindowPos(self._wall_hwnd, HWND_TOPMOST, wx, wy, wall_w, wall_h, SWP_NOACTIVATE | SWP_SHOWWINDOW)
        self._wall_tiles = []
        self._wall_thumbs = []

        for idx, c in enumerate(clients):
            r, col = divmod(idx, cols)
            x1 = pad + col * (tile_w + gap)
            y1 = pad + 28 + r * (tile_h + gap)
            x2, y2 = x1 + tile_w, y1 + tile_h
            self._wall_tiles.append((x1, y1, x2, y2, int(c["hwnd"]), c["name"], int(c["slot"])))
            th = DwmThumbnail(self._wall_hwnd, int(c["hwnd"]))
            if th.register():
                th.update(x1 + 2, y1 + 24, x2 - 2, y2 - 2)
                self._wall_thumbs.append(th)

        self._wall_visible = True
        user32.InvalidateRect(self._wall_hwnd, None, True)
        if self._on_wall_keys:
            self._on_wall_keys(True)

    def _hide_wall(self) -> None:
        for th in self._wall_thumbs:
            th.unregister()
        self._wall_thumbs.clear()
        self._wall_tiles.clear()
        if self._wall_visible:
            user32.ShowWindowAsync(self._wall_hwnd, SW_HIDE)
            self._wall_visible = False
            if self._on_wall_keys:
                self._on_wall_keys(False)

    def _wall_wndproc(self, hwnd, msg, wparam, lparam):
        if msg == WM_MOUSEACTIVATE:
            return MA_NOACTIVATE
        if msg == WM_PAINT:
            ps = PAINTSTRUCT()
            hdc = user32.BeginPaint(hwnd, ctypes.byref(ps))
            try:
                gdi32.SetBkMode(hdc, 1)
                gdi32.SetTextColor(hdc, 0x004F7A8C)  # #8C7A4F old brass
                hdr = wintypes.RECT(18, 12, 900, 34)
                user32.DrawTextW(hdc, "THE WATCHTOWER WALL  ·  Click any tile or press Alt+1..5 to jump  (ESC / hotkey to close)", -1, ctypes.byref(hdr), 0x24)
                gdi32.SetTextColor(hdc, 0x00CFE0E6)
                for x1, y1, x2, _y2, _h, name, slot in self._wall_tiles:
                    tr = wintypes.RECT(x1 + 6, y1 + 4, x2 - 6, y1 + 22)
                    user32.DrawTextW(hdc, f"[Alt+{slot}]  {name}", -1, ctypes.byref(tr), 0x24)
            finally:
                user32.EndPaint(hwnd, ctypes.byref(ps))
            return 0
        if msg == WM_LBUTTONDOWN:
            user32.SetCapture(hwnd)
            lx, ly = _signed_loword(lparam), _signed_hiword(lparam)
            self._wall_down_hwnd = 0
            for x1, y1, x2, y2, ch, _name, _slot in self._wall_tiles:
                if x1 <= lx <= x2 and y1 <= ly <= y2:
                    self._wall_down_hwnd = ch
                    break
            return 0
        if msg == WM_LBUTTONUP:
            user32.ReleaseCapture()
            lx, ly = _signed_loword(lparam), _signed_hiword(lparam)
            target = 0
            for x1, y1, x2, y2, ch, _name, _slot in self._wall_tiles:
                if x1 <= lx <= x2 and y1 <= ly <= y2 and ch == self._wall_down_hwnd:
                    target = ch
                    break
            self._wall_down_hwnd = 0
            self._hide_wall()
            if target:
                self.engine.focus_client_by_hwnd(target)
            return 0
        return user32.DefWindowProcW(hwnd, msg, wparam, lparam)
