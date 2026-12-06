"""Atomic settings persistence, v1 migration, rotating logs, and alert history store."""

from __future__ import annotations

import json
import logging
from logging.handlers import RotatingFileHandler
import os
import shutil
import threading
import time
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

import cv2
import numpy as np

from watchtower.events import AlertItem, CustomSnipRule

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SETTINGS_PATH = os.path.join(ROOT_DIR, "settings.json")
SNIPS_DIR = os.path.join(ROOT_DIR, "custom_snips")
LOGS_DIR = os.path.join(ROOT_DIR, "logs")
HISTORY_DIR = os.path.join(ROOT_DIR, "history_frames")


def get_logger(name: str = "watchtower") -> logging.Logger:
    logger = logging.getLogger(name)
    if logger.handlers:
        return logger
    logger.setLevel(logging.INFO)
    try:
        os.makedirs(LOGS_DIR, exist_ok=True)
        fh = RotatingFileHandler(
            os.path.join(LOGS_DIR, "watchtower.log"),
            maxBytes=1_500_000,
            backupCount=3,
            encoding="utf-8",
        )
        fh.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s"))
        logger.addHandler(fh)
    except Exception:
        pass
    return logger


LOG = get_logger("watchtower.store")


@dataclass
class WatchtowerConfig:
    # Detectors
    flash_enabled: bool = True
    flash_mode: str = "both"  # both | tint | solid
    flash_rgb: Tuple[int, int, int] = (255, 0, 255)
    flash_tolerance: int = 45
    flash_threshold_pct: float = 15.0
    capture_interval_ms: int = 200

    audio_enabled: bool = True
    audio_threshold: float = 0.015  # 0.002 .. 0.30

    seren_enabled: bool = True
    inv_full_enabled: bool = True
    progress_enabled: bool = True
    progress_alert_pct: int = 100
    arch_popup_enabled: bool = True

    lobby_timer_enabled: bool = True
    lobby_timer_minutes: float = 13.0

    # Actions & Overlays
    taskbar_flash: bool = True
    taskbar_flash_continuous: bool = False
    taskbar_red_progress: bool = False
    strip_enabled: bool = True
    strip_pos: Optional[Tuple[int, int]] = None
    toast_enabled: bool = True
    cursor_tag_enabled: bool = True
    peek_enabled: bool = True

    play_sound: bool = False
    sound_file: str = ""
    sound_volume: int = 80
    seren_sound_enabled: bool = True
    seren_sound_file: str = ""
    tts_enabled: bool = False
    tts_template: str = "{name} alert"

    # Behavior & Hotkeys
    jump_hotkey: str = "Alt+Q"
    wall_hotkey: str = "Alt+W"
    minimize_to_tray: bool = True
    start_minimized: bool = False
    auto_clear_on_focus: bool = True
    alert_once_until_focused: bool = True
    ignore_focused_client: bool = True
    cooldown_sec: float = 3.0
    reduced_motion: bool = False

    process_filter: str = "rs2client"
    slot_names: Dict[str, str] = field(default_factory=dict)
    custom_snips: List[CustomSnipRule] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "version": 2,
            "visual": {
                "enabled": self.flash_enabled,
                "seren_enabled": self.seren_enabled,
                "inv_full_enabled": self.inv_full_enabled,
                "progress_enabled": self.progress_enabled,
                "progress_alert_pct": self.progress_alert_pct,
                "arch_popup_enabled": self.arch_popup_enabled,
                "mode": self.flash_mode,
                "target_rgb": list(self.flash_rgb),
                "tolerance": self.flash_tolerance,
                "threshold_pct": self.flash_threshold_pct,
                "interval_ms": self.capture_interval_ms,
            },
            "audio": {
                "enabled": self.audio_enabled,
                "threshold": self.audio_threshold,
            },
            "actions": {
                "taskbar_flash": self.taskbar_flash,
                "taskbar_flash_continuous": self.taskbar_flash_continuous,
                "taskbar_red_progress": self.taskbar_red_progress,
                "mini_bar": self.strip_enabled,
                "popup_banner": self.toast_enabled,
                "cursor_tooltip": self.cursor_tag_enabled,
                "peek_enabled": self.peek_enabled,
                "play_sound": self.play_sound,
                "sound_file": self.sound_file,
                "sound_volume": self.sound_volume,
                "seren_sound_enabled": self.seren_sound_enabled,
                "seren_sound_file": self.seren_sound_file,
                "tts_enabled": self.tts_enabled,
                "tts_template": self.tts_template,
                "jump_hotkey": self.jump_hotkey,
                "wall_hotkey": self.wall_hotkey,
                "minimize_to_tray": self.minimize_to_tray,
                "start_minimized": self.start_minimized,
                "lobby_timer_enabled": self.lobby_timer_enabled,
                "lobby_timer_minutes": self.lobby_timer_minutes,
                "auto_clear_on_focus": self.auto_clear_on_focus,
                "alert_once_until_focused": self.alert_once_until_focused,
                "ignore_focused_client": self.ignore_focused_client,
                "cooldown_sec": self.cooldown_sec,
                "reduced_motion": self.reduced_motion,
            },
            "process_filter": self.process_filter,
            "slot_names": dict(self.slot_names),
            "mini_pos": list(self.strip_pos) if self.strip_pos else None,
            "custom_snips": [r.to_dict() for r in self.custom_snips],
        }


