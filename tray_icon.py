"""Windows 11 System Tray icon manager using pystray and Pillow."""

from __future__ import annotations

from typing import Callable, Optional

from PIL import Image, ImageDraw


def create_tray_image(state: str = "idle") -> Image.Image:
    """Create a crisp 64x64 tray icon (state: 'idle', 'seren', 'alert')."""
    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    if state == "seren":
        bg = (8, 145, 178, 255)  # Cyan
        ring = (34, 211, 238, 255)
    elif state == "alert":
        bg = (185, 28, 28, 255)  # Red
        ring = (248, 113, 113, 255)
    else:
        bg = (15, 23, 42, 255)  # Dark slate
        ring = (56, 189, 248, 255)

    draw.rounded_rectangle([3, 3, 60, 60], radius=14, fill=bg, outline=ring, width=4)

    # Simple bold geometric "RS" glyph using crisp rectangles/lines (font-independent)
    fg = (255, 255, 255, 255)
    # Letter 'R' (left half x=13..29, y=18..46)
    draw.rectangle([13, 18, 18, 46], fill=fg)
    draw.rectangle([13, 18, 27, 23], fill=fg)
    draw.rectangle([24, 18, 29, 32], fill=fg)
    draw.rectangle([13, 29, 27, 34], fill=fg)
    draw.polygon([(21, 34), (26, 34), (30, 46), (25, 46)], fill=fg)

    # Letter 'S' (right half x=35..51, y=18..46)
    draw.rectangle([35, 18, 51, 23], fill=fg)
    draw.rectangle([35, 18, 40, 32], fill=fg)
    draw.rectangle([35, 29, 51, 34], fill=fg)
    draw.rectangle([46, 32, 51, 46], fill=fg)
    draw.rectangle([35, 41, 51, 46], fill=fg)

    return img


class SystemTrayManager:
    """Runs a Windows System Tray icon on a detached thread with Tk-safe callbacks."""

    def __init__(
        self,
        on_open: Callable[[], None],
        on_toggle_minibar: Callable[[], None],
        on_clear_alerts: Callable[[], None],
        on_toggle_pause: Callable[[], None],
        on_exit: Callable[[], None],
    ) -> None:
        self._on_open = on_open
        self._on_toggle_minibar = on_toggle_minibar
        self._on_clear_alerts = on_clear_alerts
        self._on_toggle_pause = on_toggle_pause
        self._on_exit = on_exit
        self._icon = None
        self._state = "idle"
        self._img_idle = create_tray_image("idle")
        self._img_seren = create_tray_image("seren")
        self._img_alert = create_tray_image("alert")

    def start(self) -> bool:
        try:
            import pystray

            menu = pystray.Menu(
                pystray.MenuItem("Open RS3 Alert Watcher", lambda _i, _m: self._on_open(), default=True),
                pystray.MenuItem("Show / Hide Mini Bar", lambda _i, _m: self._on_toggle_minibar()),
                pystray.MenuItem("Clear All Alerts", lambda _i, _m: self._on_clear_alerts()),
                pystray.MenuItem("Pause / Resume", lambda _i, _m: self._on_toggle_pause()),
                pystray.Menu.SEPARATOR,
                pystray.MenuItem("Exit", lambda _i, _m: self._on_exit()),
            )
            self._icon = pystray.Icon(
                "RS3AlertWatcher",
                self._img_idle,
                "RS3 Multi-Client Alert Watcher",
                menu,
            )
            self._icon.run_detached()
            return True
        except Exception:
            self._icon = None
            return False

    def set_state(self, state: str, tooltip: str = "") -> None:
        if self._icon is None:
            return
        try:
            if state != self._state:
                self._state = state
                if state == "seren":
                    self._icon.icon = self._img_seren
                elif state == "alert":
                    self._icon.icon = self._img_alert
                else:
                    self._icon.icon = self._img_idle
            if tooltip:
                self._icon.title = tooltip[:120]
        except Exception:
            pass

    def stop(self) -> None:
        if self._icon is not None:
            try:
                self._icon.stop()
            except Exception:
                pass
            self._icon = None
