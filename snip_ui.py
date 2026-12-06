"""Snip & Watch full-screen region picker, save dialog, and custom snips manager."""

from __future__ import annotations

import ctypes
import os
import time
import tkinter as tk
from typing import Callable, List, Optional

from PIL import Image, ImageGrab, ImageTk

from detectors import CustomSnipRule

BG_MAIN = "#0f172a"
BG_CARD = "#1e293b"
BG_INPUT = "#0b1220"
BORDER = "#334155"
FG_TEXT = "#f1f5f9"
FG_MUTED = "#94a3b8"
ACCENT = "#38bdf8"
PURPLE = "#9333ea"
PURPLE_DARK = "#7e22ce"

user32 = ctypes.windll.user32


def _virtual_screen_rect():
    vx = int(user32.GetSystemMetrics(76))  # SM_XVIRTUALSCREEN
    vy = int(user32.GetSystemMetrics(77))  # SM_YVIRTUALSCREEN
    vw = int(user32.GetSystemMetrics(78))  # SM_CXVIRTUALSCREEN
    vh = int(user32.GetSystemMetrics(79))  # SM_CYVIRTUALSCREEN
    return (vx, vy, vw, vh)


class ScreenSnipOverlay(tk.Toplevel):
    """Full-screen semi-transparent overlay to drag-select any RS3 icon/popup/chat line."""

    def __init__(self, master: tk.Tk, on_captured: Callable[[Image.Image], None]) -> None:
        super().__init__(master)
        self.on_captured = on_captured
        vx, vy, vw, vh = _virtual_screen_rect()
        self._vx, self._vy = vx, vy

        # Grab full desktop screenshot FIRST before showing overlay so colors are 100% unaltered
        self._full_shot = ImageGrab.grab(bbox=(vx, vy, vx + vw, vy + vh), all_screens=True)

        self.overrideredirect(True)
        self.attributes("-topmost", True)
        self.geometry(f"{vw}x{vh}+{vx}+{vy}")
        self.configure(bg="#000000", cursor="crosshair")

        # Dimmed copy of the desktop for visual context while dragging
        dimmed = Image.blend(self._full_shot.convert("RGB"), Image.new("RGB", self._full_shot.size, (0, 0, 0)), 0.48)
        self._bg_photo = ImageTk.PhotoImage(dimmed)

        self.canvas = tk.Canvas(self, width=vw, height=vh, highlightthickness=0, cursor="crosshair")
        self.canvas.pack(fill="both", expand=True)
        self.canvas.create_image(0, 0, anchor="nw", image=self._bg_photo)

        # Helpful instruction banner at top-center of primary screen
        pw = self.winfo_screenwidth()
        banner_x = -vx + pw // 2
        banner_y = -vy + 34
        self.canvas.create_rectangle(
            banner_x - 270, banner_y - 20, banner_x + 270, banner_y + 20,
            fill="#0f172a", outline="#38bdf8", width=2,
        )
        self.canvas.create_text(
            banner_x, banner_y,
            text="Snip & Watch: Drag a box around any popup, icon, or chat line  (ESC to cancel)",
            fill="#f1f5f9", font=("Segoe UI", 10, "bold"),
        )

        self._start_x = 0
        self._start_y = 0
        self._rect_id: Optional[int] = None
        self._size_id: Optional[int] = None

        self.canvas.bind("<ButtonPress-1>", self._on_press)
        self.canvas.bind("<B1-Motion>", self._on_drag)
        self.canvas.bind("<ButtonRelease-1>", self._on_release)
        self.bind("<Escape>", lambda _e: self.destroy())
        self.bind("<Button-3>", lambda _e: self.destroy())
        self.focus_force()

    def _on_press(self, event) -> None:
        self._start_x = event.x
        self._start_y = event.y
        if self._rect_id:
            self.canvas.delete(self._rect_id)
        if self._size_id:
            self.canvas.delete(self._size_id)
        self._rect_id = self.canvas.create_rectangle(
            event.x, event.y, event.x, event.y, outline="#22d3ee", width=2
        )
        self._size_id = self.canvas.create_text(
            event.x + 8, event.y - 12, text="", fill="#22d3ee", font=("Consolas", 9, "bold"), anchor="w"
        )

    def _on_drag(self, event) -> None:
        if self._rect_id:
            self.canvas.coords(self._rect_id, self._start_x, self._start_y, event.x, event.y)
        if self._size_id:
            w = abs(event.x - self._start_x)
            h = abs(event.y - self._start_y)
            self.canvas.coords(self._size_id, min(self._start_x, event.x), max(12, min(self._start_y, event.y) - 12))
            self.canvas.itemconfigure(self._size_id, text=f"{w} × {h} px")

    def _on_release(self, event) -> None:
        x1 = min(self._start_x, event.x)
        y1 = min(self._start_y, event.y)
        x2 = max(self._start_x, event.x)
        y2 = max(self._start_y, event.y)
        self.destroy()
        if (x2 - x1) < 8 or (y2 - y1) < 8:
            return
        cropped = self._full_shot.crop((x1, y1, x2, y2))
        self.on_captured(cropped)