class ConfigStore:
    """Thread-safe debounced atomic config store compatible with v1 and v2 settings.json."""

    def __init__(self, path: str = SETTINGS_PATH) -> None:
        self.path = path
        self._lock = threading.Lock()
        self._corrupt = False
        self._save_timer: Optional[threading.Timer] = None

    def load(self) -> WatchtowerConfig:
        cfg = WatchtowerConfig()
        if not os.path.isfile(self.path):
            return cfg
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                data = json.load(f)
            v = data.get("visual", {})
            cfg.flash_enabled = bool(v.get("enabled", True))
            cfg.seren_enabled = bool(v.get("seren_enabled", True))
            cfg.inv_full_enabled = bool(v.get("inv_full_enabled", True))
            cfg.progress_enabled = bool(v.get("progress_enabled", True))
            cfg.progress_alert_pct = int(v.get("progress_alert_pct", 100))
            cfg.arch_popup_enabled = bool(v.get("arch_popup_enabled", True))
            cfg.flash_mode = str(v.get("mode", "both"))
            rgb = v.get("target_rgb", [255, 0, 255])
            if isinstance(rgb, list) and len(rgb) == 3:
                cfg.flash_rgb = (int(rgb[0]), int(rgb[1]), int(rgb[2]))
            cfg.flash_tolerance = int(v.get("tolerance", 45))
            cfg.flash_threshold_pct = float(v.get("threshold_pct", 15.0))
            cfg.capture_interval_ms = max(100, min(500, int(v.get("interval_ms", 200))))

            a = data.get("audio", {})
            cfg.audio_enabled = bool(a.get("enabled", True))
            cfg.audio_threshold = float(a.get("threshold", 0.015))

            act = data.get("actions", {})
            cfg.taskbar_flash = bool(act.get("taskbar_flash", True))
            cfg.taskbar_flash_continuous = bool(act.get("taskbar_flash_continuous", False))
            cfg.taskbar_red_progress = bool(act.get("taskbar_red_progress", False))
            cfg.strip_enabled = bool(act.get("mini_bar", True))
            cfg.toast_enabled = bool(act.get("popup_banner", True))
            cfg.cursor_tag_enabled = bool(act.get("cursor_tooltip", True))
            cfg.peek_enabled = bool(act.get("peek_enabled", True))
            cfg.play_sound = bool(act.get("play_sound", False))
            cfg.sound_file = str(act.get("sound_file", ""))
            cfg.sound_volume = max(0, min(100, int(act.get("sound_volume", 80))))
            cfg.seren_sound_enabled = bool(act.get("seren_sound_enabled", True))
            cfg.seren_sound_file = str(act.get("seren_sound_file", ""))
            cfg.tts_enabled = bool(act.get("tts_enabled", False))
            cfg.tts_template = str(act.get("tts_template", "{name} alert"))
            cfg.jump_hotkey = str(act.get("jump_hotkey", "Alt+Q"))
            cfg.wall_hotkey = str(act.get("wall_hotkey", "Alt+W"))
            cfg.minimize_to_tray = bool(act.get("minimize_to_tray", True))
            cfg.start_minimized = bool(act.get("start_minimized", False))
            cfg.lobby_timer_enabled = bool(act.get("lobby_timer_enabled", True))
            cfg.lobby_timer_minutes = float(act.get("lobby_timer_minutes", 13.0))
            cfg.auto_clear_on_focus = bool(act.get("auto_clear_on_focus", True))
            cfg.alert_once_until_focused = bool(act.get("alert_once_until_focused", True))
            cfg.ignore_focused_client = bool(act.get("ignore_focused_client", True))
            cfg.cooldown_sec = float(act.get("cooldown_sec", 3.0))
            cfg.reduced_motion = bool(act.get("reduced_motion", False))

            cfg.process_filter = str(data.get("process_filter", "rs2client"))
            cfg.slot_names = dict(data.get("slot_names", {}))
            mp = data.get("mini_pos")
            if isinstance(mp, list) and len(mp) == 2:
                cfg.strip_pos = (int(mp[0]), int(mp[1]))

            snips: List[CustomSnipRule] = []
            for item in data.get("custom_snips", []):
                try:
                    # Migrate v1 absolute image_path -> relative filename under custom_snips/
                    img_file = item.get("image_file")
                    if not img_file and item.get("image_path"):
                        img_file = os.path.basename(str(item["image_path"]))
                    if not img_file:
                        continue
                    roi = item.get("roi")
                    roi_t = tuple(int(v) for v in roi) if isinstance(roi, list) and len(roi) == 4 else None
                    snips.append(
                        CustomSnipRule(
                            snip_id=str(item["snip_id"]),
                            name=str(item["name"]),
                            image_file=str(img_file),
                            enabled=bool(item.get("enabled", True)),
                            color_mode=str(item.get("color_mode", "gray")),
                            trigger_on=str(item.get("trigger_on", "appears")),
                            threshold=float(item.get("threshold", 0.82)),
                            roi=roi_t,
                        )
                    )
                except Exception:
                    continue
            cfg.custom_snips = snips
            self._corrupt = False
        except Exception as exc:
            self._corrupt = True
            LOG.exception("Corrupt settings.json (will not overwrite): %s", exc)
        return cfg

    def save_debounced(self, cfg: WatchtowerConfig, delay_sec: float = 0.4) -> None:
        data = cfg.to_dict()
        with self._lock:
            if self._corrupt:
                return
            if self._save_timer is not None:
                self._save_timer.cancel()
            self._save_timer = threading.Timer(delay_sec, self._write_atomic, args=(data,))
            self._save_timer.daemon = True
            self._save_timer.start()

    def save_now(self, cfg: WatchtowerConfig) -> None:
        data = cfg.to_dict()
        with self._lock:
            if self._corrupt:
                return
            if self._save_timer is not None:
                self._save_timer.cancel()
                self._save_timer = None
        self._write_atomic(data)

    def _write_atomic(self, data: dict) -> None:
        tmp = self.path + ".tmp"
        bak = self.path + ".bak"
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2)
                f.flush()
                os.fsync(f.fileno())
            if os.path.isfile(self.path):
                try:
                    shutil.copy2(self.path, bak)
                except Exception:
                    pass
            os.replace(tmp, self.path)
        except Exception as exc:
            LOG.exception("Atomic settings save failed: %s", exc)


