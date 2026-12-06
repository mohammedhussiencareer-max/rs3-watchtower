"""Single-owner WGC capture manager with latest-frame slots, blind recovery, and frozen snip frames."""

from __future__ import annotations

import threading
import time
import uuid
from dataclasses import dataclass
from typing import Dict, List, Optional, Set, Tuple

import cv2
import numpy as np

from watchtower.store import get_logger
from watchtower.win_native import is_window_minimized, is_window_valid

LOG = get_logger("watchtower.capture")


@dataclass
class FrameSlot:
    bgra: np.ndarray
    ts: float
    seq: int


class _WGCWorker:
    """Wraps a single windows-capture session for one HWND; copies into latest-frame slot only."""

    def __init__(self, hwnd: int, interval_ms: int, on_frame, on_closed) -> None:
        self.hwnd = hwnd
        self.interval_ms = max(100, int(interval_ms))
        self._on_frame = on_frame
        self._on_closed = on_closed
        self._control = None
        self._stopped = False
        self.error = ""

    def start(self) -> bool:
        try:
            from windows_capture import Frame, InternalCaptureControl, WindowsCapture

            cap = WindowsCapture(
                cursor_capture=False,
                draw_border=False,
                minimum_update_interval=self.interval_ms,
                window_hwnd=int(self.hwnd),
            )

            @cap.event
            def on_frame_arrived(frame: Frame, capture_control: InternalCaptureControl):
                if self._stopped:
                    capture_control.stop()
                    return
                try:
                    # Copy out of zero-copy mapped buffer immediately so WGC callback returns in <0.5ms
                    buf = np.array(frame.frame_buffer, copy=True)
                    self._on_frame(self.hwnd, buf)
                except Exception:
                    pass

            @cap.event
            def on_closed():
                self._stopped = True
                try:
                    self._on_closed(self.hwnd)
                except Exception:
                    pass

            self._control = cap.start_free_threaded()
            return True
        except Exception as exc:
            self.error = str(exc)
            LOG.warning("WGC start failed for hwnd=%s: %s", self.hwnd, exc)
            return False

    def stop(self) -> None:
        self._stopped = True
        ctrl = self._control
        self._control = None
        if ctrl is not None:
            try:
                if not ctrl.is_finished():
                    ctrl.stop()
            except Exception:
                pass