class SnipSaveDialog(tk.Toplevel):
    """Compact dialog to name & configure a freshly snipped custom visual alert."""

    def __init__(
        self,
        master: tk.Tk,
        snip_img: Image.Image,
        snips_dir: str,
        on_saved: Callable[[CustomSnipRule], None],
    ) -> None:
        super().__init__(master)
        self.snip_img = snip_img
        self.snips_dir = snips_dir
        self.on_saved = on_saved

        self.title("Save Custom Snip & Watch Alert")
        self.configure(bg=BG_MAIN)
        self.attributes("-topmost", True)
        self.resizable(False, False)

        wrap = tk.Frame(self, bg=BG_MAIN, padx=16, pady=14)
        wrap.pack(fill="both", expand=True)

        tk.Label(
            wrap, text="New Custom Alert (Snip & Watch)", bg=BG_MAIN, fg=FG_TEXT, font=("Segoe UI", 12, "bold")
        ).pack(anchor="w")

        # Preview box (scaled nicely if very large)
        prev = snip_img.copy()
        prev.thumbnail((360, 140), Image.Resampling.LANCZOS)
        self._photo = ImageTk.PhotoImage(prev)
        p_box = tk.Frame(wrap, bg="#000000", highlightthickness=1, highlightbackground=ACCENT, padx=4, pady=4)
        p_box.pack(pady=8)
        tk.Label(p_box, image=self._photo, bg="#000000").pack()
        tk.Label(
            wrap,
            text=f"Captured size: {snip_img.width} × {snip_img.height} px",
            bg=BG_MAIN, fg=FG_MUTED, font=("Consolas", 8),
        ).pack()

        # Name
        tk.Label(wrap, text="Alert Name (shown on mouse cursor & popup):", bg=BG_MAIN, fg=FG_TEXT, font=("Segoe UI", 9, "bold")).pack(
            anchor="w", pady=(8, 2)
        )
        self.var_name = tk.StringVar(value="Custom Alert")
        ent = tk.Entry(
            wrap, textvariable=self.var_name, bg=BG_INPUT, fg=FG_TEXT, insertbackground=FG_TEXT,
            relief="flat", font=("Segoe UI", 10), width=34,
        )
        ent.pack(fill="x", ipady=4)
        ent.select_range(0, tk.END)
        ent.focus_set()

        # Trigger On: Appears vs Disappears
        tk.Label(wrap, text="Trigger Alert When:", bg=BG_MAIN, fg=FG_TEXT, font=("Segoe UI", 9, "bold")).pack(
            anchor="w", pady=(10, 2)
        )
        self.var_trig = tk.StringVar(value="appears")
        tr_row = tk.Frame(wrap, bg=BG_MAIN)
        tr_row.pack(fill="x")
        for label, val in [("Appears (Popups / Chat / Spawns)", "appears"), ("Disappears (Buffs / Porters)", "disappears")]:
            tk.Radiobutton(
                tr_row, text=label, variable=self.var_trig, value=val,
                bg=BG_MAIN, fg=FG_TEXT, selectcolor=BG_INPUT, activebackground=BG_MAIN,
                activeforeground=FG_TEXT, font=("Segoe UI", 9),
            ).pack(anchor="w")

        # Match Mode: Grayscale vs Color
        tk.Label(wrap, text="Matching Mode:", bg=BG_MAIN, fg=FG_TEXT, font=("Segoe UI", 9, "bold")).pack(
            anchor="w", pady=(8, 2)
        )
        self.var_cmode = tk.StringVar(value="gray")
        cm_row = tk.Frame(wrap, bg=BG_MAIN)
        cm_row.pack(fill="x")
        for label, val in [("Grayscale (Ignores screen-flash tint)", "gray"), ("Exact Color (Best for colored chat/icons)", "color")]:
            tk.Radiobutton(
                cm_row, text=label, variable=self.var_cmode, value=val,
                bg=BG_MAIN, fg=FG_TEXT, selectcolor=BG_INPUT, activebackground=BG_MAIN,
                activeforeground=FG_TEXT, font=("Segoe UI", 9),
            ).pack(anchor="w")

        # Match threshold
        th_row = tk.Frame(wrap, bg=BG_MAIN, pady=6)
        th_row.pack(fill="x")
        tk.Label(th_row, text="Match Strictness:", bg=BG_MAIN, fg=FG_MUTED, font=("Segoe UI", 9)).pack(side="left")
        self.var_thresh = tk.DoubleVar(value=0.82)
        val_lbl = tk.Label(th_row, text="0.82", bg=BG_MAIN, fg=ACCENT, font=("Consolas", 9), width=5)
        val_lbl.pack(side="right")
        tk.Scale(
            th_row, from_=0.70, to=0.95, resolution=0.01, orient="horizontal",
            variable=self.var_thresh, showvalue=False, bg=BG_MAIN, fg=FG_TEXT,
            troughcolor=BG_INPUT, highlightthickness=0, activebackground=ACCENT,
            command=lambda v: val_lbl.configure(text=f"{float(v):.2f}"),
        ).pack(side="left", fill="x", expand=True, padx=6)

        # Buttons
        btns = tk.Frame(wrap, bg=BG_MAIN, pady=6)
        btns.pack(fill="x")
        tk.Button(
            btns, text="Cancel", command=self.destroy, bg="#334155", fg="#ffffff",
            relief="flat", font=("Segoe UI", 9, "bold"), padx=12, pady=5, cursor="hand2",
        ).pack(side="right", padx=(6, 0))
        tk.Button(
            btns, text="Save & Start Watching", command=self._save, bg=PURPLE, fg="#ffffff",
            relief="flat", font=("Segoe UI", 9, "bold"), padx=14, pady=5, cursor="hand2",
        ).pack(side="right")

        self.bind("<Return>", lambda _e: self._save())
        self.bind("<Escape>", lambda _e: self.destroy())

    def _save(self) -> None:
        name = self.var_name.get().strip() or "Custom Alert"
        os.makedirs(self.snips_dir, exist_ok=True)
        snip_id = f"snip_{int(time.time() * 1000)}"
        img_path = os.path.join(self.snips_dir, f"{snip_id}.png")
        self.snip_img.save(img_path, format="PNG")
        rule = CustomSnipRule(
            snip_id=snip_id,
            name=name,
            image_path=img_path,
            enabled=True,
            color_mode=self.var_cmode.get(),
            trigger_on=self.var_trig.get(),
            threshold=float(self.var_thresh.get()),
        )
        self.on_saved(rule)
        self.destroy()


