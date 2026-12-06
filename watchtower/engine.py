"""Single-owner Watchtower state machine, honest logout fuse, Up Next forecast, and triage."""

from __future__ import annotations

import os
import queue
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Set, Tuple

import cv2
import numpy as np

from watchtower.audio import OnsetAudioWatcher
from watchtower.capture import CaptureManager
from watchtower.events import ALERT_META, AlertItem, AlertKind, CustomSnipRule, alert_priority
from watchtower.sound import SoundAndVoice
from watchtower.store import (
    SNIPS_DIR,
    AlertHistoryStore,
    ConfigStore,
    WatchtowerConfig,
    get_logger,
)
from watchtower.vision import WatchtowerVision
from watchtower.win_native import (
    RSClientWindow,
    TaskbarProgressHelper,
    find_rs3_windows,
    flash_taskbar,
    focus_client_safe,
    get_foreground_hwnd,
    get_last_input_age_sec,
    is_window_valid,
    stop_flash_taskbar,
)

LOG = get_logger("watchtower.engine")


@dataclass
class _ClientState:
    client_id: str
    slot: int
    window: RSClientWindow
    name: str
    muted: bool = False
    snooze_until: float = 0.0
    # Honest logout fuse: None means "unknown" (hollow notches) until real input while focused
    last_input_ts: Optional[float] = None
    logout_alerted: bool = False
    blind_alerted: bool = False
    active_alerts: List[AlertItem] = field(default_factory=list)
    last_rule_trigger_ts: Dict[str, float] = field(default_factory=dict)
    visual_score: float = 0.0
    audio_peak: float = 0.0
    crafting_active: bool = False
    crafting_pct: float = 0.0
    crafting_eta_sec: Optional[float] = None
    rule_scores: Dict[str, float] = field(default_factory=dict)
    last_processed_seq: int = 0
    capture_status: str = "waiting"
    frame_seq: int = 0


