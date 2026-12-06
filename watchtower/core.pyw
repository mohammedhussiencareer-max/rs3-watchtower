"""The Watchtower Core Process (always-on engine, Win32 overlays, hotkeys, tray, disposable dashboard)."""

from __future__ import annotations

import os
import subprocess
import sys
import threading
import time
from typing import Optional

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

from PIL import Image, ImageDraw

from watchtower.engine import WatchtowerEngine
from watchtower.http_server import WatchtowerHTTPServer
from watchtower.overlay_win32 import WatchtowerOverlays
from watchtower.store import get_logger
from watchtower.win_native import (
    MOD_ALT,
    GlobalHotkeyManager,
    SingleInstanceGuard,
    set_per_monitor_v2_dpi,
)

LOG = get_logger("watchtower.core")
DASHBOARD_SCRIPT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "dashboard.pyw")


def _make_tray_icon(state: str = "idle") -> Image.Image:
    """Watchtower emblem tray icon (Basalt/Brass idle, Seren cyan, Zamorak red)."""
    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    if state == "seren":
        bg, ring, pupil = (18, 42, 44, 255), (111, 227, 214, 255), (111, 227, 214, 255)
    elif state == "alert":
        bg, ring, pupil = (54, 22, 20, 255), (240, 89, 75, 255), (240, 89, 75, 255)
    else:
        bg, ring, pupil = (20, 25, 26, 255), (140, 122, 79, 255), (111, 227, 214, 255)

    d.rounded_rectangle([3, 3, 60, 60], radius=12, fill=bg, outline=ring, width=4)
    # Stylized Watchtower eye
    d.arc([12, 18, 52, 46], 180, 360, fill=(230, 224, 207, 255), width=3)
    d.arc([12, 18, 52, 46], 0, 180, fill=(230, 224, 207, 255), width=3)
    d.ellipse([24, 24, 40, 40], fill=pupil)
    return img