class ManageSnipsWindow(tk.Toplevel):
    """Manager window to toggle, test, add, or delete saved Snip & Watch alerts."""

    def __init__(
        self,
        master: tk.Tk,
        rules: List[CustomSnipRule],
        on_new_snip: Callable[[], None],
        on_changed: Callable[[], None],
        on_test_rule: Callable[[CustomSnipRule], None],
    ) -> None:
        super().__init__(master)
        self.rules = rules
        self.on_new_snip = on_new_snip
        self.on_changed = on_changed
        self.on_test_rule = on_test_rule
        self._photos: List[ImageTk.PhotoImage] = []

        self.title("Manage Custom Snip & Watch Alerts")
        self.configure(bg=BG_MAIN)
        self.geometry("620x420")

        hdr = tk.Frame(self, bg="#090e1a", padx=14, pady=10)
        hdr.pack(fill="x")
        tk.Label(hdr, text="Custom Snip & Watch Alerts", bg="#090e1a", fg=FG_TEXT, font=("Segoe UI", 12, "bold")).pack(
            side="left"
        )
        tk.Button(
            hdr, text="+ New Snip", command=self._start_new, bg=PURPLE, fg="#ffffff",
            relief="flat", font=("Segoe UI", 9, "bold"), padx=12, pady=4, cursor="hand2",
        ).pack(side="right")

        self.list_frame = tk.Frame(self, bg=BG_MAIN, padx=12, pady=10)
        self.list_frame.pack(fill="both", expand=True)
        self.refresh()

    def _start_new(self) -> None:
        self.destroy()
        self.on_new_snip()

    def refresh(self) -> None:
        for child in self.list_frame.winfo_children():
            child.destroy()
        self._photos.clear()

        if not self.rules:
            tk.Label(
                self.list_frame,
                text="No custom snips saved yet.\nClick '+ New Snip' to drag-select any RS3 popup, buff icon, or chat line!",
                bg=BG_MAIN, fg=FG_MUTED, font=("Segoe UI", 10), pady=40, justify="center",
            ).pack(fill="both", expand=True)
            return

        for rule in list(self.rules):
            row = tk.Frame(self.list_frame, bg=BG_CARD, highlightthickness=1, highlightbackground=BORDER, padx=10, pady=6)
            row.pack(fill="x", pady=3)

            var_en = tk.BooleanVar(value=rule.enabled)
            tk.Checkbutton(
                row, variable=var_en, bg=BG_CARD, selectcolor=BG_INPUT, activebackground=BG_CARD,
                command=lambda r=rule, v=var_en: self._toggle(r, v.get()),
            ).pack(side="left")

            if os.path.isfile(rule.image_path):
                try:
                    im = Image.open(rule.image_path)
                    im.thumbnail((84, 34), Image.Resampling.LANCZOS)
                    ph = ImageTk.PhotoImage(im)
                    self._photos.append(ph)
                    tk.Label(row, image=ph, bg="#000000").pack(side="left", padx=(4, 10))
                except Exception:
                    pass

            info = tk.Frame(row, bg=BG_CARD)
            info.pack(side="left", fill="x", expand=True)
            tk.Label(info, text=rule.name, bg=BG_CARD, fg=FG_TEXT, font=("Segoe UI", 10, "bold"), anchor="w").pack(fill="x")
            meta = f"Trigger: {rule.trigger_on.upper()}  •  Mode: {rule.color_mode}  •  Strictness: {rule.threshold:.2f}"
            tk.Label(info, text=meta, bg=BG_CARD, fg=FG_MUTED, font=("Segoe UI", 8), anchor="w").pack(fill="x")

            tk.Button(
                row, text="Delete", command=lambda r=rule: self._delete(r),
                bg="#7f1d1d", fg="#ffffff", relief="flat", font=("Segoe UI", 8, "bold"), padx=8, pady=3, cursor="hand2",
            ).pack(side="right", padx=(4, 0))
            tk.Button(
                row, text="Test", command=lambda r=rule: self.on_test_rule(r),
                bg=PURPLE_DARK, fg="#ffffff", relief="flat", font=("Segoe UI", 8, "bold"), padx=8, pady=3, cursor="hand2",
            ).pack(side="right")

    def _toggle(self, rule: CustomSnipRule, val: bool) -> None:
        rule.enabled = bool(val)
        self.on_changed()

    def _delete(self, rule: CustomSnipRule) -> None:
        if rule in self.rules:
            self.rules.remove(rule)
        try:
            if os.path.isfile(rule.image_path):
                os.remove(rule.image_path)
        except Exception:
            pass
        self.on_changed()
        self.refresh()