class WatchtowerEngine:
    """
    Single-owner engine loop.
    All external mutations post to _cmd_q or go through synchronized methods;
    UI / overlays read immutable snapshots via get_snapshot().
    """

    def __init__(self, on_toast: Optional[Callable[[AlertItem, str], None]] = None) -> None:
        self.store = ConfigStore()
        self.cfg: WatchtowerConfig = self.store.load()
        self.history = AlertHistoryStore()
        self.capture = CaptureManager(self.cfg.capture_interval_ms)
        self.vision = WatchtowerVision()
        self.vision.set_custom_snips(self.cfg.custom_snips)
        self.sound = SoundAndVoice()
        self.tb_progress = TaskbarProgressHelper()
        self._on_toast = on_toast

        self.audio = OnsetAudioWatcher(self._on_audio_onset)
        self.audio.configure(self.cfg.audio_enabled, self.cfg.audio_threshold)

        self._lock = threading.RLock()
        self._clients: Dict[int, _ClientState] = {}  # hwnd -> _ClientState
        self._id_to_hwnd: Dict[str, int] = {}
        self._monitoring = True
        self._rules_page_open = False
        self._return_hwnd: int = 0
        self._own_hwnds: Set[int] = set()
        self._session_stats: Dict[str, int] = {
            "seren": 0,
            "artefact": 0,
            "inv_full": 0,
            "crafting": 0,
            "custom": 0,
            "total": 0,
        }
        self._snapshot: dict = {}
        self._snapshot_ver = 0
        self._sse_cond = threading.Condition()

        self._incoming_q: "queue.Queue[tuple]" = queue.Queue()
        self._running = False
        self._engine_thread: Optional[threading.Thread] = None
        self._vision_thread: Optional[threading.Thread] = None

    def register_own_hwnd(self, hwnd: int) -> None:
        if hwnd:
            with self._lock:
                self._own_hwnds.add(int(hwnd))

    def set_rules_page_open(self, is_open: bool) -> None:
        with self._lock:
            self._rules_page_open = bool(is_open)

    def start(self) -> None:
        if self._running:
            return
        self._running = True
        self.audio.start()
        self._engine_thread = threading.Thread(target=self._engine_loop, name="WatchtowerEngine", daemon=True)
        self._vision_thread = threading.Thread(target=self._vision_loop, name="WatchtowerVision", daemon=True)
        self._engine_thread.start()
        self._vision_thread.start()
        self._publish_snapshot()

    def stop(self) -> None:
        self._running = False
        self.store.save_now(self.cfg)
        self.audio.stop()
        self.capture.stop_all()
        with self._lock:
            for hwnd in list(self._clients.keys()):
                stop_flash_taskbar(hwnd)
                self.tb_progress.clear(hwnd)
        self.sound.shutdown()
        with self._sse_cond:
            self._sse_cond.notify_all()

    # ---------- Read-Only Snapshot & Waiters ----------
    def get_snapshot(self) -> dict:
        with self._lock:
            return self._snapshot

    def wait_snapshot_change(self, last_ver: int, timeout: float = 1.0) -> Tuple[int, dict]:
        with self._sse_cond:
            if self._snapshot_ver == last_ver and self._running:
                self._sse_cond.wait(timeout=timeout)
            return (self._snapshot_ver, self._snapshot)

    def resolve_client_hwnd(self, client_id: str) -> Optional[int]:
        with self._lock:
            return self._id_to_hwnd.get(client_id)

    # ---------- External Actions (Dashboard / Overlays / Hotkeys) ----------
    def focus_client_by_id(self, client_id: str) -> bool:
        hwnd = self.resolve_client_hwnd(client_id)
        if not hwnd:
            return False
        return self.focus_client_by_hwnd(hwnd)

    def focus_client_by_hwnd(self, hwnd: int) -> bool:
        """Call directly from input handler (WM_LBUTTONUP / WM_HOTKEY / AllowSetForegroundWindow)."""
        ok = focus_client_safe(hwnd)
        self.clear_client_alerts(hwnd)
        return ok

    def smart_jump_or_return(self) -> str:
        """
        Called directly on the hotkey thread so SetForegroundWindow has native foreground rights.
        Jumps to highest-priority alerting client, then next, then returns to Chrome / previous window!
        """
        fg = get_foreground_hwnd()
        with self._lock:
            rs_hwnds = set(self._clients.keys())
            own = set(self._own_hwnds)
            candidates: List[Tuple[int, int, int, str]] = []
            for h, st in self._clients.items():
                if st.muted or time.time() < st.snooze_until:
                    continue
                if st.active_alerts:
                    top_p = alert_priority(st.active_alerts[0].kind)
                    candidates.append((top_p, st.slot, h, st.name))

            if candidates:
                if fg and fg not in rs_hwnds and fg not in own:
                    self._return_hwnd = fg
                candidates.sort()
                target_hwnd = candidates[0][2]
                target_name = candidates[0][3]
            else:
                target_hwnd = 0
                target_name = ""
                ret_hwnd = self._return_hwnd if (fg in rs_hwnds and is_window_valid(self._return_hwnd)) else 0
                if ret_hwnd:
                    self._return_hwnd = 0

        if target_hwnd:
            self.focus_client_by_hwnd(target_hwnd)
            return f"jumped:{target_name}"
        if ret_hwnd:
            focus_client_safe(ret_hwnd)
            return "returned"
        return "idle"

    def jump_to_slot(self, slot_num: int) -> bool:
        with self._lock:
            for h, st in self._clients.items():
                if st.slot == slot_num:
                    target = h
                    break
            else:
                return False
        return self.focus_client_by_hwnd(target)

    def clear_client_alerts(self, hwnd: int) -> None:
        with self._lock:
            st = self._clients.get(hwnd)
            if st is not None:
                st.active_alerts.clear()
        stop_flash_taskbar(hwnd)
        self.tb_progress.clear(hwnd)
        self._publish_snapshot()

    def clear_all_alerts(self) -> None:
        with self._lock:
            hwnds = list(self._clients.keys())
            for st in self._clients.values():
                st.active_alerts.clear()
        for h in hwnds:
            stop_flash_taskbar(h)
            self.tb_progress.clear(h)
        self._publish_snapshot()

    def toggle_mute_client(self, client_id: str) -> bool:
        with self._lock:
            hwnd = self._id_to_hwnd.get(client_id)
            if not hwnd or hwnd not in self._clients:
                return False
            st = self._clients[hwnd]
            st.muted = not st.muted
            if st.muted:
                st.active_alerts.clear()
                stop_flash_taskbar(hwnd)
                self.tb_progress.clear(hwnd)
            muted = st.muted
        self._publish_snapshot()
        return muted

    def snooze_client(self, client_id: str, minutes: float = 5.0) -> bool:
        with self._lock:
            hwnd = self._id_to_hwnd.get(client_id)
            if not hwnd or hwnd not in self._clients:
                return False
            st = self._clients[hwnd]
            st.snooze_until = time.time() + max(0.0, minutes * 60.0)
            st.active_alerts.clear()
            stop_flash_taskbar(hwnd)
            self.tb_progress.clear(hwnd)
        self._publish_snapshot()
        return True

    def rename_client(self, client_id: str, new_name: str) -> bool:
        with self._lock:
            hwnd = self._id_to_hwnd.get(client_id)
            if not hwnd or hwnd not in self._clients:
                return False
            st = self._clients[hwnd]
            clean = (new_name or "").strip()[:20] or f"RS {st.slot}"
            st.name = clean
            self.cfg.slot_names[str(st.slot)] = clean
            self.store.save_debounced(self.cfg)
        self._publish_snapshot()
        return True

    def reset_client_fuse(self, client_id: str) -> bool:
        with self._lock:
            hwnd = self._id_to_hwnd.get(client_id)
            if not hwnd or hwnd not in self._clients:
                return False
            st = self._clients[hwnd]
            st.last_input_ts = time.time()
            st.logout_alerted = False
        self._publish_snapshot()
        return True

    def toggle_monitoring(self) -> bool:
        with self._lock:
            self._monitoring = not self._monitoring
            val = self._monitoring
        self._publish_snapshot()
        return val

    def trigger_manual_test(self, client_id: str, kind_str: str = "manual", title: str = "") -> bool:
        with self._lock:
            hwnd = self._id_to_hwnd.get(client_id)
            if not hwnd:
                # Pick first available client if client_id empty
                hwnd = next(iter(self._clients.keys()), 0)
            if not hwnd:
                return False
        try:
            kind = AlertKind(kind_str)
        except Exception:
            kind = AlertKind.MANUAL
        meta = ALERT_META.get(kind, ALERT_META[AlertKind.MANUAL])
        label = title.strip() if title else meta["label"]
        self._emit_alert(hwnd, kind, f"test_{kind.value}", label, "Manual test trigger", 100.0, force=True)
        return True

    def update_config_patch(self, patch: dict) -> WatchtowerConfig:
        with self._lock:
            c = self.cfg
            for k, v in patch.items():
                if k == "flash_rgb" and isinstance(v, list) and len(v) == 3:
                    c.flash_rgb = (int(v[0]), int(v[1]), int(v[2]))
                elif k == "strip_pos":
                    c.strip_pos = (int(v[0]), int(v[1])) if isinstance(v, list) and len(v) == 2 else None
                elif hasattr(c, k) and k not in ("custom_snips", "slot_names"):
                    cur = getattr(c, k)
                    if isinstance(cur, bool):
                        setattr(c, k, bool(v))
                    elif isinstance(cur, int):
                        setattr(c, k, int(v))
                    elif isinstance(cur, float):
                        setattr(c, k, float(v))
                    elif isinstance(cur, str):
                        setattr(c, k, str(v))
            self.audio.configure(c.audio_enabled, c.audio_threshold)
            self.capture.set_interval_ms(c.capture_interval_ms)
            self.store.save_debounced(c)
        self._publish_snapshot()
        return self.cfg

    # ---------- Custom Snips (In-Dashboard Frozen WGC Frame!) ----------
    def test_snip_crop(
        self, frame_id: str, x1: int, y1: int, x2: int, y2: int, color_mode: str = "gray"
    ) -> dict:
        frozen = self.capture.get_frozen_frame(frame_id)
        if frozen is None:
            return {"ok": False, "error": "Frozen frame expired"}
        _src_hwnd, bgra = frozen
        h, w = bgra.shape[:2]
        x1, x2 = max(0, min(w - 1, int(x1))), max(1, min(w, int(x2)))
        y1, y2 = max(0, min(h - 1, int(y1))), max(1, min(h, int(y2)))
        if (x2 - x1) < 8 or (y2 - y1) < 8:
            return {"ok": False, "error": "Selection too small (min 8x8 px)"}
        tmpl_bgr = bgra[y1:y2, x1:x2, :3]

        scores = []
        frames = self.capture.get_all_latest_frames()
        with self._lock:
            clients_list = list(self._clients.values())
        for st in clients_list:
            fr = frames.get(st.window.hwnd)
            sc = self.vision.evaluate_template_on_frame(fr, tmpl_bgr, color_mode) if fr is not None else 0.0
            scores.append({"client_id": st.client_id, "name": st.name, "score": round(sc * 100.0, 1)})
        return {"ok": True, "scores": scores}

    def save_snip_from_frame(
        self,
        frame_id: str,
        x1: int,
        y1: int,
        x2: int,
        y2: int,
        name: str,
        color_mode: str = "gray",
        trigger_on: str = "appears",
        threshold: float = 0.82,
        lock_roi: bool = False,
    ) -> dict:
        frozen = self.capture.get_frozen_frame(frame_id)
        if frozen is None:
            return {"ok": False, "error": "Frozen frame expired"}
        _src_hwnd, bgra = frozen
        h, w = bgra.shape[:2]
        x1, x2 = max(0, min(w - 1, int(x1))), max(1, min(w, int(x2)))
        y1, y2 = max(0, min(h - 1, int(y1))), max(1, min(h, int(y2)))
        if (x2 - x1) < 8 or (y2 - y1) < 8:
            return {"ok": False, "error": "Selection too small"}

        os.makedirs(SNIPS_DIR, exist_ok=True)
        snip_id = f"snip_{int(time.time() * 1000)}"
        img_file = f"{snip_id}.png"
        out_path = os.path.join(SNIPS_DIR, img_file)
        cv2.imwrite(out_path, bgra[y1:y2, x1:x2, :3])

        roi = None
        if lock_roi:
            pad = 40
            roi = (max(0, x1 - pad), max(0, y1 - pad), min(w, x2 + pad), min(h, y2 + pad))

        rule = CustomSnipRule(
            snip_id=snip_id,
            name=(name or "Custom Snip").strip()[:32] or "Custom Snip",
            image_file=img_file,
            enabled=True,
            color_mode="color" if color_mode == "color" else "gray",
            trigger_on="disappears" if trigger_on == "disappears" else "appears",
            threshold=max(0.65, min(0.97, float(threshold))),
            roi=roi,
        )
        with self._lock:
            self.cfg.custom_snips.append(rule)
            self.vision.set_custom_snips(self.cfg.custom_snips)
            self.store.save_now(self.cfg)
        self._publish_snapshot()
        return {"ok": True, "rule": rule.to_dict()}

    def update_custom_snip(self, snip_id: str, enabled: Optional[bool] = None, threshold: Optional[float] = None) -> bool:
        with self._lock:
            updated = False
            new_list: List[CustomSnipRule] = []
            for r in self.cfg.custom_snips:
                if r.snip_id == snip_id:
                    updated = True
                    new_list.append(
                        CustomSnipRule(
                            snip_id=r.snip_id,
                            name=r.name,
                            image_file=r.image_file,
                            enabled=r.enabled if enabled is None else bool(enabled),
                            color_mode=r.color_mode,
                            trigger_on=r.trigger_on,
                            threshold=r.threshold if threshold is None else max(0.65, min(0.97, float(threshold))),
                            roi=r.roi,
                        )
                    )
                else:
                    new_list.append(r)
            if updated:
                self.cfg.custom_snips = new_list
                self.vision.set_custom_snips(new_list)
                self.store.save_debounced(self.cfg)
        if updated:
            self._publish_snapshot()
        return updated

    def delete_custom_snip(self, snip_id: str) -> bool:
        img_to_del = ""
        with self._lock:
            kept = []
            for r in self.cfg.custom_snips:
                if r.snip_id == snip_id:
                    img_to_del = os.path.join(SNIPS_DIR, os.path.basename(r.image_file))
                else:
                    kept.append(r)
            if len(kept) == len(self.cfg.custom_snips):
                return False
            self.cfg.custom_snips = kept
            self.vision.set_custom_snips(kept)
            self.store.save_now(self.cfg)
        if img_to_del and os.path.isfile(img_to_del):
            try:
                os.remove(img_to_del)
            except Exception:
                pass
        self._publish_snapshot()
        return True

    def tighten_rule_false_alarm(self, rule_id: str) -> dict:
        """Tighten threshold slightly for a rule after a false alarm and preview impact."""
        with self._lock:
            if rule_id == "flash":
                self.cfg.flash_threshold_pct = min(75.0, self.cfg.flash_threshold_pct + 5.0)
                self.store.save_debounced(self.cfg)
                self._publish_snapshot()
                return {"ok": True, "detail": f"Flash threshold raised to {self.cfg.flash_threshold_pct:.0f}%"}
            if rule_id == "audio":
                self.cfg.audio_threshold = min(0.30, self.cfg.audio_threshold + 0.015)
                self.audio.configure(self.cfg.audio_enabled, self.cfg.audio_threshold)
                self.store.save_debounced(self.cfg)
                self._publish_snapshot()
                return {"ok": True, "detail": f"Audio threshold raised to {self.cfg.audio_threshold * 100:.1f}%"}
            for r in self.cfg.custom_snips:
                if r.snip_id == rule_id:
                    new_th = min(0.96, round(r.threshold + 0.04, 2))
                    self.update_custom_snip(rule_id, threshold=new_th)
                    return {"ok": True, "detail": f"'{r.name}' strictness raised to {new_th:.2f}"}
        return {"ok": False, "detail": "Built-in detector uses fixed structural match"}

    # ---------- Internal Callbacks & Loops ----------
    def _on_audio_onset(self, hwnd: int, peak: float) -> None:
        self._incoming_q.put(("audio", hwnd, peak))

    def _emit_alert(
        self,
        hwnd: int,
        kind: AlertKind,
        rule_id: str,
        title: str,
        detail: str,
        score: float,
        force: bool = False,
    ) -> None:
        now = time.time()
        with self._lock:
            st = self._clients.get(hwnd)
            if st is None:
                return
            if not force:
                if not self._monitoring or st.muted or now < st.snooze_until:
                    return
                if self.cfg.ignore_focused_client and get_foreground_hwnd() == hwnd:
                    return
                last_rule = st.last_rule_trigger_ts.get(rule_id, 0.0)
                if kind in (AlertKind.AUDIO, AlertKind.FLASH) and (now - last_rule) < self.cfg.cooldown_sec:
                    return

            # Track whether we should fire disruptive outputs (taskbar flash, sound, toast)
            prev_top_prio = alert_priority(st.active_alerts[0].kind) if st.active_alerts else 99
            new_prio = alert_priority(kind)
            already_alerting = len(st.active_alerts) > 0
            should_notify = (
                force
                or (not self.cfg.alert_once_until_focused)
                or (not already_alerting)
                or (new_prio < prev_top_prio)
            )

            st.last_rule_trigger_ts[rule_id] = now
            item = AlertItem(
                alert_id=f"al_{int(now * 1000)}_{uuid.uuid4().hex[:5]}",
                client_id=st.client_id,
                hwnd=hwnd,
                kind=kind,
                rule_id=rule_id,
                title=title,
                detail=detail,
                score=score,
                ts=now,
            )

            # Capture snapshot frame for History ("Why did this fire?")
            slot = self.capture.get_latest_slot(hwnd)
            frame_bgra = slot.bgra if slot is not None else None
            stored_item = self.history.record(item, frame_bgra)

            # Keep a set/list of unique active rule alerts per client (never drops distinct alerts!)
            st.active_alerts = [a for a in st.active_alerts if a.rule_id != rule_id]
            st.active_alerts.append(stored_item)
            st.active_alerts.sort(key=lambda a: (alert_priority(a.kind), -a.ts))

            # Update session stats (skip manual tests)
            if not force:
                self._session_stats["total"] += 1
                if kind.value in self._session_stats:
                    self._session_stats[kind.value] += 1

            client_name = st.name
            cfg = self.cfg

        if should_notify:
            if cfg.taskbar_flash:
                flash_taskbar(hwnd, count=1, continuous=cfg.taskbar_flash_continuous)
            if cfg.taskbar_red_progress:
                self.tb_progress.set_red(hwnd)
            self.sound.dispatch_for_alert(kind, title, client_name, cfg)
            if cfg.toast_enabled and self._on_toast is not None:
                try:
                    self._on_toast(stored_item, client_name)
                except Exception:
                    pass

        self._publish_snapshot()

    def _engine_loop(self) -> None:
        last_window_scan = 0.0
        last_pub = 0.0
        while self._running:
            try:
                now = time.time()

                # 1) Drain incoming audio onset events
                while True:
                    try:
                        ev_type, hwnd, val = self._incoming_q.get_nowait()
                        if ev_type == "audio":
                            self._emit_alert(
                                hwnd,
                                AlertKind.AUDIO,
                                "audio",
                                "Sound Alert",
                                f"Audio onset spike {val * 100:.1f}%",
                                val * 100.0,
                            )
                    except queue.Empty:
                        break

                # 2) Rescan running RS3 windows every 1.5s
                if (now - last_window_scan) >= 1.5:
                    self._scan_windows(now)
                    last_window_scan = now

                # 3) Focus & Honest Logout Fuse (GetLastInputInfo)
                fg = get_foreground_hwnd()
                input_age = get_last_input_age_sec()
                logout_triggers: List[Tuple[int, float]] = []
                blind_triggers: List[int] = []

                with self._lock:
                    lobby_sec = max(60.0, self.cfg.lobby_timer_minutes * 60.0)
                    for h, st in self._clients.items():
                        st.audio_peak = self.audio.get_peak(st.window.pid)
                        cap_st, seq, _err = self.capture.get_capture_status(h, now)
                        st.capture_status = cap_st
                        st.frame_seq = seq

                        # Honest input check: only reset fuse on REAL input while this client is focused!
                        if h == fg:
                            if self.cfg.auto_clear_on_focus and st.active_alerts:
                                st.active_alerts.clear()
                                stop_flash_taskbar(h)
                                self.tb_progress.clear(h)
                            if input_age < 1.5:
                                st.last_input_ts = now - input_age
                                st.logout_alerted = False

                        # Check logout fuse (even if focused & player went AFK!)
                        if (
                            self._monitoring
                            and self.cfg.lobby_timer_enabled
                            and not st.muted
                            and now >= st.snooze_until
                            and st.last_input_ts is not None
                        ):
                            idle = now - st.last_input_ts
                            if idle >= lobby_sec and not st.logout_alerted:
                                st.logout_alerted = True
                                logout_triggers.append((h, idle))

                        # Blind client check (>5s without frames on a visible non-minimized client)
                        if cap_st == "blind" and not st.blind_alerted and not st.muted:
                            st.blind_alerted = True
                            blind_triggers.append(h)
                        elif cap_st == "ok":
                            st.blind_alerted = False

                for h, idle in logout_triggers:
                    mins, secs = divmod(int(idle), 60)
                    self._emit_alert(
                        h,
                        AlertKind.LOGOUT,
                        "logout",
                        "Logout Soon",
                        f"No input for {mins}:{secs:02d}",
                        100.0,
                    )

                for h in blind_triggers:
                    self._emit_alert(
                        h,
                        AlertKind.BLIND,
                        "blind",
                        "Capture Blind",
                        "Client stopped producing WGC frames (>5s)",
                        0.0,
                    )

                # 4) Publish snapshot at 5 Hz
                if (now - last_pub) >= 0.20:
                    self._publish_snapshot()
                    last_pub = now

            except Exception as exc:
                LOG.exception("Error in Watchtower engine loop: %s", exc)
            time.sleep(0.10)

    def _vision_loop(self) -> None:
        """Single worker processing latest frames across all clients with shared FrameContext."""
        while self._running:
            try:
                with self._lock:
                    items = [(h, st.last_processed_seq, st.muted) for h, st in self._clients.items()]
                    cfg = self.cfg
                    collect_scores = self._rules_page_open
                    monitoring = self._monitoring

                did_work = False
                for hwnd, last_seq, is_muted in items:
                    if not self._running:
                        break
                    slot = self.capture.get_latest_slot(hwnd)
                    if slot is None or slot.seq == last_seq:
                        continue
                    did_work = True
                    res = self.vision.process_frame(hwnd, slot.bgra, cfg, collect_rule_scores=collect_scores)
                    with self._lock:
                        st = self._clients.get(hwnd)
                        if st is not None:
                            st.last_processed_seq = slot.seq
                            st.visual_score = res.visual_score
                            st.crafting_active = res.crafting_active
                            st.crafting_pct = res.crafting_pct
                            st.crafting_eta_sec = res.crafting_eta_sec
                            if collect_scores:
                                st.rule_scores = res.rule_scores

                    if monitoring and not is_muted:
                        for kind, rule_id, title, detail, score in res.triggers:
                            self._emit_alert(hwnd, kind, rule_id, title, detail, score)

                if not did_work:
                    time.sleep(0.05)
                else:
                    time.sleep(0.02)
            except Exception as exc:
                LOG.exception("Error in Watchtower vision loop: %s", exc)
                time.sleep(0.2)

    def _scan_windows(self, now: float) -> None:
        found = find_rs3_windows(self.cfg.process_filter)
        new_hwnds = [w.hwnd for w in found]
        new_set = set(new_hwnds)

        with self._lock:
            removed = [h for h in self._clients if h not in new_set]
            for h in removed:
                st = self._clients.pop(h, None)
                if st:
                    self._id_to_hwnd.pop(st.client_id, None)
                self.vision.reset_client(h)

            used_slots = {st.slot for st in self._clients.values()}
            for win in found:
                if win.hwnd in self._clients:
                    self._clients[win.hwnd].window = win
                else:
                    slot = 1
                    while slot in used_slots:
                        slot += 1
                    used_slots.add(slot)
                    cid = f"c{slot}_{win.pid}"
                    name = self.cfg.slot_names.get(str(slot), f"RS {slot}")
                    self._clients[win.hwnd] = _ClientState(
                        client_id=cid,
                        slot=slot,
                        window=win,
                        name=name,
                    )
                    self._id_to_hwnd[cid] = win.hwnd

            pid_map = {st.window.pid: h for h, st in self._clients.items()}

        self.audio.set_pid_map(pid_map)
        self.capture.sync_clients(new_hwnds)

    def _publish_snapshot(self) -> None:
        now = time.time()
        fg = get_foreground_hwnd()
        with self._lock:
            lobby_min = self.cfg.lobby_timer_minutes
            lobby_sec = max(60.0, lobby_min * 60.0)
            clients_out = []
            up_next = []

            ordered = sorted(self._clients.values(), key=lambda s: s.slot)
            for st in ordered:
                h = st.window.hwnd
                in_front = (h == fg)
                if st.last_input_ts is None:
                    idle_sec = None
                    notches_left = None  # hollow = unknown
                    sec_to_logout = None
                else:
                    idle_sec = max(0.0, now - st.last_input_ts)
                    # 15 notches = 15 minutes burning down (1 notch per minute)
                    notches_left = max(0, min(15, int(15 - (idle_sec // 60))))
                    sec_to_logout = max(0.0, lobby_sec - idle_sec)

                snoozed = now < st.snooze_until
                top_alert = st.active_alerts[0].to_dict() if st.active_alerts else None
                clients_out.append(
                    {
                        "client_id": st.client_id,
                        "hwnd": h,
                        "pid": st.window.pid,
                        "slot": st.slot,
                        "name": st.name,
                        "in_front": in_front,
                        "muted": st.muted,
                        "snoozed_sec": max(0, int(st.snooze_until - now)) if snoozed else 0,
                        "capture_status": st.capture_status,
                        "frame_seq": st.frame_seq,
                        "idle_sec": None if idle_sec is None else round(idle_sec, 1),
                        "notches_left": notches_left,
                        "visual_score": round(st.visual_score, 1),
                        "audio_peak": round(st.audio_peak * 100.0, 1),
                        "crafting_active": st.crafting_active,
                        "crafting_pct": round(st.crafting_pct, 1),
                        "crafting_eta_sec": None if st.crafting_eta_sec is None else round(st.crafting_eta_sec, 0),
                        "alerts": [a.to_dict() for a in st.active_alerts],
                        "top_alert": top_alert,
                        "rule_scores": dict(st.rule_scores),
                    }
                )

                # Build Up Next forecast items
                if not st.muted and not snoozed:
                    if top_alert:
                        up_next.append(
                            {
                                "eta_sec": -1,
                                "eta_label": "now",
                                "client_id": st.client_id,
                                "client_name": st.name,
                                "label": top_alert["title"],
                                "color": top_alert["color"],
                                "glyph": top_alert["glyph"],
                            }
                        )
                    if st.crafting_active and st.crafting_eta_sec is not None:
                        eta = int(st.crafting_eta_sec)
                        m, s = divmod(eta, 60)
                        up_next.append(
                            {
                                "eta_sec": eta,
                                "eta_label": f"{m}:{s:02d}",
                                "client_id": st.client_id,
                                "client_name": st.name,
                                "label": f"Craft done ({st.crafting_pct:.0f}%)",
                                "color": ALERT_META[AlertKind.CRAFTING]["color"],
                                "glyph": ALERT_META[AlertKind.CRAFTING]["glyph"],
                            }
                        )
                    if self.cfg.lobby_timer_enabled and sec_to_logout is not None and sec_to_logout > 0:
                        eta = int(sec_to_logout)
                        m, s = divmod(eta, 60)
                        up_next.append(
                            {
                                "eta_sec": eta,
                                "eta_label": f"{m}:{s:02d}",
                                "client_id": st.client_id,
                                "client_name": st.name,
                                "label": "Logout warning",
                                "color": ALERT_META[AlertKind.LOGOUT]["color"] if eta < 180 else "#C98F3C",
                                "glyph": "⏱",
                            }
                        )

            up_next.sort(key=lambda x: x["eta_sec"])

            snap = {
                "ts": now,
                "monitoring": self._monitoring,
                "core_pid": os.getpid(),
                "clients": clients_out,
                "up_next": up_next[:6],
                "stats": dict(self._session_stats),
                "history_preview": self.history.list_items(limit=8),
                "config": self.cfg.to_dict(),
                "alert_count": sum(len(c["alerts"]) for c in clients_out if not c["muted"]),
            }
            self._snapshot = snap

        with self._sse_cond:
            self._snapshot_ver += 1
            self._sse_cond.notify_all()
