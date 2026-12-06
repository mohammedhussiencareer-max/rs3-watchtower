"""RS3 Multi-Client Alert Watcher — Windows 11 Taskbar, Mini Bar, Tray, Seren & Lobby Watcher."""

from __future__ import annotations

import json
import logging
from logging.handlers import RotatingFileHandler
import os
import queue
import shutil
import sys
import time
import tkinter as tk
from tkinter import colorchooser, filedialog, ttk
from typing import Dict, List, Optional, Tuple

from PIL import Image, ImageTk

from detectors import (
    AudioPeakWatcher,
    AudioSettings,
    CustomSnipRule,
    VisualFlashWatcher,
    VisualSettings,
)
from notifier import AlertActionSettings, AlertNotifier
from snip_ui import ManageSnipsWindow, ScreenSnipOverlay, SnipSaveDialog
from tray_icon import SystemTrayManager
from win_api import (
    HOTKEY_OPTIONS,
    GlobalHotkeyListener,
    RSClientWindow,
    SingleInstanceGuard,
    find_rs3_windows,
    focus_window,
    get_cursor_pos,
    get_foreground_hwnd,
    is_autostart_enabled,
    is_window_valid,
    make_window_clickthrough,
    set_autostart_enabled,
)

APP_DIR = os.path.dirname(os.path.abspath(__file__))
SETTINGS_PATH = os.path.join(APP_DIR, "settings.json")
SNIPS_DIR = os.path.join(APP_DIR, "custom_snips")
LOGS_DIR = os.path.join(APP_DIR, "logs")


def _setup_logger() -> logging.Logger:
    logger = logging.getLogger("rs3_watcher")
    if logger.handlers:
        return logger
    logger.setLevel(logging.INFO)
    try:
        os.makedirs(LOGS_DIR, exist_ok=True)
        fh = RotatingFileHandler(
            os.path.join(LOGS_DIR, "watcher.log"), maxBytes=1_000_000, backupCount=3, encoding="utf-8"
        )
        fh.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))
        logger.addHandler(fh)
    except Exception:
        pass
    return logger


LOG = _setup_logger()

# Color Palette (Modern Dark Windows 11 Style)
BG_MAIN = "#0f172a"
BG_CARD = "#1e293b"
BG_ROW = "#162033"
BG_INPUT = "#0b1220"
BORDER = "#334155"
FG_TEXT = "#f1f5f9"
FG_MUTED = "#94a3b8"
ACCENT = "#38bdf8"
ACCENT_DARK = "#0284c7"
RED_ALERT = "#dc2626"
CYAN_SEREN = "#06b6d4"
CYAN_SEREN_DARK = "#0891b2"
AMBER_INV = "#d97706"
AMBER_INV_DARK = "#b45309"
GREEN_CRAFT = "#16a34a"
GREEN_CRAFT_DARK = "#15803d"
ARCH_ORANGE = "#ea580c"
ARCH_ORANGE_DARK = "#c2410c"
PURPLE_CUSTOM = "#9333ea"
PURPLE_CUSTOM_DARK = "#7e22ce"
GREEN_OK = "#22c55e"

COLOR_PRESETS = [
    ("Magenta", (255, 0, 255)),
    ("Red", (255, 0, 0)),
    ("Green", (0, 255, 0)),
    ("Cyan", (0, 255, 255)),
    ("Yellow", (255, 255, 0)),
    ("White", (255, 255, 255)),
]


def rgb_to_hex(rgb: Tuple[int, int, int]) -> str:
    return f"#{rgb[0]:02x}{rgb[1]:02x}{rgb[2]:02x}"


def fmt_mmss(seconds: float) -> str:
    s = max(0, int(seconds))
    m, sec = divmod(s, 60)
    return f"{m:02d}:{sec:02d}"


def classify_alert_kind(reason: str) -> Tuple[str, str]:
    """Return (kind, short_label). kind in {'seren', 'artefact', 'custom', 'inv_full', 'crafting', 'lobby', 'normal'}."""
    low = reason.lower()
    if "seren spirit" in low:
        return ("seren", "Seren Spirit")
    if "artefact" in low:
        return ("artefact", "Artefact Found")
    if low.startswith("custom:"):
        return ("custom", reason.split(":", 1)[1].strip() or "Custom Alert")
    if "inventory full" in low:
        return ("inv_full", "Inventory Full")
    if "crafting" in low:
        return ("crafting", "Crafting Done")
    if "lobby timer" in low:
        return ("lobby", "Lobby Timer")
    if "audio" in low:
        return ("normal", "Alert (Audio)")
    if "visual" in low:
        return ("normal", "Alert (Flash)")
    return ("normal", "Alert")