class CaptureManager:
    """
    Single-owner manager of WGC sessions across all RS3 clients.
    Guarantees:
    - Never calls sess.stop() while holding _lock (zero deadlock).
    - Never spawns duplicate sessions for the same HWND.
    - Detects blind clients (>5s without frames), retries once, and exposes blind status.
    - Caches lazy 480x270 preview JPEGs and frozen PNG frames for in-dashboard snipping.
    """

    def __init__(self, interval_ms: int = 200) -> None:
        self._lock = threading.Lock()
        self._interval_ms = max(100, int(interval_ms))
        self._desired_hwnds: Set[int] = set()
        self._sessions: Dict[int, _WGCWorker] = {}
        self._slots: Dict[int, FrameSlot] = {}
        self._seq_counter = 0
        self._preview_cache: Dict[int, Tuple[int, bytes]] = {}
        self._frozen_frames: Dict[str, Tuple[float, int, np.ndarray]] = {}  # frame_id -> (ts, hwnd, bgra)
        self._blind_restarted: Set[int] = set()
        self._errors: Dict[int, str] = {}

    def set_interval_ms(self, interval_ms: int) -> None:
        clamped = max(100, min(500, int(interval_ms)))
        old_sessions: List[_WGCWorker] = []
        with self._lock:
            if clamped == self._interval_ms:
                return
            self._interval_ms = clamped
            old_sessions = list(self._sessions.values())
            self._sessions.clear()
        for s in old_sessions:
            s.stop()

    def sync_clients(self, hwnds: List[int]) -> None:
        """Called ONLY from the engine thread (single owner of session lifecycle)."""
        target = set(hwnds)
        to_stop: List[_WGCWorker] = []
        to_start: List[int] = []
        now = time.time()

        with self._lock:
            removed = self._desired_hwnds - target
            for h in removed:
                self._slots.pop(h, None)
                self._preview_cache.pop(h, None)
                self._blind_restarted.discard(h)
                self._errors.pop(h, None)
                s = self._sessions.pop(h, None)
                if s is not None:
                    to_stop.append(s)

            self._desired_hwnds = target

            for h in target:
                if not is_window_valid(h) or is_window_minimized(h):
                    s = self._sessions.pop(h, None)
                    if s is not None:
                        to_stop.append(s)
                    continue
                if h not in self._sessions:
                    to_start.append(h)
                else:
                    slot = self._slots.get(h)
                    # If no frame for >5s on a non-minimized client, restart capture once
                    if slot is not None and (now - slot.ts) > 5.0 and h not in self._blind_restarted:
                        self._blind_restarted.add(h)
                        s = self._sessions.pop(h, None)
                        if s is not None:
                            to_stop.append(s)
                        to_start.append(h)

        # Stop all removed/restarting sessions strictly OUTSIDE lock
        for s in to_stop:
            s.stop()

        for h in to_start:
            self._start_one(h)

        # Prune frozen snip frames older than 10 minutes
        self._prune_frozen(now)

    def _start_one(self, hwnd: int) -> None:
        with self._lock:
            if hwnd not in self._desired_hwnds or hwnd in self._sessions:
                return
            interval = self._interval_ms

        worker = _WGCWorker(hwnd, interval, self._on_frame, self._on_closed)
        ok = worker.start()
        discard = False
        with self._lock:
            if ok and hwnd in self._desired_hwnds and hwnd not in self._sessions:
                self._sessions[hwnd] = worker
                self._errors.pop(hwnd, None)
            else:
                discard = True
                if not ok:
                    self._errors[hwnd] = worker.error or "WGC init failed"
        if discard:
            worker.stop()

    def _on_frame(self, hwnd: int, bgra: np.ndarray) -> None:
        now = time.time()
        with self._lock:
            if hwnd not in self._desired_hwnds:
                return
            self._seq_counter += 1
            self._slots[hwnd] = FrameSlot(bgra=bgra, ts=now, seq=self._seq_counter)
            self._blind_restarted.discard(hwnd)

    def _on_closed(self, hwnd: int) -> None:
        with self._lock:
            self._sessions.pop(hwnd, None)

    def get_latest_slot(self, hwnd: int) -> Optional[FrameSlot]:
        with self._lock:
            return self._slots.get(hwnd)

    def get_all_latest_frames(self) -> Dict[int, np.ndarray]:
        with self._lock:
            return {h: sl.bgra for h, sl in self._slots.items()}

    def get_capture_status(self, hwnd: int, now: float) -> Tuple[str, int, str]:
        """Returns (status: 'ok'|'waiting'|'blind'|'minimized'|'error', frame_seq, error_msg)."""
        if is_window_minimized(hwnd):
            return ("minimized", 0, "Client is minimized")
        with self._lock:
            slot = self._slots.get(hwnd)
            err = self._errors.get(hwnd, "")
        if err and slot is None:
            return ("error", 0, err)
        if slot is None:
            return ("waiting", 0, "")
        if (now - slot.ts) > 5.0:
            return ("blind", slot.seq, "No frames for >5s")
        return ("ok", slot.seq, "")

    def get_preview_jpeg(self, hwnd: int, max_w: int = 480) -> Optional[bytes]:
        with self._lock:
            slot = self._slots.get(hwnd)
            if slot is None:
                return None
            cached = self._preview_cache.get(hwnd)
            if cached is not None and cached[0] == slot.seq:
                return cached[1]
            bgra = slot.bgra
            seq = slot.seq

        try:
            h, w = bgra.shape[:2]
            tw = min(max_w, w)
            th = max(1, int(h * (tw / float(w))))
            small = cv2.resize(bgra[:, :, :3], (tw, th), interpolation=cv2.INTER_AREA)
            ok, enc = cv2.imencode(".jpg", small, [int(cv2.IMWRITE_JPEG_QUALITY), 78])
            if not ok:
                return None
            data = enc.tobytes()
            with self._lock:
                self._preview_cache[hwnd] = (seq, data)
            return data
        except Exception:
            return None

    def freeze_frame(self, hwnd: int) -> Optional[Tuple[str, int, int]]:
        """Freeze the latest full-res WGC frame for in-dashboard snipping. Returns (frame_id, w, h)."""
        slot = self.get_latest_slot(hwnd)
        if slot is None or slot.bgra.size == 0:
            return None
        fid = uuid.uuid4().hex[:12]
        bgra = slot.bgra.copy()
        h, w = bgra.shape[:2]
        with self._lock:
            self._frozen_frames[fid] = (time.time(), hwnd, bgra)
        return (fid, w, h)

    def get_frozen_frame(self, frame_id: str) -> Optional[Tuple[int, np.ndarray]]:
        with self._lock:
            entry = self._frozen_frames.get(frame_id)
            if entry is None:
                return None
            return (entry[1], entry[2])

    def _prune_frozen(self, now: float) -> None:
        with self._lock:
            expired = [fid for fid, (ts, _h, _b) in self._frozen_frames.items() if (now - ts) > 600.0]
            for fid in expired:
                self._frozen_frames.pop(fid, None)

    def stop_all(self) -> None:
        with self._lock:
            sessions = list(self._sessions.values())
            self._sessions.clear()
            self._desired_hwnds.clear()
        for s in sessions:
            s.stop()