class WatchtowerCoreApp:
    def __init__(self, guard: SingleInstanceGuard, start_minimized_cli: bool = False) -> None:
        self.guard = guard
        self._start_min_cli = start_minimized_cli
        self._stop_evt = threading.Event()
        self._dash_proc: Optional[subprocess.Popen] = None
        self._dash_lock = threading.Lock()

        self.overlays: Optional[WatchtowerOverlays] = None
        self.engine = WatchtowerEngine(on_toast=self._on_toast)
        self.hotkeys = GlobalHotkeyManager()
        self.http = WatchtowerHTTPServer(
            self.engine,
            on_reload_hotkeys=self._sync_hotkeys,
            on_toggle_strip=self._on_strip_toggled,
            on_autostart_script=os.path.abspath(__file__),
        )
        self._tray = None
        self._img_idle = _make_tray_icon("idle")
        self._img_seren = _make_tray_icon("seren")
        self._img_alert = _make_tray_icon("alert")
        self._tray_state = "idle"

    def _on_toast(self, item, client_name: str) -> None:
        if self.overlays is not None:
            self.overlays.enqueue_toast(item, client_name)

    def _on_strip_toggled(self) -> None:
        if self.overlays is not None:
            self.overlays.notify_sync()

    def _on_wall_keys(self, wall_open: bool) -> None:
        """Dynamically bind Alt+1..5 ONLY while The Wall is open so keys never leak or conflict."""
        for slot in range(1, 6):
            hk_id = 300 + slot
            if wall_open:
                vk = 0x30 + slot  # '1'..'5'

                def _make_cb(s=slot):
                    def _cb():
                        if self.overlays:
                            self.overlays._hide_wall()
                        self.engine.jump_to_slot(s)

                    return _cb

                self.hotkeys.set_raw_hotkey(hk_id, MOD_ALT, vk, _make_cb())
            else:
                self.hotkeys.set_raw_hotkey(hk_id, 0, 0, None)

    def _sync_hotkeys(self) -> None:
        self.hotkeys.set_hotkey(101, self.engine.cfg.jump_hotkey, self.engine.smart_jump_or_return)
        self.hotkeys.set_hotkey(102, self.engine.cfg.wall_hotkey, self._toggle_wall)

    def _toggle_wall(self) -> None:
        if self.overlays is not None:
            self.overlays.toggle_wall()

    def open_dashboard(self) -> None:
        """Launch disposable pywebview dashboard process (or bring existing one to front)."""
        with self._dash_lock:
            if self._dash_proc is not None and self._dash_proc.poll() is None:
                # Already open — try bringing it to front by title
                try:
                    import ctypes

                    hwnd = ctypes.windll.user32.FindWindowW(None, "The Watchtower — RS3 Multi-Client")
                    if hwnd:
                        ctypes.windll.user32.ShowWindowAsync(hwnd, 9)
                        ctypes.windll.user32.SetForegroundWindow(hwnd)
                        return
                except Exception:
                    return

            tok = self.http.mint_boot_token()
            env = os.environ.copy()
            env["WT_PORT"] = str(self.http.port)
            env["WT_BOOT_TOKEN"] = tok
            env["WT_CORE_PID"] = str(os.getpid())

            pyw = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
            exe = pyw if os.path.isfile(pyw) else sys.executable
            try:
                self._dash_proc = subprocess.Popen(
                    [exe, DASHBOARD_SCRIPT],
                    cwd=ROOT_DIR,
                    env=env,
                )
            except Exception as exc:
                LOG.exception("Failed launching dashboard.pyw: %s", exc)

    def _start_tray(self) -> None:
        try:
            import pystray

            menu = pystray.Menu(
                pystray.MenuItem("Open Watchtower Dashboard", lambda _i, _m: self.open_dashboard(), default=True),
                pystray.MenuItem("Toggle Live Wall", lambda _i, _m: self._toggle_wall()),
                pystray.MenuItem("Clear All Alerts", lambda _i, _m: self.engine.clear_all_alerts()),
                pystray.MenuItem("Pause / Resume", lambda _i, _m: self.engine.toggle_monitoring()),
                pystray.Menu.SEPARATOR,
                pystray.MenuItem("Exit Watchtower", lambda _i, _m: self.shutdown()),
            )
            self._tray = pystray.Icon("RS3Watchtower", self._img_idle, "The Watchtower — RS3", menu)
            self._tray.run_detached()
        except Exception as exc:
            LOG.warning("Tray init failed: %s", exc)

    def _tray_sync_loop(self) -> None:
        while not self._stop_evt.is_set():
            try:
                snap = self.engine.get_snapshot()
                if self._tray is not None and snap:
                    clients = snap.get("clients", [])
                    alerts = [c["top_alert"] for c in clients if c.get("top_alert") and not c.get("muted")]
                    if any(a["kind"] == "seren" for a in alerts):
                        new_st = "seren"
                        tip = "The Watchtower — SEREN SPIRIT!"
                    elif alerts:
                        new_st = "alert"
                        tip = f"The Watchtower — {len(alerts)} alert(s) waiting"
                    else:
                        new_st = "idle"
                        tip = f"The Watchtower — {len(clients)} watched"
                    if new_st != self._tray_state:
                        self._tray_state = new_st
                        self._tray.icon = (
                            self._img_seren if new_st == "seren" else (self._img_alert if new_st == "alert" else self._img_idle)
                        )
                    self._tray.title = tip
            except Exception:
                pass
            self._stop_evt.wait(0.8)

    def run(self) -> None:
        self.engine.start()
        self.http.start()
        self.overlays = WatchtowerOverlays(self.engine, on_wall_keys=self._on_wall_keys)
        self.overlays.start()

        self.hotkeys.start()
        self._sync_hotkeys()
        self._start_tray()
        self.guard.start_show_listener(self.open_dashboard)

        if not (self._start_min_cli or self.engine.cfg.start_minimized):
            self.open_dashboard()

        threading.Thread(target=self._tray_sync_loop, name="WatchtowerTraySync", daemon=True).start()
        LOG.info("Watchtower Core started cleanly (pid=%d, port=%d)", os.getpid(), self.http.port)

        try:
            while not self._stop_evt.is_set():
                self._stop_evt.wait(0.5)
        except KeyboardInterrupt:
            self.shutdown()

    def shutdown(self) -> None:
        if self._stop_evt.is_set():
            return
        self._stop_evt.set()
        LOG.info("Shutting down Watchtower Core...")
        with self._dash_lock:
            if self._dash_proc is not None and self._dash_proc.poll() is None:
                try:
                    self._dash_proc.terminate()
                except Exception:
                    pass
        self.hotkeys.stop()
        if self.overlays is not None:
            self.overlays.stop()
        self.http.stop()
        self.engine.stop()
        if self._tray is not None:
            try:
                self._tray.stop()
            except Exception:
                pass
        self.guard.release()


def main() -> None:
    set_per_monitor_v2_dpi()
    guard = SingleInstanceGuard()
    if not guard.acquire_or_signal_existing():
        return
    start_min = "--minimized" in sys.argv
    app = WatchtowerCoreApp(guard, start_minimized_cli=start_min)
    app.run()


if __name__ == "__main__":
    main()