class AlertHistoryStore:
    """Local alert timeline + snapshot JPEG store (capped at 200 alerts / 100 MB)."""

    MAX_ITEMS = 200
    MAX_BYTES = 100 * 1024 * 1024

    def __init__(self, frames_dir: str = HISTORY_DIR) -> None:
        self.frames_dir = frames_dir
        self._lock = threading.Lock()
        self._items: List[AlertItem] = []
        os.makedirs(self.frames_dir, exist_ok=True)

    def record(self, item: AlertItem, frame_bgra: Optional[np.ndarray] = None) -> AlertItem:
        snap_name = ""
        if frame_bgra is not None and frame_bgra.size > 0:
            try:
                h, w = frame_bgra.shape[:2]
                tw = min(640, w)
                th = max(1, int(h * (tw / float(w))))
                small = cv2.resize(frame_bgra[:, :, :3], (tw, th), interpolation=cv2.INTER_AREA)
                snap_name = f"{item.alert_id}.jpg"
                out_path = os.path.join(self.frames_dir, snap_name)
                cv2.imwrite(out_path, small, [int(cv2.IMWRITE_JPEG_QUALITY), 80])
            except Exception:
                snap_name = ""

        stored = AlertItem(
            alert_id=item.alert_id,
            client_id=item.client_id,
            hwnd=item.hwnd,
            kind=item.kind,
            rule_id=item.rule_id,
            title=item.title,
            detail=item.detail,
            score=item.score,
            ts=item.ts,
            snapshot_file=snap_name,
        )
        with self._lock:
            self._items.insert(0, stored)
            while len(self._items) > self.MAX_ITEMS:
                old = self._items.pop()
                self._remove_file(old.snapshot_file)
        self._enforce_disk_cap()
        return stored

    def list_items(self, limit: int = 100) -> List[dict]:
        with self._lock:
            return [it.to_dict() for it in self._items[:limit]]

    def get_snapshot_path(self, alert_id: str) -> Optional[str]:
        safe_id = os.path.basename(alert_id)
        with self._lock:
            for it in self._items:
                if it.alert_id == safe_id and it.snapshot_file:
                    p = os.path.join(self.frames_dir, it.snapshot_file)
                    return p if os.path.isfile(p) else None
        return None

    def clear_all(self) -> None:
        with self._lock:
            old_files = [it.snapshot_file for it in self._items if it.snapshot_file]
            self._items.clear()
        for fn in old_files:
            self._remove_file(fn)
        # Clean any orphan jpgs in history_frames/
        try:
            for fn in os.listdir(self.frames_dir):
                if fn.endswith(".jpg"):
                    self._remove_file(fn)
        except Exception:
            pass

    def _remove_file(self, filename: str) -> None:
        if not filename:
            return
        try:
            p = os.path.join(self.frames_dir, os.path.basename(filename))
            if os.path.isfile(p):
                os.remove(p)
        except Exception:
            pass

    def _enforce_disk_cap(self) -> None:
        try:
            entries = []
            total = 0
            for fn in os.listdir(self.frames_dir):
                if not fn.endswith(".jpg"):
                    continue
                p = os.path.join(self.frames_dir, fn)
                st = os.stat(p)
                total += st.st_size
                entries.append((st.st_mtime, st.st_size, p))
            if total <= self.MAX_BYTES:
                return
            entries.sort()  # oldest first
            for _mt, sz, p in entries:
                if total <= self.MAX_BYTES:
                    break
                try:
                    os.remove(p)
                    total -= sz
                except Exception:
                    pass
        except Exception:
            pass