class MiniBarWindow(tk.Toplevel):
    """Floating always-on-top compact client switcher bar (Cyan=Seren, Amber=Inv, Red=Alert)."""

    def __init__(self, master: "RS3AlertWatcherApp") -> None:
        super().__init__(master)
        self.app = master
        self.overrideredirect(True)
        self.attributes("-topmost", True)
        self.configure(bg="#090e1a", highlightthickness=1, highlightbackground="#334155")

        self._drag_x = 0
        self._drag_y = 0
        self._buttons: Dict[int, tk.Frame] = {}
        self._labels: Dict[int, tk.Label] = {}
        self._bars: Dict[int, tk.Frame] = {}
        self._pulse_on = False

        self.container = tk.Frame(self, bg="#090e1a", padx=4, pady=4)
        self.container.pack(fill="both", expand=True)

        self.grip = tk.Label(
            self.container,
            text="⋮⋮",
            bg="#1e293b",
            fg="#94a3b8",
            font=("Segoe UI", 10, "bold"),
            padx=6,
            pady=4,
            cursor="fleur",
        )
        self.grip.pack(side="left", padx=(0, 4))
        self.grip.bind("<ButtonPress-1>", self._start_drag)
        self.grip.bind("<B1-Motion>", self._on_drag)
        self.grip.bind("<ButtonRelease-1>", self._end_drag)

        self.btn_frame = tk.Frame(self.container, bg="#090e1a")
        self.btn_frame.pack(side="left")

        x = self.app.saved_mini_pos[0]
        y = self.app.saved_mini_pos[1]
        if x is None or y is None:
            sw = self.winfo_screenwidth()
            sh = self.winfo_screenheight()
            x = max(20, sw // 2 - 260)
            y = max(40, sh - 102)
        self.geometry(f"+{x}+{y}")

    def _start_drag(self, event) -> None:
        self._drag_x = event.x
        self._drag_y = event.y

    def _on_drag(self, event) -> None:
        nx = self.winfo_x() + (event.x - self._drag_x)
        ny = self.winfo_y() + (event.y - self._drag_y)
        self.geometry(f"+{nx}+{ny}")

    def _end_drag(self, _event) -> None:
        self.app.saved_mini_pos = (self.winfo_x(), self.winfo_y())
        self.app.save_settings()

    def sync_clients(
        self,
        clients: List[RSClientWindow],
        names: Dict[int, str],
        alerting_kinds: Dict[int, str],
        paused_clients: set,
        idle_secs: Dict[int, float],
        crafting_info: Dict[int, Tuple[bool, float]],
        lobby_warn_sec: float,
        lobby_enabled: bool,
        fg_hwnd: int,
    ) -> None:
        self._pulse_on = not self._pulse_on
        current_hwnds = [c.hwnd for c in clients]

        if list(self._buttons.keys()) != current_hwnds:
            for child in self.btn_frame.winfo_children():
                child.destroy()
            self._buttons.clear()
            self._labels.clear()
            self._bars.clear()

            if not clients:
                tk.Label(
                    self.btn_frame,
                    text="Waiting for RS3 clients...",
                    bg="#090e1a",
                    fg="#64748b",
                    font=("Segoe UI", 9),
                    padx=8,
                ).pack(side="left")
                return

            for c in clients:
                h = c.hwnd
                wrap = tk.Frame(
                    self.btn_frame,
                    bg="#1e293b",
                    highlightthickness=1,
                    highlightbackground="#334155",
                    cursor="hand2",
                )
                wrap.pack(side="left", padx=3)

                lbl = tk.Label(
                    wrap,
                    text=names.get(h, "RS"),
                    bg="#1e293b",
                    fg="#f1f5f9",
                    font=("Segoe UI", 9, "bold"),
                    padx=10,
                    pady=4,
                    cursor="hand2",
                )
                lbl.pack(fill="x")

                bar = tk.Frame(wrap, bg="#38bdf8", height=3)
                bar.pack(fill="x", side="bottom")

                for widget in (wrap, lbl, bar):
                    widget.bind("<Button-1>", lambda _e, target=h: self.app.switch_to_client(target))
                    widget.bind("<Button-3>", lambda _e, target=h: self.app.toggle_pause_client(target))

                self._buttons[h] = wrap
                self._labels[h] = lbl
                self._bars[h] = bar

        for c in clients:
            h = c.hwnd
            lbl = self._labels.get(h)
            wrap = self._buttons.get(h)
            bar = self._bars.get(h)
            if not lbl or not wrap or not bar:
                continue
            name = names.get(h, "RS")
            sec = idle_secs.get(h, 0.0)
            c_act, c_pct = crafting_info.get(h, (False, 0.0))
            if c_act:
                t_txt = f" ⚒{c_pct:.0f}%"
            elif lobby_enabled:
                t_txt = f" {fmt_mmss(sec)}"
            else:
                t_txt = ""
            kind = alerting_kinds.get(h)
            is_paused = h in paused_clients

            if is_paused:
                bg = "#111827"
                lbl.configure(text=f"[M] {name}", bg=bg, fg="#64748b")
                wrap.configure(bg=bg, highlightbackground="#1f2937")
                bar.configure(bg="#475569")
            elif kind == "seren":
                bg = CYAN_SEREN if self._pulse_on else CYAN_SEREN_DARK
                lbl.configure(text=f"✦ {name}{t_txt}", bg=bg, fg="#ffffff")
                wrap.configure(bg=bg, highlightbackground="#67e8f9")
                bar.configure(bg="#22d3ee")
            elif kind == "artefact":
                bg = ARCH_ORANGE if self._pulse_on else ARCH_ORANGE_DARK
                lbl.configure(text=f"⛏ {name}{t_txt}", bg=bg, fg="#ffffff")
                wrap.configure(bg=bg, highlightbackground="#fdba74")
                bar.configure(bg="#fb923c")
            elif kind == "custom":
                bg = PURPLE_CUSTOM if self._pulse_on else PURPLE_CUSTOM_DARK
                lbl.configure(text=f"★ {name}{t_txt}", bg=bg, fg="#ffffff")
                wrap.configure(bg=bg, highlightbackground="#d8b4fe")
                bar.configure(bg="#c084fc")
            elif kind == "inv_full":
                bg = AMBER_INV if self._pulse_on else AMBER_INV_DARK
                lbl.configure(text=f"! {name}{t_txt}", bg=bg, fg="#ffffff")
                wrap.configure(bg=bg, highlightbackground="#fcd34d")
                bar.configure(bg="#fbbf24")
            elif kind == "crafting":
                bg = GREEN_CRAFT if self._pulse_on else GREEN_CRAFT_DARK
                lbl.configure(text=f"✓ {name}{t_txt}", bg=bg, fg="#ffffff")
                wrap.configure(bg=bg, highlightbackground="#86efac")
                bar.configure(bg="#4ade80")
            elif kind is not None:
                bg = "#dc2626" if self._pulse_on else "#991b1b"
                lbl.configure(text=f"● {name}{t_txt}", bg=bg, fg="#ffffff")
                wrap.configure(bg=bg, highlightbackground="#f87171")
                bar.configure(bg="#ef4444")
            elif h == fg_hwnd:
                bg = "#1e3a8a"
                lbl.configure(text=f"{name}{t_txt}", bg=bg, fg="#ffffff")
                wrap.configure(bg=bg, highlightbackground="#60a5fa")
                bar.configure(bg="#4ade80" if c_act else "#60a5fa")
            else:
                bg = "#1e293b"
                near_lobby = lobby_enabled and lobby_warn_sec > 120 and sec >= (lobby_warn_sec - 120)
                fg = "#86efac" if c_act else ("#fcd34d" if near_lobby else "#e2e8f0")
                bar_col = "#22c55e" if c_act else ("#f59e0b" if near_lobby else "#38bdf8")
                lbl.configure(text=f"{name}{t_txt}", bg=bg, fg=fg)
                wrap.configure(bg=bg, highlightbackground="#334155")
                bar.configure(bg=bar_col)


class CursorTooltipWindow(tk.Toplevel):
    """Alt1-style click-through tooltip that follows the mouse cursor showing active alert types."""

    def __init__(self, master: "RS3AlertWatcherApp") -> None:
        super().__init__(master)
        self.app = master
        self.overrideredirect(True)
        self.attributes("-topmost", True)
        try:
            self.attributes("-alpha", 0.94)
        except Exception:
            pass
        self.configure(bg="#090e1a", highlightthickness=1, highlightbackground="#38bdf8")
        self.withdraw()

        self._visible = False
        self._clickthrough_applied = False
        self._last_items: List[Tuple[str, str]] = []

        self.inner = tk.Frame(self, bg="#090e1a", padx=8, pady=4)
        self.inner.pack(fill="both", expand=True)

        self.after(20, self._follow_loop)

    def _ensure_clickthrough(self) -> None:
        if not self._clickthrough_applied:
            self.update_idletasks()
            make_window_clickthrough(self.winfo_id())
            self._clickthrough_applied = True

    def set_alerts(self, items: List[Tuple[str, str]]) -> None:
        """items: list of (display_text, kind) where kind in {'seren','inv_full','lobby','normal'}."""
        if not items:
            if self._visible:
                self._visible = False
                self._last_items = []
                self.withdraw()
            return

        if items != self._last_items:
            self._last_items = list(items)
            for child in self.inner.winfo_children():
                child.destroy()

            top_kind = items[0][1]
            if top_kind == "seren":
                border_col = "#22d3ee"
            elif top_kind == "artefact":
                border_col = "#fb923c"
            elif top_kind == "custom":
                border_col = "#c084fc"
            elif top_kind == "inv_full":
                border_col = "#fbbf24"
            elif top_kind == "crafting":
                border_col = "#4ade80"
            else:
                border_col = "#ef4444"
            self.configure(highlightbackground=border_col)

            for text, kind in items:
                if kind == "seren":
                    fg, prefix = "#22d3ee", "✦ "
                elif kind == "artefact":
                    fg, prefix = "#fb923c", "⛏ "
                elif kind == "custom":
                    fg, prefix = "#c084fc", "★ "
                elif kind == "inv_full":
                    fg, prefix = "#fbbf24", "! "
                elif kind == "crafting":
                    fg, prefix = "#4ade80", "✓ "
                elif kind == "lobby":
                    fg, prefix = "#f87171", "⏱ "
                else:
                    fg, prefix = "#fca5a5", "⚠ "
                tk.Label(
                    self.inner,
                    text=f"{prefix}{text}",
                    bg="#090e1a",
                    fg=fg,
                    font=("Segoe UI", 9, "bold"),
                    anchor="w",
                    pady=1,
                ).pack(fill="x")

        if not self._visible:
            self._visible = True
            self.deiconify()
            self._ensure_clickthrough()
            self._move_to_cursor()

    def _move_to_cursor(self) -> None:
        cx, cy = get_cursor_pos()
        self.update_idletasks()
        w = self.winfo_reqwidth()
        h = self.winfo_reqheight()
        sw = self.winfo_screenwidth()
        sh = self.winfo_screenheight()
        x = cx + 18
        y = cy + 20
        if x + w + 8 > sw:
            x = max(4, cx - w - 14)
        if y + h + 8 > sh:
            y = max(4, cy - h - 14)
        self.geometry(f"+{x}+{y}")

    def _follow_loop(self) -> None:
        if self._visible and self.winfo_exists():
            try:
                self._move_to_cursor()
                self.lift()
            except Exception:
                pass
            self.after(20, self._follow_loop)
        elif self.winfo_exists():
            self.after(100, self._follow_loop)


class AlertPopupToast(tk.Toplevel):
    """Non-focus-stealing clickable alert banner in bottom-right corner (color-coded by type)."""

    def __init__(self, master: "RS3AlertWatcherApp") -> None:
        super().__init__(master)
        self.app = master
        self.overrideredirect(True)
        self.attributes("-topmost", True)
        self.configure(bg="#7f1d1d", highlightthickness=2, highlightbackground="#ef4444")
        self.withdraw()

        self._target_hwnd: int = 0
        self._hide_after_id: Optional[str] = None

        self.frame = tk.Frame(self, bg="#7f1d1d", padx=14, pady=10, cursor="hand2")
        self.frame.pack(fill="both", expand=True)

        self.title_lbl = tk.Label(
            self.frame,
            text="RS3 ALERT",
            bg="#7f1d1d",
            fg="#ffffff",
            font=("Segoe UI", 11, "bold"),
            anchor="w",
            cursor="hand2",
        )
        self.title_lbl.pack(fill="x")

        self.sub_lbl = tk.Label(
            self.frame,
            text="Click to switch to client",
            bg="#7f1d1d",
            fg="#fecaca",
            font=("Segoe UI", 9),
            anchor="w",
            cursor="hand2",
        )
        self.sub_lbl.pack(fill="x")

        for w in (self, self.frame, self.title_lbl, self.sub_lbl):
            w.bind("<Button-1>", self._on_click)

    def show_alert(self, hwnd: int, client_name: str, reason: str, kind: str = "normal") -> None:
        self._target_hwnd = hwnd
        if kind == "seren":
            bg, border, sub_fg, head = "#164e63", "#22d3ee", "#cffafe", f"✦ SEREN SPIRIT: {client_name}"
        elif kind == "artefact":
            bg, border, sub_fg, head = "#7c2d12", "#fb923c", "#ffedd5", f"⛏ ARTEFACT FOUND: {client_name}"
        elif kind == "custom":
            bg, border, sub_fg, head = "#581c87", "#c084fc", "#f3e8ff", f"★ {reason.split(':',1)[-1].strip().upper()}: {client_name}"
        elif kind == "inv_full":
            bg, border, sub_fg, head = "#78350f", "#fbbf24", "#fef3c7", f"! INVENTORY FULL: {client_name}"
        elif kind == "crafting":
            bg, border, sub_fg, head = "#14532d", "#4ade80", "#dcfce7", f"✓ CRAFTING DONE: {client_name}"
        elif kind == "lobby":
            bg, border, sub_fg, head = "#7f1d1d", "#f87171", "#fecaca", f"⏱ LOBBY TIMER: {client_name}"
        else:
            bg, border, sub_fg, head = "#7f1d1d", "#ef4444", "#fecaca", f"ALERT: {client_name}"

        self.configure(bg=bg, highlightbackground=border)
        self.frame.configure(bg=bg)
        self.title_lbl.configure(text=head, bg=bg, fg="#ffffff")
        self.sub_lbl.configure(text=f"{reason}  •  Click to open", bg=bg, fg=sub_fg)
        self.update_idletasks()
        w = max(270, self.winfo_reqwidth())
        h = max(62, self.winfo_reqheight())
        sw = self.winfo_screenwidth()
        sh = self.winfo_screenheight()
        self.geometry(f"{w}x{h}+{sw - w - 20}+{sh - h - 70}")
        self.deiconify()
        self.lift()
        if self._hide_after_id:
            try:
                self.after_cancel(self._hide_after_id)
            except Exception:
                pass
        self._hide_after_id = self.after(5000, self.withdraw)

    def _on_click(self, _event) -> None:
        self.withdraw()
        if self._target_hwnd:
            self.app.switch_to_client(self._target_hwnd)


class PreviewWindow(tk.Toplevel):
    """Shows live captured thumbnails of all RS3 clients (even behind browser)."""

    def __init__(self, master: "RS3AlertWatcherApp") -> None:
        super().__init__(master)
        self.app = master
        self.title("Live Background Capture Preview")
        self.configure(bg=BG_MAIN)
        self.geometry("680x420")
        self.protocol("WM_DELETE_WINDOW", self._on_close)

        tk.Label(
            self,
            text="Live preview of captured RS3 windows (confirm they are NOT black when behind Chrome)",
            bg=BG_MAIN,
            fg=FG_MUTED,
            font=("Segoe UI", 9),
            pady=8,
        ).pack(fill="x")

        self.grid_frame = tk.Frame(self, bg=BG_MAIN, padx=10, pady=6)
        self.grid_frame.pack(fill="both", expand=True)
        self._cards: Dict[int, Tuple[tk.Frame, tk.Label, tk.Label]] = {}
        self._photos: Dict[int, ImageTk.PhotoImage] = {}

    def _on_close(self) -> None:
        self.app.set_preview_enabled(False)
        self.destroy()

    def update_previews(self, clients: List[RSClientWindow]) -> None:
        if not self.winfo_exists():
            return
        hwnds = [c.hwnd for c in clients]
        if list(self._cards.keys()) != hwnds:
            for child in self.grid_frame.winfo_children():
                child.destroy()
            self._cards.clear()
            self._photos.clear()
            for idx, c in enumerate(clients):
                r, col = divmod(idx, 3)
                card = tk.Frame(
                    self.grid_frame,
                    bg=BG_CARD,
                    highlightthickness=1,
                    highlightbackground=BORDER,
                    padx=6,
                    pady=6,
                )
                card.grid(row=r, column=col, padx=6, pady=6, sticky="nsew")
                img_lbl = tk.Label(
                    card,
                    text="Waiting for frame...",
                    bg="#000000",
                    fg=FG_MUTED,
                    width=24,
                    height=6,
                    font=("Segoe UI", 8),
                )
                img_lbl.pack()
                txt_lbl = tk.Label(
                    card,
                    text=self.app.client_names.get(c.hwnd, f"RS {idx + 1}"),
                    bg=BG_CARD,
                    fg=FG_TEXT,
                    font=("Segoe UI", 9, "bold"),
                    pady=4,
                )
                txt_lbl.pack(fill="x")
                self._cards[c.hwnd] = (card, img_lbl, txt_lbl)

        for idx, c in enumerate(clients):
            h = c.hwnd
            if h not in self._cards:
                continue
            card, img_lbl, txt_lbl = self._cards[h]
            m = self.app.visual_watcher.get_metrics(h)
            name = self.app.client_names.get(h, f"RS {idx + 1}")
            status = "OK" if m.capture_ok else (m.capture_error or "No frame")
            kind = self.app.alerting_kinds.get(h)
            fg = CYAN_SEREN if kind == "seren" else (RED_ALERT if kind else FG_TEXT)
            txt_lbl.configure(
                text=f"{name}  |  Match: {m.visual_score:.0f}%  ({status})",
                fg=fg,
            )
            if m.thumbnail_rgb is not None:
                im = Image.fromarray(m.thumbnail_rgb)
                photo = ImageTk.PhotoImage(im)
                self._photos[h] = photo
                img_lbl.configure(image=photo, text="", width=192, height=108)


class RS3AlertWatcherApp(tk.Tk):
    """Main Tkinter application window."""

    def __init__(
        self,
        start_hidden_cli: bool = False,
        instance_guard: Optional[SingleInstanceGuard] = None,
    ) -> None:
        super().__init__()
        self._instance_guard = instance_guard
        self.title("RS3 Multi-Client Alert Watcher (Win 11)")
        self.configure(bg=BG_MAIN)
        sh = self.winfo_screenheight()
        init_h = min(920, max(680, sh - 90))
        self.geometry(f"1100x{init_h}+80+20")
        self.minsize(920, 600)

        self.visual_settings = VisualSettings()
        self.audio_settings = AudioSettings()
        self.action_settings = AlertActionSettings()
        self.custom_snips: List[CustomSnipRule] = []
        self.process_filter = "rs2client"
        self.saved_slot_names: Dict[str, str] = {}
        self.saved_mini_pos: Tuple[Optional[int], Optional[int]] = (None, None)

        self.load_settings()

        self._settings_corrupt = getattr(self, "_settings_corrupt", False)
        self.monitoring = True
        self._closing = False
        self.clients: List[RSClientWindow] = []
        self.client_names: Dict[int, str] = {}
        self.client_slots: Dict[int, int] = {}
        self.paused_clients: set[int] = set()
        self.client_last_active: Dict[int, float] = {}
        self.lobby_alerted_for: set[int] = set()
        self.alerting_clients: Dict[int, float] = {}
        self.alerting_reasons: Dict[int, str] = {}
        self.alerting_kinds: Dict[int, str] = {}
        self.last_trigger_ts: Dict[int, float] = {}
        self._return_hwnd: int = 0
        self._event_queue: "queue.Queue[Tuple[int, str, float]]" = queue.Queue()
        self._row_widgets: Dict[int, dict] = {}
        self._preview_win: Optional[PreviewWindow] = None
        self._snips_win: Optional[ManageSnipsWindow] = None
        self._last_client_scan = 0.0

        self.notifier = AlertNotifier(APP_DIR)
        self.visual_watcher = VisualFlashWatcher(self.visual_settings, self._on_detector_trigger)
        self.visual_watcher.set_custom_snips(self.custom_snips)
        self.audio_watcher = AudioPeakWatcher(self.audio_settings, self._on_detector_trigger)

        self._build_ui()

        self.mini_bar = MiniBarWindow(self)
        if not self.action_settings.mini_bar:
            self.mini_bar.withdraw()
        self.toast = AlertPopupToast(self)
        self.cursor_tooltip = CursorTooltipWindow(self)

        self.tray = SystemTrayManager(
            on_open=lambda: self.after(0, self.show_from_tray),
            on_toggle_minibar=lambda: self.after(0, self._toggle_minibar_from_tray),
            on_clear_alerts=lambda: self.after(0, self.clear_all_alerts),
            on_toggle_pause=lambda: self.after(0, self._toggle_monitoring),
            on_exit=lambda: self.after(0, self.quit_app),
        )
        self.tray_available = self.tray.start()

        self.hotkey_listener = GlobalHotkeyListener(
            on_pressed=lambda: self.after(0, self.smart_jump_or_return)
        )
        self.hotkey_listener.start(self.action_settings.jump_hotkey)

        self.visual_watcher.start()
        self.audio_watcher.start()

        self.protocol("WM_DELETE_WINDOW", self._on_window_close_clicked)
        if self._instance_guard is not None:
            self._instance_guard.start_show_listener(lambda: self.after(0, self.show_from_tray))
        self._refresh_clients()
        if (start_hidden_cli or self.action_settings.start_minimized) and self.tray_available:
            self.withdraw()
        self.after(120, self._ui_tick)

    # ---------- Persistence ----------
    def load_settings(self) -> None:
        if not os.path.isfile(SETTINGS_PATH):
            return
        try:
            with open(SETTINGS_PATH, "r", encoding="utf-8") as f:
                data = json.load(f)
            v = data.get("visual", {})
            self.visual_settings.enabled = bool(v.get("enabled", True))
            self.visual_settings.seren_enabled = bool(v.get("seren_enabled", True))
            self.visual_settings.inv_full_enabled = bool(v.get("inv_full_enabled", True))
            self.visual_settings.progress_enabled = bool(v.get("progress_enabled", True))
            self.visual_settings.progress_alert_pct = int(v.get("progress_alert_pct", 100))
            self.visual_settings.arch_popup_enabled = bool(v.get("arch_popup_enabled", True))
            self.visual_settings.engine = str(v.get("engine", "wgc"))
            self.visual_settings.mode = str(v.get("mode", "both"))
            rgb = v.get("target_rgb", [255, 0, 255])
            if isinstance(rgb, list) and len(rgb) == 3:
                self.visual_settings.target_rgb = (int(rgb[0]), int(rgb[1]), int(rgb[2]))
            self.visual_settings.tolerance = int(v.get("tolerance", 45))
            self.visual_settings.threshold_pct = float(v.get("threshold_pct", 15.0))
            self.visual_settings.interval_ms = int(v.get("interval_ms", 200))

            a = data.get("audio", {})
            self.audio_settings.enabled = bool(a.get("enabled", True))
            self.audio_settings.threshold = float(a.get("threshold", 0.015))

            act = data.get("actions", {})
            self.action_settings.taskbar_flash = bool(act.get("taskbar_flash", True))
            self.action_settings.taskbar_flash_continuous = bool(
                act.get("taskbar_flash_continuous", False)
            )
            self.action_settings.taskbar_red_progress = bool(
                act.get("taskbar_red_progress", False)
            )
            self.action_settings.play_sound = bool(act.get("play_sound", False))
            self.action_settings.sound_file = str(act.get("sound_file", ""))
            self.action_settings.sound_volume = int(act.get("sound_volume", 80))
            self.action_settings.seren_sound_enabled = bool(
                act.get("seren_sound_enabled", True)
            )
            self.action_settings.seren_sound_file = str(act.get("seren_sound_file", ""))
            self.action_settings.tts_enabled = bool(act.get("tts_enabled", False))
            self.action_settings.tts_template = str(act.get("tts_template", "{name} alert"))
            self.action_settings.popup_banner = bool(act.get("popup_banner", True))
            self.action_settings.cursor_tooltip = bool(act.get("cursor_tooltip", True))
            self.action_settings.mini_bar = bool(act.get("mini_bar", True))
            self.action_settings.minimize_to_tray = bool(act.get("minimize_to_tray", True))
            self.action_settings.start_minimized = bool(act.get("start_minimized", False))
            self.action_settings.jump_hotkey = str(act.get("jump_hotkey", "Alt+Q"))
            self.action_settings.lobby_timer_enabled = bool(act.get("lobby_timer_enabled", True))
            self.action_settings.lobby_timer_minutes = float(act.get("lobby_timer_minutes", 13.0))
            self.action_settings.auto_clear_on_focus = bool(act.get("auto_clear_on_focus", True))
            self.action_settings.alert_once_until_focused = bool(
                act.get("alert_once_until_focused", True)
            )
            self.action_settings.ignore_focused_client = bool(
                act.get("ignore_focused_client", True)
            )
            self.action_settings.cooldown_sec = float(act.get("cooldown_sec", 3.0))

            self.process_filter = str(data.get("process_filter", "rs2client"))
            self.saved_slot_names = dict(data.get("slot_names", {}))
            mp = data.get("mini_pos")
            if isinstance(mp, list) and len(mp) == 2:
                self.saved_mini_pos = (int(mp[0]), int(mp[1]))

            loaded_snips: List[CustomSnipRule] = []
            for item in data.get("custom_snips", []):
                try:
                    loaded_snips.append(
                        CustomSnipRule(
                            snip_id=str(item["snip_id"]),
                            name=str(item["name"]),
                            image_path=str(item["image_path"]),
                            enabled=bool(item.get("enabled", True)),
                            color_mode=str(item.get("color_mode", "gray")),
                            trigger_on=str(item.get("trigger_on", "appears")),
                            threshold=float(item.get("threshold", 0.82)),
                        )
                    )
                except Exception:
                    continue
            self.custom_snips = loaded_snips
            self._settings_corrupt = False
        except Exception as exc:
            self._settings_corrupt = True
            LOG.exception("Failed to load settings.json: %s", exc)

    def save_settings(self) -> None:
        if getattr(self, "_settings_corrupt", False):
            return
        data = {
            "visual": {
                "enabled": self.visual_settings.enabled,
                "seren_enabled": self.visual_settings.seren_enabled,
                "inv_full_enabled": self.visual_settings.inv_full_enabled,
                "progress_enabled": self.visual_settings.progress_enabled,
                "progress_alert_pct": self.visual_settings.progress_alert_pct,
                "arch_popup_enabled": self.visual_settings.arch_popup_enabled,
                "engine": self.visual_settings.engine,
                "mode": self.visual_settings.mode,
                "target_rgb": list(self.visual_settings.target_rgb),
                "tolerance": self.visual_settings.tolerance,
                "threshold_pct": self.visual_settings.threshold_pct,
                "interval_ms": self.visual_settings.interval_ms,
            },
            "audio": {
                "enabled": self.audio_settings.enabled,
                "threshold": self.audio_settings.threshold,
            },
            "actions": {
                "taskbar_flash": self.action_settings.taskbar_flash,
                "taskbar_flash_continuous": self.action_settings.taskbar_flash_continuous,
                "taskbar_red_progress": self.action_settings.taskbar_red_progress,
                "play_sound": self.action_settings.play_sound,
                "sound_file": self.action_settings.sound_file,
                "sound_volume": self.action_settings.sound_volume,
                "seren_sound_enabled": self.action_settings.seren_sound_enabled,
                "seren_sound_file": self.action_settings.seren_sound_file,
                "tts_enabled": self.action_settings.tts_enabled,
                "tts_template": self.action_settings.tts_template,
                "popup_banner": self.action_settings.popup_banner,
                "cursor_tooltip": self.action_settings.cursor_tooltip,
                "mini_bar": self.action_settings.mini_bar,
                "minimize_to_tray": self.action_settings.minimize_to_tray,
                "start_minimized": self.action_settings.start_minimized,
                "jump_hotkey": self.action_settings.jump_hotkey,
                "lobby_timer_enabled": self.action_settings.lobby_timer_enabled,
                "lobby_timer_minutes": self.action_settings.lobby_timer_minutes,
                "auto_clear_on_focus": self.action_settings.auto_clear_on_focus,
                "alert_once_until_focused": self.action_settings.alert_once_until_focused,
                "ignore_focused_client": self.action_settings.ignore_focused_client,
                "cooldown_sec": self.action_settings.cooldown_sec,
            },
            "process_filter": self.process_filter,
            "slot_names": self.saved_slot_names,
            "mini_pos": list(self.saved_mini_pos) if self.saved_mini_pos[0] is not None else None,
            "custom_snips": [
                {
                    "snip_id": r.snip_id,
                    "name": r.name,
                    "image_path": r.image_path,
                    "enabled": r.enabled,
                    "color_mode": r.color_mode,
                    "trigger_on": r.trigger_on,
                    "threshold": r.threshold,
                }
                for r in self.custom_snips
            ],
        }
        try:
            tmp_path = SETTINGS_PATH + ".tmp"
            bak_path = SETTINGS_PATH + ".bak"
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2)
                f.flush()
                os.fsync(f.fileno())
            if os.path.isfile(SETTINGS_PATH):
                try:
                    shutil.copy2(SETTINGS_PATH, bak_path)
                except Exception:
                    pass
            os.replace(tmp_path, SETTINGS_PATH)
        except Exception as exc:
            LOG.exception("Failed to save settings.json: %s", exc)

    # ---------- UI Construction ----------
    def _build_ui(self) -> None:
        style = ttk.Style(self)
        try:
            style.theme_use("clam")
        except Exception:
            pass
        style.configure("TCombobox", fieldbackground=BG_INPUT, background=BG_CARD, foreground=FG_TEXT)
        style.map(
            "TCombobox",
            fieldbackground=[("readonly", BG_INPUT)],
            foreground=[("readonly", FG_TEXT)],
            selectbackground=[("readonly", BG_INPUT)],
            selectforeground=[("readonly", FG_TEXT)],
        )
        style.configure(
            "Vertical.TScrollbar",
            background=BG_CARD,
            troughcolor=BG_MAIN,
            bordercolor=BG_MAIN,
            arrowcolor=FG_MUTED,
        )
        style.configure(
            "Horizontal.TProgressbar",
            troughcolor=BG_INPUT,
            background=ACCENT,
            bordercolor=BG_INPUT,
            lightcolor=ACCENT,
            darkcolor=ACCENT,
        )

        # ---- Top Header (fixed) ----
        header = tk.Frame(self, bg="#090e1a", padx=16, pady=9)
        header.pack(fill="x", side="top")

        title_box = tk.Frame(header, bg="#090e1a")
        title_box.pack(side="left")
        tk.Label(
            title_box,
            text="RS3 Multi-Client Alert Watcher",
            bg="#090e1a",
            fg=FG_TEXT,
            font=("Segoe UI", 14, "bold"),
        ).pack(anchor="w")
        self.status_lbl = tk.Label(
            title_box,
            text="Scanning for RuneScape clients...",
            bg="#090e1a",
            fg=ACCENT,
            font=("Segoe UI", 9),
        )
        self.status_lbl.pack(anchor="w")

        btn_box = tk.Frame(header, bg="#090e1a")
        btn_box.pack(side="right")

        self._mk_btn(
            btn_box, "+ Snip & Watch", self.start_snip_capture, bg=PURPLE_CUSTOM, fg="#ffffff"
        ).pack(side="left", padx=3)

        self.btn_snips = self._mk_btn(
            btn_box, f"Snips ({len(self.custom_snips)})", self.open_snips_manager, bg="#4c1d95", fg="#ffffff"
        )
        self.btn_snips.pack(side="left", padx=3)

        self.btn_monitor = self._mk_btn(
            btn_box, "Pause", self._toggle_monitoring, bg="#1e293b", fg=FG_TEXT
        )
        self.btn_monitor.pack(side="left", padx=3)

        self._mk_btn(
            btn_box, "Clear All", self.clear_all_alerts, bg="#334155", fg=FG_TEXT
        ).pack(side="left", padx=3)

        self._mk_btn(
            btn_box, "Live Preview", self._open_preview, bg="#0369a1", fg="#ffffff"
        ).pack(side="left", padx=3)

        self._mk_btn(
            btn_box, "Hide to Tray", self.hide_to_tray, bg="#0f766e", fg="#ffffff"
        ).pack(side="left", padx=3)

        self._mk_btn(
            btn_box, "Quit", self.quit_app, bg="#7f1d1d", fg="#ffffff"
        ).pack(side="left", padx=3)

        # ---- Bottom Activity Log (fixed at bottom so always visible) ----
        log_card = tk.Frame(
            self, bg=BG_CARD, highlightthickness=1, highlightbackground=BORDER, padx=10, pady=5
        )
        log_card.pack(fill="x", side="bottom", padx=14, pady=(4, 8))
        self.log_lbl = tk.Label(
            log_card,
            text="Ready. Click 'Hide to Tray' to keep this running silently near your Windows clock.",
            bg=BG_CARD,
            fg=FG_MUTED,
            font=("Consolas", 9),
            anchor="w",
        )
        self.log_lbl.pack(fill="x")

        # ---- Scrollable Middle Body ----
        scroll_wrap = tk.Frame(self, bg=BG_MAIN)
        scroll_wrap.pack(fill="both", expand=True)

        self._canvas = tk.Canvas(scroll_wrap, bg=BG_MAIN, highlightthickness=0)
        self._vscroll = ttk.Scrollbar(scroll_wrap, orient="vertical", command=self._canvas.yview)
        self._canvas.configure(yscrollcommand=self._vscroll.set)

        self._vscroll.pack(side="right", fill="y")
        self._canvas.pack(side="left", fill="both", expand=True)

        body = tk.Frame(self._canvas, bg=BG_MAIN)
        self._body_win = self._canvas.create_window((0, 0), window=body, anchor="nw")

        body.bind(
            "<Configure>",
            lambda _e: self._canvas.configure(scrollregion=self._canvas.bbox("all")),
        )
        self._canvas.bind(
            "<Configure>",
            lambda e: self._canvas.itemconfigure(self._body_win, width=e.width),
        )

        def _on_mousewheel(event):
            if self._canvas.winfo_exists():
                bbox = self._canvas.bbox("all")
                if bbox and (bbox[3] - bbox[1]) > self._canvas.winfo_height():
                    self._canvas.yview_scroll(int(-1 * (event.delta / 120)), "units")

        self.bind_all("<MouseWheel>", _on_mousewheel)

        # ---- Tracked Clients Card ----
        clients_card = tk.Frame(
            body, bg=BG_CARD, highlightthickness=1, highlightbackground=BORDER, padx=12, pady=7
        )
        clients_card.pack(fill="x", padx=14, pady=(6, 6))

        c_hdr = tk.Frame(clients_card, bg=BG_CARD)
        c_hdr.pack(fill="x", pady=(0, 4))
        tk.Label(
            c_hdr,
            text="Active RuneScape Clients",
            bg=BG_CARD,
            fg=FG_TEXT,
            font=("Segoe UI", 11, "bold"),
        ).pack(side="left")
        tk.Label(
            c_hdr,
            text="Cyan = Seren  •  Amber = Inv Full  •  Green = Craft Done  •  Red = Alert / Lobby",
            bg=BG_CARD,
            fg=FG_MUTED,
            font=("Segoe UI", 9),
        ).pack(side="right")

        self.clients_container = tk.Frame(clients_card, bg=BG_CARD)
        self.clients_container.pack(fill="x")

        # ---- Two Columns: Detection Sources | Alert Actions ----
        mid = tk.Frame(body, bg=BG_MAIN)
        mid.pack(fill="both", expand=True, padx=14, pady=(2, 8))
        mid.columnconfigure(0, weight=1)
        mid.columnconfigure(1, weight=1)
        mid.rowconfigure(0, weight=1)

        # LEFT CARD: Detection Sources
        left = tk.Frame(
            mid, bg=BG_CARD, highlightthickness=1, highlightbackground=BORDER, padx=12, pady=8
        )
        left.grid(row=0, column=0, sticky="nsew", padx=(0, 6))

        tk.Label(
            left,
            text="1. Detection Sources (Visual, Audio, Chat & Lobby)",
            bg=BG_CARD,
            fg=FG_TEXT,
            font=("Segoe UI", 11, "bold"),
        ).pack(anchor="w", pady=(0, 4))

        # Visual Section
        self.var_vis_enabled = tk.BooleanVar(value=self.visual_settings.enabled)
        self._mk_check(
            left,
            "Visual Flash / Pop-up Detector (Works 100% Muted)",
            self.var_vis_enabled,
            self._apply_settings,
            bold=True,
        ).pack(anchor="w")

        col_row = tk.Frame(left, bg=BG_CARD, pady=3)
        col_row.pack(fill="x", padx=(18, 0))
        tk.Label(col_row, text="Flash Color:", bg=BG_CARD, fg=FG_MUTED, font=("Segoe UI", 9)).pack(
            side="left"
        )
        self.color_swatch = tk.Button(
            col_row,
            text=rgb_to_hex(self.visual_settings.target_rgb).upper(),
            bg=rgb_to_hex(self.visual_settings.target_rgb),
            fg="#000000" if sum(self.visual_settings.target_rgb) > 380 else "#ffffff",
            font=("Segoe UI", 9, "bold"),
            relief="flat",
            padx=8,
            pady=1,
            cursor="hand2",
            command=self._pick_color,
        )
        self.color_swatch.pack(side="left", padx=6)

        for _cname, crgb in COLOR_PRESETS:
            tk.Button(
                col_row,
                text="",
                bg=rgb_to_hex(crgb),
                width=2,
                height=1,
                relief="flat",
                cursor="hand2",
                command=lambda rgb=crgb: self._set_target_rgb(rgb),
            ).pack(side="left", padx=2)

        me_row = tk.Frame(left, bg=BG_CARD, pady=2)
        me_row.pack(fill="x", padx=(18, 0))
        tk.Label(me_row, text="Mode:", bg=BG_CARD, fg=FG_MUTED, font=("Segoe UI", 9)).pack(
            side="left"
        )
        self.var_vis_mode = tk.StringVar(value=self.visual_settings.mode)
        mode_cb = ttk.Combobox(
            me_row, textvariable=self.var_vis_mode, values=["both", "tint", "solid"], state="readonly", width=8
        )
        mode_cb.pack(side="left", padx=(4, 12))
        mode_cb.bind("<<ComboboxSelected>>", lambda _e: self._apply_settings())

        tk.Label(me_row, text="Capture:", bg=BG_CARD, fg=FG_MUTED, font=("Segoe UI", 9)).pack(
            side="left"
        )
        self.var_vis_engine = tk.StringVar(value=self.visual_settings.engine)
        eng_cb = ttk.Combobox(
            me_row, textvariable=self.var_vis_engine, values=["wgc", "printwindow"], state="readonly", width=12
        )
        eng_cb.pack(side="left", padx=4)
        eng_cb.bind("<<ComboboxSelected>>", lambda _e: self._apply_settings())

        self.var_vis_thresh = tk.DoubleVar(value=self.visual_settings.threshold_pct)
        self._mk_slider(left, "Trigger Threshold (%)", self.var_vis_thresh, 3, 75, 1, indent=18)
        self.var_vis_tol = tk.IntVar(value=self.visual_settings.tolerance)
        self._mk_slider(left, "Color Tolerance (RGB)", self.var_vis_tol, 15, 110, 1, indent=18)
        self.var_vis_interval = tk.IntVar(value=self.visual_settings.interval_ms)
        self._mk_slider(left, "Scan Interval (ms)", self.var_vis_interval, 100, 500, 25, indent=18)

        ttk.Separator(left, orient="horizontal").pack(fill="x", pady=5)

        # Audio Section
        self.var_aud_enabled = tk.BooleanVar(value=self.audio_settings.enabled)
        self._mk_check(
            left,
            "Per-Client Audio Peak Detector (WASAPI)",
            self.var_aud_enabled,
            self._apply_settings,
            bold=True,
        ).pack(anchor="w")
        self.var_aud_thresh = tk.DoubleVar(value=self.audio_settings.threshold * 100.0)
        self._mk_slider(left, "Audio Peak Threshold (%)", self.var_aud_thresh, 0.2, 30.0, 0.2, indent=18)

        ttk.Separator(left, orient="horizontal").pack(fill="x", pady=5)

        # Chat Detectors: Seren Spirit + Inventory Full
        self.var_seren_enabled = tk.BooleanVar(value=self.visual_settings.seren_enabled)
        self._mk_check(
            left,
            "Detect Seren Spirits in Chat (\"A Seren spirit appears...\")",
            self.var_seren_enabled,
            self._apply_settings,
            bold=True,
        ).pack(anchor="w")

        self.var_inv_enabled = tk.BooleanVar(value=self.visual_settings.inv_full_enabled)
        self._mk_check(
            left,
            "Detect Inventory Full in Chat (\"not enough inventory space\")",
            self.var_inv_enabled,
            self._apply_settings,
            bold=True,
        ).pack(anchor="w")

        # Make-X Progress Bar Auto-Detector
        self.var_prog_enabled = tk.BooleanVar(value=self.visual_settings.progress_enabled)
        self._mk_check(
            left,
            "Detect Make-X Progress Bar (Auto-locates anywhere on screen)",
            self.var_prog_enabled,
            self._apply_settings,
            bold=True,
        ).pack(anchor="w")
        self.var_prog_pct = tk.IntVar(value=self.visual_settings.progress_alert_pct)
        self._mk_slider(
            left, "Alert at % (100 = On Finish)", self.var_prog_pct, 70, 100, 5, indent=18
        )

        # Archaeology Artefact Popup Detector
        self.var_arch_enabled = tk.BooleanVar(value=self.visual_settings.arch_popup_enabled)
        self._mk_check(
            left,
            "Detect Archaeology Artefact Popup (\"You find: ... (damaged)!\")",
            self.var_arch_enabled,
            self._apply_settings,
            bold=True,
        ).pack(anchor="w")

        ttk.Separator(left, orient="horizontal").pack(fill="x", pady=5)

        # Lobby / Idle Timer
        self.var_lobby_enabled = tk.BooleanVar(value=self.action_settings.lobby_timer_enabled)
        self._mk_check(
            left,
            "Idle / Lobby Warning Timer per Client (auto-resets on focus)",
            self.var_lobby_enabled,
            self._apply_settings,
            bold=True,
        ).pack(anchor="w")
        self.var_lobby_min = tk.DoubleVar(value=self.action_settings.lobby_timer_minutes)
        self._mk_slider(left, "Lobby Warning (min)", self.var_lobby_min, 3.0, 15.0, 0.5, indent=18)

        # RIGHT CARD: Alert Actions
        right = tk.Frame(
            mid, bg=BG_CARD, highlightthickness=1, highlightbackground=BORDER, padx=12, pady=8
        )
        right.grid(row=0, column=1, sticky="nsew", padx=(6, 0))

        tk.Label(
            right,
            text="2. Alert Actions & Tray Settings",
            bg=BG_CARD,
            fg=FG_TEXT,
            font=("Segoe UI", 11, "bold"),
        ).pack(anchor="w", pady=(0, 4))

        self.var_tb_flash = tk.BooleanVar(value=self.action_settings.taskbar_flash)
        self._mk_check(
            right,
            "Windows 11 Taskbar Red Highlight (FlashWindowEx)",
            self.var_tb_flash,
            self._apply_settings,
            bold=True,
        ).pack(anchor="w")

        self.var_tb_cont = tk.BooleanVar(value=self.action_settings.taskbar_flash_continuous)
        self._mk_check(
            right, "Keep blinking continuously until clicked", self.var_tb_cont, self._apply_settings
        ).pack(anchor="w", padx=(18, 0))

        self.var_tb_prog = tk.BooleanVar(value=self.action_settings.taskbar_red_progress)
        self._mk_check(
            right, "Taskbar Solid Red Progress Fill (ITaskbarList3)", self.var_tb_prog, self._apply_settings
        ).pack(anchor="w")

        self.var_mini_bar = tk.BooleanVar(value=self.action_settings.mini_bar)
        self._mk_check(
            right,
            "Always-on-Top Mini Switcher Bar (Cyan=Seren, Red=Alert)",
            self.var_mini_bar,
            self._apply_settings,
            bold=True,
        ).pack(anchor="w", pady=(2, 0))

        self.var_popup = tk.BooleanVar(value=self.action_settings.popup_banner)
        self._mk_check(
            right, "Show Clickable Corner Popup Toast", self.var_popup, self._apply_settings
        ).pack(anchor="w")

        self.var_cursor_tip = tk.BooleanVar(value=self.action_settings.cursor_tooltip)
        self._mk_check(
            right,
            "Show Alert Tooltip on Mouse Cursor (Alt1 Style)",
            self.var_cursor_tip,
            self._apply_settings,
            bold=True,
        ).pack(anchor="w")

        ttk.Separator(right, orient="horizontal").pack(fill="x", pady=5)

        # Seren Spirit Separate Sound
        self.var_seren_snd = tk.BooleanVar(value=self.action_settings.seren_sound_enabled)
        self._mk_check(
            right,
            "Play Separate Sound for Seren Spirits (Sparkle Chime / MP3)",
            self.var_seren_snd,
            self._apply_settings,
            bold=True,
        ).pack(anchor="w")

        ss_row = tk.Frame(right, bg=BG_CARD, pady=2)
        ss_row.pack(fill="x", padx=(18, 0))
        self.var_seren_snd_file = tk.StringVar(value=self.action_settings.seren_sound_file)
        tk.Entry(
            ss_row,
            textvariable=self.var_seren_snd_file,
            bg=BG_INPUT,
            fg=FG_TEXT,
            insertbackground=FG_TEXT,
            relief="flat",
            font=("Segoe UI", 9),
        ).pack(side="left", fill="x", expand=True, ipady=2)
        self._mk_btn(ss_row, "Browse", self._browse_seren_sound, bg="#334155", fg=FG_TEXT).pack(
            side="left", padx=4
        )
        self._mk_btn(ss_row, "Test", self._test_seren_sound, bg=CYAN_SEREN_DARK, fg="#ffffff").pack(
            side="left"
        )

        # Regular Alert Sound
        self.var_sound = tk.BooleanVar(value=self.action_settings.play_sound)
        self._mk_check(
            right, "Play Custom Sound for Other Alerts (MP3 / WAV)", self.var_sound, self._apply_settings
        ).pack(anchor="w", pady=(3, 0))

        snd_row = tk.Frame(right, bg=BG_CARD, pady=2)
        snd_row.pack(fill="x", padx=(18, 0))
        self.var_sound_file = tk.StringVar(value=self.action_settings.sound_file)
        tk.Entry(
            snd_row,
            textvariable=self.var_sound_file,
            bg=BG_INPUT,
            fg=FG_TEXT,
            insertbackground=FG_TEXT,
            relief="flat",
            font=("Segoe UI", 9),
        ).pack(side="left", fill="x", expand=True, ipady=2)
        self._mk_btn(snd_row, "Browse", self._browse_sound, bg="#334155", fg=FG_TEXT).pack(
            side="left", padx=4
        )
        self._mk_btn(snd_row, "Test", self._test_sound, bg="#0369a1", fg="#ffffff").pack(side="left")

        self.var_sound_vol = tk.IntVar(value=self.action_settings.sound_volume)
        self._mk_slider(right, "Sound Volume (%)", self.var_sound_vol, 5, 100, 5, indent=18)

        # TTS
        self.var_tts = tk.BooleanVar(value=self.action_settings.tts_enabled)
        self._mk_check(
            right, "Speak Alert & Client Name (Windows TTS)", self.var_tts, self._apply_settings
        ).pack(anchor="w", pady=(2, 0))

        tts_row = tk.Frame(right, bg=BG_CARD, pady=2)
        tts_row.pack(fill="x", padx=(18, 0))
        self.var_tts_tpl = tk.StringVar(value=self.action_settings.tts_template)
        ent_tts = tk.Entry(
            tts_row,
            textvariable=self.var_tts_tpl,
            bg=BG_INPUT,
            fg=FG_TEXT,
            insertbackground=FG_TEXT,
            relief="flat",
            font=("Segoe UI", 9),
        )
        ent_tts.pack(side="left", fill="x", expand=True, ipady=2)
        ent_tts.bind("<FocusOut>", lambda _e: self._apply_settings())
        self._mk_btn(tts_row, "Test TTS", self._test_tts, bg="#0369a1", fg="#ffffff").pack(
            side="left", padx=(4, 0)
        )

        ttk.Separator(right, orient="horizontal").pack(fill="x", pady=5)

        # Smart Jump & Return Hotkey Row
        hk_row = tk.Frame(right, bg=BG_CARD, pady=3)
        hk_row.pack(fill="x")
        tk.Label(
            hk_row,
            text="Smart Jump & Return Hotkey:",
            bg=BG_CARD,
            fg="#38bdf8",
            font=("Segoe UI", 9, "bold"),
        ).pack(side="left")
        self.var_jump_hk = tk.StringVar(value=self.action_settings.jump_hotkey)
        hk_cb = ttk.Combobox(
            hk_row,
            textvariable=self.var_jump_hk,
            values=list(HOTKEY_OPTIONS.keys()),
            state="readonly",
            width=12,
        )
        hk_cb.pack(side="left", padx=6)
        hk_cb.bind("<<ComboboxSelected>>", lambda _e: self._apply_settings())
        tk.Label(
            hk_row,
            text="(Jumps to alert → returns to Chrome!)",
            bg=BG_CARD,
            fg=FG_MUTED,
            font=("Segoe UI", 8),
        ).pack(side="left")

        ttk.Separator(right, orient="horizontal").pack(fill="x", pady=4)

        # Behavior & Tray & Autostart toggles
        self.var_min_tray = tk.BooleanVar(value=self.action_settings.minimize_to_tray)
        self._mk_check(
            right,
            "Hide to System Tray (near clock) when clicking X",
            self.var_min_tray,
            self._apply_settings,
            bold=True,
        ).pack(anchor="w")

        startup_row = tk.Frame(right, bg=BG_CARD)
        startup_row.pack(fill="x")
        self.var_autostart = tk.BooleanVar(value=is_autostart_enabled())
        self._mk_check(
            startup_row,
            "Start with Windows",
            self.var_autostart,
            self._on_autostart_toggle,
        ).pack(side="left")
        self.var_start_min = tk.BooleanVar(value=self.action_settings.start_minimized)
        self._mk_check(
            startup_row,
            "Start hidden in Tray (Silent)",
            self.var_start_min,
            self._apply_settings,
        ).pack(side="left", padx=(12, 0))

        self.var_auto_clear = tk.BooleanVar(value=self.action_settings.auto_clear_on_focus)
        self._mk_check(
            right, "Auto-clear alert when I focus that client", self.var_auto_clear, self._apply_settings
        ).pack(anchor="w")

        self.var_alert_once = tk.BooleanVar(value=self.action_settings.alert_once_until_focused)
        self._mk_check(
            right,
            "Alert Once Until Focused (No Repeating / Static Red Taskbar)",
            self.var_alert_once,
            self._apply_settings,
            bold=True,
        ).pack(anchor="w")

        self.var_ignore_fg = tk.BooleanVar(value=self.action_settings.ignore_focused_client)
        self._mk_check(
            right,
            "Ignore alerts on whichever RS3 client is currently in front",
            self.var_ignore_fg,
            self._apply_settings,
        ).pack(anchor="w")

        self.var_cooldown = tk.DoubleVar(value=self.action_settings.cooldown_sec)
        self._mk_slider(right, "Re-alert Cooldown (sec)", self.var_cooldown, 1.0, 15.0, 0.5)

    def _mk_btn(self, parent, text, cmd, bg="#334155", fg="#ffffff") -> tk.Button:
        return tk.Button(
            parent,
            text=text,
            command=cmd,
            bg=bg,
            fg=fg,
            activebackground=ACCENT_DARK,
            activeforeground="#ffffff",
            relief="flat",
            font=("Segoe UI", 9, "bold"),
            padx=9,
            pady=3,
            cursor="hand2",
        )

    def _mk_check(self, parent, text, var, cmd, bold=False) -> tk.Checkbutton:
        return tk.Checkbutton(
            parent,
            text=text,
            variable=var,
            command=cmd,
            bg=BG_CARD,
            fg=FG_TEXT if bold else "#cbd5e1",
            selectcolor=BG_INPUT,
            activebackground=BG_CARD,
            activeforeground=FG_TEXT,
            font=("Segoe UI", 9, "bold" if bold else "normal"),
            cursor="hand2",
        )

    def _mk_slider(self, parent, label, var, frm, to, res, indent=0) -> None:
        row = tk.Frame(parent, bg=BG_CARD)
        row.pack(fill="x", padx=(indent, 0), pady=1)
        tk.Label(row, text=label, bg=BG_CARD, fg=FG_MUTED, font=("Segoe UI", 9), width=22, anchor="w").pack(
            side="left"
        )
        val_lbl = tk.Label(row, text=str(var.get()), bg=BG_CARD, fg=ACCENT, font=("Consolas", 9), width=6)
        val_lbl.pack(side="right")

        def on_chg(v):
            val_lbl.configure(text=f"{float(v):.1f}" if isinstance(res, float) else str(int(float(v))))
            self._apply_settings()

        tk.Scale(
            row,
            from_=frm,
            to=to,
            resolution=res,
            orient="horizontal",
            variable=var,
            showvalue=False,
            bg=BG_CARD,
            fg=FG_TEXT,
            troughcolor=BG_INPUT,
            highlightthickness=0,
            activebackground=ACCENT,
            command=on_chg,
        ).pack(side="left", fill="x", expand=True)

    # ---------- System Tray Controls ----------
    def hide_to_tray(self) -> None:
        if self.tray_available:
            self.withdraw()
            self._log("Hidden to System Tray (near clock). Double-click tray icon to reopen.")
        else:
            self.iconify()

    def show_from_tray(self) -> None:
        self.deiconify()
        self.state("normal")
        self.lift()
        self.focus_force()

    def _toggle_minibar_from_tray(self) -> None:
        self.var_mini_bar.set(not self.var_mini_bar.get())
        self._apply_settings()

    def _on_window_close_clicked(self) -> None:
        if self.action_settings.minimize_to_tray and self.tray_available:
            self.hide_to_tray()
        else:
            self.quit_app()

    # ---------- Settings & Actions ----------
    def _set_target_rgb(self, rgb: Tuple[int, int, int]) -> None:
        self.visual_settings.target_rgb = rgb
        hx = rgb_to_hex(rgb)
        self.color_swatch.configure(
            text=hx.upper(),
            bg=hx,
            fg="#000000" if sum(rgb) > 380 else "#ffffff",
        )
        self._apply_settings()

    def _pick_color(self) -> None:
        chosen = colorchooser.askcolor(
            color=rgb_to_hex(self.visual_settings.target_rgb),
            title="Pick RS3 Flash / Pop-up Color",
        )
        if chosen and chosen[0]:
            r, g, b = [int(round(c)) for c in chosen[0]]
            self._set_target_rgb((r, g, b))

    def _browse_sound(self) -> None:
        path = filedialog.askopenfilename(
            title="Choose Regular Alert Sound",
            filetypes=[("Audio Files", "*.wav *.mp3"), ("All Files", "*.*")],
        )
        if path:
            self.var_sound_file.set(path)
            self._apply_settings()

    def _browse_seren_sound(self) -> None:
        path = filedialog.askopenfilename(
            title="Choose Seren Spirit Sound",
            filetypes=[("Audio Files", "*.wav *.mp3"), ("All Files", "*.*")],
        )
        if path:
            self.var_seren_snd_file.set(path)
            self._apply_settings()

    def _test_sound(self) -> None:
        self._apply_settings()
        self.notifier.sound_player.play(
            self.action_settings.sound_file, self.action_settings.sound_volume
        )

    def _test_seren_sound(self) -> None:
        self._apply_settings()
        self.notifier.sound_player.play(
            self.action_settings.seren_sound_file,
            self.action_settings.sound_volume,
            fallback_path=self.notifier.seren_wav,
        )

    def _test_tts(self) -> None:
        self._apply_settings()
        try:
            msg = self.action_settings.tts_template.format(name="RS 1")
        except Exception:
            msg = "RS 1 alert"
        self.notifier.tts.speak(msg)

    def _toggle_monitoring(self) -> None:
        self.monitoring = not self.monitoring
        self.btn_monitor.configure(
            text="Pause" if self.monitoring else "Resume",
            bg="#1e293b" if self.monitoring else "#15803d",
        )
        self._log("Monitoring resumed." if self.monitoring else "Monitoring paused.")

    def _open_preview(self) -> None:
        if self._preview_win is not None and self._preview_win.winfo_exists():
            self._preview_win.lift()
            return
        self.set_preview_enabled(True)
        self._preview_win = PreviewWindow(self)
        self._preview_win.update_previews(self.clients)

    def set_preview_enabled(self, enabled: bool) -> None:
        self.visual_settings.preview_enabled = enabled
        self.visual_watcher.update_settings(VisualSettings(**vars(self.visual_settings)))

    def _apply_settings(self) -> None:
        self.visual_settings.enabled = bool(self.var_vis_enabled.get())
        self.visual_settings.seren_enabled = bool(self.var_seren_enabled.get())
        self.visual_settings.inv_full_enabled = bool(self.var_inv_enabled.get())
        self.visual_settings.progress_enabled = bool(self.var_prog_enabled.get())
        self.visual_settings.progress_alert_pct = int(self.var_prog_pct.get())
        self.visual_settings.arch_popup_enabled = bool(self.var_arch_enabled.get())
        self.visual_settings.mode = str(self.var_vis_mode.get())
        self.visual_settings.engine = str(self.var_vis_engine.get())
        self.visual_settings.threshold_pct = float(self.var_vis_thresh.get())
        self.visual_settings.tolerance = int(self.var_vis_tol.get())
        self.visual_settings.interval_ms = int(self.var_vis_interval.get())

        self.audio_settings.enabled = bool(self.var_aud_enabled.get())
        self.audio_settings.threshold = float(self.var_aud_thresh.get()) / 100.0

        self.action_settings.taskbar_flash = bool(self.var_tb_flash.get())
        self.action_settings.taskbar_flash_continuous = bool(self.var_tb_cont.get())
        self.action_settings.taskbar_red_progress = bool(self.var_tb_prog.get())
        self.action_settings.mini_bar = bool(self.var_mini_bar.get())
        self.action_settings.popup_banner = bool(self.var_popup.get())
        self.action_settings.cursor_tooltip = bool(self.var_cursor_tip.get())
        self.action_settings.seren_sound_enabled = bool(self.var_seren_snd.get())
        self.action_settings.seren_sound_file = str(self.var_seren_snd_file.get()).strip()
        self.action_settings.play_sound = bool(self.var_sound.get())
        self.action_settings.sound_file = str(self.var_sound_file.get()).strip()
        self.action_settings.sound_volume = int(self.var_sound_vol.get())
        self.action_settings.tts_enabled = bool(self.var_tts.get())
        self.action_settings.tts_template = str(self.var_tts_tpl.get())
        self.action_settings.minimize_to_tray = bool(self.var_min_tray.get())
        self.action_settings.start_minimized = bool(self.var_start_min.get())
        new_hk = str(self.var_jump_hk.get())
        if new_hk != self.action_settings.jump_hotkey:
            self.action_settings.jump_hotkey = new_hk
            if hasattr(self, "hotkey_listener"):
                self.hotkey_listener.start(new_hk)
                if self.hotkey_listener.last_error:
                    self._log(f"Hotkey warning: {self.hotkey_listener.last_error}")
                else:
                    self._log(f"Smart Jump & Return hotkey set to: {new_hk}")
        self.action_settings.lobby_timer_enabled = bool(self.var_lobby_enabled.get())
        self.action_settings.lobby_timer_minutes = float(self.var_lobby_min.get())
        self.action_settings.auto_clear_on_focus = bool(self.var_auto_clear.get())
        self.action_settings.alert_once_until_focused = bool(self.var_alert_once.get())
        self.action_settings.ignore_focused_client = bool(self.var_ignore_fg.get())
        self.action_settings.cooldown_sec = float(self.var_cooldown.get())

        self.visual_watcher.update_settings(VisualSettings(**vars(self.visual_settings)))
        self.audio_watcher.update_settings(AudioSettings(**vars(self.audio_settings)))

        if hasattr(self, "mini_bar"):
            if self.action_settings.mini_bar:
                self.mini_bar.deiconify()
            else:
                self.mini_bar.withdraw()

        if hasattr(self, "cursor_tooltip") and not self.action_settings.cursor_tooltip:
            self.cursor_tooltip.set_alerts([])

        self.save_settings()

    def _on_autostart_toggle(self) -> None:
        want = bool(self.var_autostart.get())
        pyw = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
        if not os.path.isfile(pyw):
            pyw = sys.executable
        ok = set_autostart_enabled(want, pyw, os.path.abspath(__file__))
        if ok:
            self._log(
                "Auto-Start with Windows ENABLED (launches silently in Tray)."
                if want
                else "Auto-Start with Windows DISABLED."
            )
        else:
            self.var_autostart.set(is_autostart_enabled())
            self._log("Could not update Windows Startup registry key.")

    # ---------- Snip & Watch ----------
    def start_snip_capture(self) -> None:
        """Hide watcher briefly, let user drag-select any screen region, then save rule."""
        was_visible = self.state() == "normal"
        if was_visible:
            self.withdraw()
        if hasattr(self, "mini_bar") and self.mini_bar.winfo_exists():
            self.mini_bar.withdraw()

        def _launch_overlay():
            def _on_captured(img: Image.Image):
                if was_visible:
                    self.show_from_tray()
                if self.action_settings.mini_bar and hasattr(self, "mini_bar"):
                    self.mini_bar.deiconify()
                SnipSaveDialog(self, img, SNIPS_DIR, self._on_snip_saved)

            ov = ScreenSnipOverlay(self, _on_captured)

            def _restore_if_cancelled(_e=None):
                if was_visible and self.state() != "normal":
                    self.show_from_tray()
                if self.action_settings.mini_bar and hasattr(self, "mini_bar"):
                    self.mini_bar.deiconify()

            ov.bind("<Destroy>", _restore_if_cancelled)

        self.after(220, _launch_overlay)

    def _on_snip_saved(self, rule: CustomSnipRule) -> None:
        self.custom_snips.append(rule)
        self._sync_custom_snips()
        self._log(f"Saved custom Snip & Watch: '{rule.name}' ({rule.trigger_on})")

    def _sync_custom_snips(self) -> None:
        self.visual_watcher.set_custom_snips(self.custom_snips)
        if hasattr(self, "btn_snips"):
            active_n = sum(1 for r in self.custom_snips if r.enabled)
            self.btn_snips.configure(text=f"Snips ({active_n}/{len(self.custom_snips)})")
        self.save_settings()

    def open_snips_manager(self) -> None:
        if self._snips_win is not None and self._snips_win.winfo_exists():
            self._snips_win.lift()
            return

        def _test_rule(rule: CustomSnipRule) -> None:
            target = self.clients[0].hwnd if self.clients else 0
            if target:
                self.trigger_alert(target, f"Custom: {rule.name}", force=True)
            else:
                self._log(f"Test custom snip '{rule.name}': open an RS3 client first.")

        self._snips_win = ManageSnipsWindow(
            self, self.custom_snips, self.start_snip_capture, self._sync_custom_snips, _test_rule
        )

    # ---------- Smart Jump & Return Hotkey ----------
    def smart_jump_or_return(self) -> None:
        fg = get_foreground_hwnd()
        rs_hwnds = {c.hwnd for c in self.clients}

        # Filter active alerts (skip paused clients)
        active_alerts = [h for h in self.alerting_clients.keys() if h in rs_hwnds and h not in self.paused_clients]
        if active_alerts:
            # Remember where user came from (Chrome / YouTube / etc.) if not already in RS3 or Watcher
            my_hwnd = int(self.winfo_id())
            if fg and fg not in rs_hwnds and fg != my_hwnd:
                self._return_hwnd = fg

            priority = {"seren": 0, "artefact": 1, "custom": 2, "inv_full": 3, "crafting": 4, "lobby": 5, "normal": 6}
            active_alerts.sort(
                key=lambda h: (priority.get(self.alerting_kinds.get(h, "normal"), 6), self.client_slots.get(h, 99))
            )
            target = active_alerts[0]
            name = self.client_names.get(target, "RS")
            self.switch_to_client(target)
            self._log(f"Smart Jump → {name}  (press {self.action_settings.jump_hotkey} again when done to return)")
            return

        # No alerts left: return smoothly to Chrome / previous window!
        if self._return_hwnd and is_window_valid(self._return_hwnd) and fg in rs_hwnds:
            back = self._return_hwnd
            self._return_hwnd = 0
            focus_window(back)
            self._log("Smart Return → Back to previous window!")

    # ---------- Per-Client Pause / Mute ----------
    def toggle_pause_client(self, hwnd: int) -> None:
        name = self.client_names.get(hwnd, "RS")
        if hwnd in self.paused_clients:
            self.paused_clients.discard(hwnd)
            self._reset_client_timer(hwnd)
            self._log(f"Resumed monitoring: {name}")
        else:
            self.paused_clients.add(hwnd)
            self.clear_client_alert(hwnd)
            self._log(f"Paused / Muted: {name}")

    # ---------- Client Management & Alerts ----------
    def _refresh_clients(self) -> None:
        found = find_rs3_windows(self.process_filter)
        now = time.time()
        self._last_client_scan = now

        old_hwnds = [c.hwnd for c in self.clients]
        new_hwnds = [c.hwnd for c in found]
        self.clients = found

        used_slots = set()
        for h in list(self.client_slots.keys()):
            if h not in new_hwnds:
                self.client_slots.pop(h, None)
                self.client_names.pop(h, None)
                self.paused_clients.discard(h)
                self.client_last_active.pop(h, None)
                self.lobby_alerted_for.discard(h)
                self.alerting_clients.pop(h, None)
                self.alerting_reasons.pop(h, None)
                self.alerting_kinds.pop(h, None)
            else:
                used_slots.add(self.client_slots[h])
        self._sync_cursor_tooltip()

        for c in found:
            if c.hwnd not in self.client_slots:
                slot = 1
                while slot in used_slots:
                    slot += 1
                used_slots.add(slot)
                self.client_slots[c.hwnd] = slot
                self.client_names[c.hwnd] = self.saved_slot_names.get(str(slot), f"RS {slot}")
                self.client_last_active[c.hwnd] = now

        self.visual_watcher.set_clients(new_hwnds)
        self.audio_watcher.set_pid_map({c.pid: c.hwnd for c in found})

        if old_hwnds != new_hwnds:
            self._rebuild_client_rows()

        count = len(found)
        if count == 0:
            self.status_lbl.configure(
                text="No RuneScape (rs2client.exe) windows found — launch RS3 clients to start.",
                fg="#fbbf24",
            )
        else:
            mode_txt = "Monitoring" if self.monitoring else "PAUSED"
            self.status_lbl.configure(
                text=(
                    f"{mode_txt} {count} client{'s' if count != 1 else ''}  •  "
                    f"Vis:{'ON' if self.visual_settings.enabled else 'OFF'}  "
                    f"Aud:{'ON' if self.audio_settings.enabled else 'OFF'}  "
                    f"Seren:{'ON' if self.visual_settings.seren_enabled else 'OFF'}  "
                    f"Inv:{'ON' if self.visual_settings.inv_full_enabled else 'OFF'}  "
                    f"Bar:{'ON' if self.visual_settings.progress_enabled else 'OFF'}  "
                    f"Arch:{'ON' if self.visual_settings.arch_popup_enabled else 'OFF'}  "
                    f"Lobby:{f'{self.action_settings.lobby_timer_minutes:.0f}m' if self.action_settings.lobby_timer_enabled else 'OFF'}"
                ),
                fg=GREEN_OK if self.monitoring else "#fbbf24",
            )

    def _rebuild_client_rows(self) -> None:
        for child in self.clients_container.winfo_children():
            child.destroy()
        self._row_widgets.clear()

        if not self.clients:
            tk.Label(
                self.clients_container,
                text="No active RuneScape clients detected yet. Make sure RS3 is open.",
                bg=BG_CARD,
                fg=FG_MUTED,
                font=("Segoe UI", 9),
                pady=10,
            ).pack(fill="x")
            return

        for c in self.clients:
            h = c.hwnd
            row = tk.Frame(
                self.clients_container,
                bg=BG_ROW,
                highlightthickness=1,
                highlightbackground=BORDER,
                padx=8,
                pady=4,
            )
            row.pack(fill="x", pady=2)

            badge = tk.Label(
                row,
                text="IDLE",
                bg="#1e293b",
                fg=FG_MUTED,
                font=("Segoe UI", 8, "bold"),
                width=9,
                pady=2,
            )
            badge.pack(side="left", padx=(0, 6))

            name_var = tk.StringVar(value=self.client_names.get(h, "RS"))
            name_ent = tk.Entry(
                row,
                textvariable=name_var,
                bg=BG_INPUT,
                fg=FG_TEXT,
                insertbackground=FG_TEXT,
                relief="flat",
                font=("Segoe UI", 9, "bold"),
                width=11,
            )
            name_ent.pack(side="left", padx=(0, 6), ipady=2)
            name_ent.bind("<FocusOut>", lambda _e, target=h, v=name_var: self._rename_client(target, v.get()))
            name_ent.bind("<Return>", lambda _e, target=h, v=name_var: self._rename_client(target, v.get()))

            timer_lbl = tk.Label(
                row,
                text="⏱ 00:00",
                bg=BG_ROW,
                fg="#cbd5e1",
                font=("Consolas", 9, "bold"),
                width=8,
                anchor="w",
            )
            timer_lbl.pack(side="left", padx=(0, 2))

            self._mk_btn(
                row, "↺", lambda target=h: self._reset_client_timer(target), bg="#1e293b", fg=FG_MUTED
            ).pack(side="left", padx=(0, 8))

            tk.Label(row, text="Vis:", bg=BG_ROW, fg=FG_MUTED, font=("Segoe UI", 8)).pack(side="left")
            vis_bar = ttk.Progressbar(row, length=65, maximum=100, mode="determinate")
            vis_bar.pack(side="left", padx=(2, 3))
            vis_lbl = tk.Label(row, text="0%", bg=BG_ROW, fg=ACCENT, font=("Consolas", 8), width=4)
            vis_lbl.pack(side="left", padx=(0, 6))

            tk.Label(row, text="Aud:", bg=BG_ROW, fg=FG_MUTED, font=("Segoe UI", 8)).pack(side="left")
            aud_bar = ttk.Progressbar(row, length=65, maximum=100, mode="determinate")
            aud_bar.pack(side="left", padx=(2, 3))
            aud_lbl = tk.Label(row, text="0%", bg=BG_ROW, fg=ACCENT, font=("Consolas", 8), width=4)
            aud_lbl.pack(side="left", padx=(0, 6))

            cap_lbl = tk.Label(row, text="...", bg=BG_ROW, fg=FG_MUTED, font=("Segoe UI", 8), width=8, anchor="w")
            cap_lbl.pack(side="left", padx=(0, 4))

            self._mk_btn(
                row, "Switch", lambda target=h: self.switch_to_client(target), bg="#0369a1", fg="#ffffff"
            ).pack(side="right", padx=2)
            pause_btn = self._mk_btn(
                row, "Mute", lambda target=h: self.toggle_pause_client(target), bg="#334155", fg="#e2e8f0"
            )
            pause_btn.pack(side="right", padx=2)
            self._mk_btn(
                row, "Test Inv", lambda target=h: self.trigger_alert(target, "Inventory Full!", force=True), bg=AMBER_INV_DARK, fg="#ffffff"
            ).pack(side="right", padx=2)
            self._mk_btn(
                row, "Test Seren", lambda target=h: self.trigger_alert(target, "Seren Spirit!", force=True), bg=CYAN_SEREN_DARK, fg="#ffffff"
            ).pack(side="right", padx=2)
            self._mk_btn(
                row, "Test", lambda target=h: self.trigger_alert(target, "Manual Test", force=True), bg="#b91c1c", fg="#ffffff"
            ).pack(side="right", padx=2)

            self._row_widgets[h] = {
                "row": row,
                "badge": badge,
                "pause_btn": pause_btn,
                "timer_lbl": timer_lbl,
                "vis_bar": vis_bar,
                "vis_lbl": vis_lbl,
                "aud_bar": aud_bar,
                "aud_lbl": aud_lbl,
                "cap_lbl": cap_lbl,
            }

    def _reset_client_timer(self, hwnd: int) -> None:
        self.client_last_active[hwnd] = time.time()
        self.lobby_alerted_for.discard(hwnd)

    def _rename_client(self, hwnd: int, new_name: str) -> None:
        clean = new_name.strip() or f"RS {self.client_slots.get(hwnd, 1)}"
        self.client_names[hwnd] = clean
        slot = self.client_slots.get(hwnd)
        if slot is not None:
            self.saved_slot_names[str(slot)] = clean
            self.save_settings()
        self._sync_cursor_tooltip()

    def _on_detector_trigger(self, hwnd: int, reason: str, value: float) -> None:
        try:
            self._event_queue.put_nowait((hwnd, reason, value))
        except Exception:
            pass

    def trigger_alert(self, hwnd: int, reason: str, force: bool = False) -> None:
        if not force and (not self.monitoring or hwnd in self.paused_clients):
            return
        now = time.time()
        kind, short_label = classify_alert_kind(reason)
        priority_rank = {"seren": 0, "artefact": 1, "custom": 2, "inv_full": 3, "crafting": 4, "lobby": 5, "normal": 6}
        new_rank = priority_rank.get(kind, 6)
        bypass_cooldown = kind in ("seren", "artefact", "custom", "inv_full", "crafting", "lobby")

        if not force:
            if self.action_settings.ignore_focused_client and get_foreground_hwnd() == hwnd:
                return
            # No-repeat mode: if client is ALREADY alerting at same or higher priority, stay quietly red!
            if self.action_settings.alert_once_until_focused and hwnd in self.alerting_clients:
                prev_kind = self.alerting_kinds.get(hwnd, "normal")
                prev_rank = priority_rank.get(prev_kind, 6)
                if new_rank >= prev_rank:
                    return
            if not bypass_cooldown:
                last = self.last_trigger_ts.get(hwnd, 0.0)
                if now - last < self.action_settings.cooldown_sec:
                    return

        self.last_trigger_ts[hwnd] = now
        self.alerting_clients[hwnd] = now

        # Keep higher-priority badge if already alerting on same client
        prev_kind = self.alerting_kinds.get(hwnd)
        if prev_kind is None or new_rank <= priority_rank.get(prev_kind, 6):
            self.alerting_kinds[hwnd] = kind
            self.alerting_reasons[hwnd] = short_label

        name = self.client_names.get(hwnd, "RS Client")

        self.notifier.trigger(hwnd, name, self.action_settings, reason=reason)
        if self.action_settings.popup_banner:
            self.toast.show_alert(hwnd, name, reason, kind=kind)
        self._sync_cursor_tooltip()
        self._sync_tray_state()
        self._log(f"{time.strftime('%H:%M:%S')}  |  {name}  |  {reason}")

    def _sync_cursor_tooltip(self) -> None:
        if not hasattr(self, "cursor_tooltip"):
            return
        if not self.action_settings.cursor_tooltip or not self.alerting_clients:
            self.cursor_tooltip.set_alerts([])
            return
        priority = {"seren": 0, "artefact": 1, "custom": 2, "inv_full": 3, "crafting": 4, "lobby": 5, "normal": 6}
        ordered = sorted(
            self.alerting_clients.keys(),
            key=lambda h: (priority.get(self.alerting_kinds.get(h, "normal"), 6), self.client_slots.get(h, 99)),
        )
        items: List[Tuple[str, str]] = []
        for h in ordered:
            label = self.alerting_reasons.get(h, "Alert")
            kind = self.alerting_kinds.get(h, "normal")
            cname = self.client_names.get(h, "RS")
            items.append((f"{label}  ({cname})", kind))
        self.cursor_tooltip.set_alerts(items)

    def _sync_tray_state(self) -> None:
        if not hasattr(self, "tray"):
            return
        if not self.alerting_clients:
            self.tray.set_state("idle", f"RS3 Alert Watcher ({len(self.clients)} clients)")
        elif any(k == "seren" for k in self.alerting_kinds.values()):
            self.tray.set_state("seren", "RS3 Alert Watcher — SEREN SPIRIT!")
        else:
            self.tray.set_state("alert", f"RS3 Alert Watcher — {len(self.alerting_clients)} alert(s)")

    def clear_client_alert(self, hwnd: int) -> None:
        self.alerting_clients.pop(hwnd, None)
        self.alerting_reasons.pop(hwnd, None)
        self.alerting_kinds.pop(hwnd, None)
        self.notifier.clear(hwnd)
        self._sync_cursor_tooltip()
        self._sync_tray_state()

    def clear_all_alerts(self) -> None:
        for h in list(self.alerting_clients.keys()):
            self.clear_client_alert(h)
        for c in self.clients:
            self.notifier.clear(c.hwnd)
        self._sync_cursor_tooltip()
        self._sync_tray_state()
        self._log("Cleared all active alerts.")

    def switch_to_client(self, hwnd: int) -> None:
        self.clear_client_alert(hwnd)
        self._reset_client_timer(hwnd)
        focus_window(hwnd)

    def _log(self, msg: str) -> None:
        self.log_lbl.configure(text=msg)

    # ---------- Periodic UI Loop ----------
    def _ui_tick(self) -> None:
        if self._closing:
            return
        try:
            self._ui_tick_body()
        except Exception as exc:
            LOG.exception("Error in _ui_tick: %s", exc)
        finally:
            if not self._closing:
                self.after(200, self._ui_tick)

    def _ui_tick_body(self) -> None:
        now = time.time()

        # 1) Drain detector triggers
        while True:
            try:
                hwnd, reason, _val = self._event_queue.get_nowait()
                self.trigger_alert(hwnd, reason, force=False)
            except queue.Empty:
                break

        # 2) Focus tracking -> reset active client's idle timer & auto-clear alerts
        fg_hwnd = get_foreground_hwnd()
        if fg_hwnd in self.client_slots:
            self.client_last_active[fg_hwnd] = now
            self.lobby_alerted_for.discard(fg_hwnd)
            if self.action_settings.auto_clear_on_focus and fg_hwnd in self.alerting_clients:
                self.clear_client_alert(fg_hwnd)

        # 3) Check Idle / Lobby Warning Timers
        lobby_warn_sec = max(60.0, self.action_settings.lobby_timer_minutes * 60.0)
        idle_secs: Dict[int, float] = {}
        for c in self.clients:
            h = c.hwnd
            last_act = self.client_last_active.setdefault(h, now)
            elapsed = max(0.0, now - last_act)
            idle_secs[h] = elapsed
            if (
                self.monitoring
                and self.action_settings.lobby_timer_enabled
                and h != fg_hwnd
                and h not in self.paused_clients
                and elapsed >= lobby_warn_sec
                and h not in self.lobby_alerted_for
            ):
                self.lobby_alerted_for.add(h)
                self.trigger_alert(h, f"Lobby Timer! ({fmt_mmss(elapsed)} idle)", force=False)

        # 4) Rescan running RS3 windows every 2 seconds
        if now - self._last_client_scan >= 2.0:
            self._refresh_clients()

        # 5) Update live meters & badges per client row
        cap_needed = (
            self.visual_settings.enabled
            or self.visual_settings.seren_enabled
            or self.visual_settings.inv_full_enabled
            or self.visual_settings.progress_enabled
            or self.visual_settings.arch_popup_enabled
            or self.visual_watcher._snip_detector.has_active_rules
        )
        crafting_info: Dict[int, Tuple[bool, float]] = {}
        for c in self.clients:
            w = self._row_widgets.get(c.hwnd)
            vm = self.visual_watcher.get_metrics(c.hwnd)
            crafting_info[c.hwnd] = (vm.crafting_active, vm.crafting_pct)
            if not w:
                continue
            ap = self.audio_watcher.get_peak(c.pid) * 100.0
            sec = idle_secs.get(c.hwnd, 0.0)

            near_lobby = (
                self.action_settings.lobby_timer_enabled
                and sec >= max(0.0, lobby_warn_sec - 120.0)
            )
            w["timer_lbl"].configure(
                text=f"⏱ {fmt_mmss(sec)}",
                fg="#f87171" if (self.action_settings.lobby_timer_enabled and sec >= lobby_warn_sec) else ("#fbbf24" if near_lobby else "#cbd5e1"),
            )

            w["vis_bar"]["value"] = min(100.0, vm.visual_score)
            w["vis_lbl"].configure(text=f"{vm.visual_score:.0f}%")
            w["aud_bar"]["value"] = min(100.0, ap)
            w["aud_lbl"].configure(text=f"{ap:.0f}%")

            if not cap_needed:
                w["cap_lbl"].configure(text="Cap OFF", fg=FG_MUTED)
            elif vm.last_frame_ts > 0 and (now - vm.last_frame_ts) > 5.0:
                w["cap_lbl"].configure(text="BLIND!", fg="#f87171")
            elif vm.capture_ok:
                if vm.crafting_active:
                    w["cap_lbl"].configure(text=f"⚒ {vm.crafting_pct:.0f}%", fg="#4ade80")
                else:
                    w["cap_lbl"].configure(text=f"{self.visual_settings.engine.upper()} OK", fg=GREEN_OK)
            elif vm.capture_error:
                w["cap_lbl"].configure(text="Cap Err", fg="#f87171")
            else:
                w["cap_lbl"].configure(text="Waiting..", fg="#fbbf24")

            is_paused = c.hwnd in self.paused_clients
            if "pause_btn" in w:
                w["pause_btn"].configure(
                    text="Unmute" if is_paused else "Mute",
                    bg="#15803d" if is_paused else "#334155",
                    fg="#ffffff" if is_paused else "#e2e8f0",
                )

            kind = self.alerting_kinds.get(c.hwnd)
            if is_paused:
                w["badge"].configure(text="PAUSED", bg="#111827", fg="#64748b")
                w["row"].configure(bg="#111827", highlightbackground="#1f2937")
            elif kind == "seren":
                w["badge"].configure(text="SEREN!", bg=CYAN_SEREN, fg="#ffffff")
                w["row"].configure(bg="#0c2d3a", highlightbackground=CYAN_SEREN)
            elif kind == "artefact":
                w["badge"].configure(text="ARTEFACT", bg=ARCH_ORANGE, fg="#ffffff")
                w["row"].configure(bg="#3a1c0c", highlightbackground=ARCH_ORANGE)
            elif kind == "custom":
                w["badge"].configure(text="CUSTOM!", bg=PURPLE_CUSTOM, fg="#ffffff")
                w["row"].configure(bg="#2e1065", highlightbackground=PURPLE_CUSTOM)
            elif kind == "inv_full":
                w["badge"].configure(text="INV FULL", bg=AMBER_INV, fg="#ffffff")
                w["row"].configure(bg="#36220b", highlightbackground=AMBER_INV)
            elif kind == "crafting":
                w["badge"].configure(text="DONE!", bg=GREEN_CRAFT, fg="#ffffff")
                w["row"].configure(bg="#0f2f1e", highlightbackground=GREEN_CRAFT)
            elif kind == "lobby":
                w["badge"].configure(text="LOBBY!", bg=RED_ALERT, fg="#ffffff")
                w["row"].configure(bg="#2b1218", highlightbackground=RED_ALERT)
            elif kind is not None:
                w["badge"].configure(text="ALERT!", bg=RED_ALERT, fg="#ffffff")
                w["row"].configure(bg="#2b1218", highlightbackground=RED_ALERT)
            elif vm.crafting_active:
                w["badge"].configure(text=f"⚒ {vm.crafting_pct:.0f}%", bg="#14532d", fg="#86efac")
                w["row"].configure(bg=BG_ROW, highlightbackground="#22c55e")
            elif c.hwnd == fg_hwnd:
                w["badge"].configure(text="ACTIVE", bg="#1d4ed8", fg="#ffffff")
                w["row"].configure(bg=BG_ROW, highlightbackground="#3b82f6")
            else:
                w["badge"].configure(text="IDLE", bg="#1e293b", fg=FG_MUTED)
                w["row"].configure(bg=BG_ROW, highlightbackground=BORDER)

        # 6) Update Mini Bar & Preview
        if self.action_settings.mini_bar and self.mini_bar.winfo_exists():
            self.mini_bar.sync_clients(
                self.clients,
                self.client_names,
                self.alerting_kinds,
                self.paused_clients,
                idle_secs,
                crafting_info,
                lobby_warn_sec,
                self.action_settings.lobby_timer_enabled,
                fg_hwnd,
            )
        if self._preview_win is not None and self._preview_win.winfo_exists():
            self._preview_win.update_previews(self.clients)

    def quit_app(self) -> None:
        if self._closing:
            return
        self._closing = True
        self.save_settings()
        if hasattr(self, "hotkey_listener"):
            self.hotkey_listener.stop()
        self.visual_watcher.stop()
        self.audio_watcher.stop()
        self.clear_all_alerts()
        self.notifier.shutdown()
        if hasattr(self, "tray"):
            self.tray.stop()
        if self._instance_guard is not None:
            self._instance_guard.release()
        self.destroy()


def main() -> None:
    guard = SingleInstanceGuard()
    if not guard.acquire_or_signal_existing():
        # Another instance is already running and has been brought to the front.
        return
    try:
        import ctypes

        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        pass
    start_hidden = "--minimized" in sys.argv
    app = RS3AlertWatcherApp(start_hidden_cli=start_hidden, instance_guard=guard)
    app.mainloop()


if __name__ == "__main__":
    main()
