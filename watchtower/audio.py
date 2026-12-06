"""Per-PID WASAPI onset audio detector (adaptive floor, 2s-only session refresh)."""

from __future__ import annotations

import threading
import time
from typing import Callable, Dict, Optional


class OnsetAudioWatcher:
    """Monitors per-process WASAPI audio peaks and triggers on sharp onset spikes over an adaptive floor."""

    def __init__(
        self,
        on_onset: Callable[[int, float], None],  # (hwnd, peak_0_to_1)
    ) -> None:
        self._on_onset = on_onset
        self._lock = threading.Lock()
        self._enabled = True
        self._threshold = 0.015
        self._pid_to_hwnd: Dict[int, int] = {}
        self._peaks: Dict[int, float] = {}
        self._floors: Dict[int, float] = {}
        self._above: Dict[int, bool] = {}
        self._running = False
        self._thread: Optional[threading.Thread] = None
        self.last_error = ""

    def configure(self, enabled: bool, threshold: float) -> None:
        with self._lock:
            self._enabled = bool(enabled)
            self._threshold = max(0.002, min(0.95, float(threshold)))

    def set_pid_map(self, pid_to_hwnd: Dict[int, int]) -> None:
        with self._lock:
            self._pid_to_hwnd = dict(pid_to_hwnd)
            for pid in list(self._peaks.keys()):
                if pid not in self._pid_to_hwnd:
                    self._peaks.pop(pid, None)
                    self._floors.pop(pid, None)
                    self._above.pop(pid, None)

    def get_peak(self, pid: int) -> float:
        with self._lock:
            return self._peaks.get(pid, 0.0)

    def start(self) -> None:
        with self._lock:
            if self._running:
                return
            self._running = True
            self._thread = threading.Thread(target=self._loop, name="WatchtowerAudio", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        with self._lock:
            self._running = False

    def _loop(self) -> None:
        try:
            import comtypes
            from pycaw.pycaw import AudioUtilities, IAudioMeterInformation

            comtypes.CoInitialize()
        except Exception as exc:
            self.last_error = f"WASAPI init failed: {exc}"
            return

        meters: Dict[int, list] = {}
        last_refresh = 0.0

        try:
            while True:
                with self._lock:
                    if not self._running:
                        break
                    enabled = self._enabled
                    thresh = self._threshold
                    pid_map = dict(self._pid_to_hwnd)

                if not enabled or not pid_map:
                    time.sleep(0.25)
                    continue

                now = time.time()
                # Strictly refresh audio sessions at most once every 2.0s (fixes 100ms CPU storm!)
                if (now - last_refresh) >= 2.0:
                    new_meters: Dict[int, list] = {}
                    try:
                        for s in AudioUtilities.GetAllSessions():
                            proc = s.Process
                            if proc is None or proc.pid not in pid_map:
                                continue
                            try:
                                m = s._ctl.QueryInterface(IAudioMeterInformation)
                                new_meters.setdefault(proc.pid, []).append(m)
                            except Exception:
                                pass
                        meters = new_meters
                        self.last_error = ""
                    except Exception as exc:
                        self.last_error = str(exc)
                    last_refresh = now

                for pid, hwnd in pid_map.items():
                    peak = 0.0
                    for m in meters.get(pid, []):
                        try:
                            v = float(m.GetPeakValue())
                            if v > peak:
                                peak = v
                        except Exception:
                            pass

                    with self._lock:
                        self._peaks[pid] = peak
                        floor = self._floors.get(pid, 0.0)
                        was_above = self._above.get(pid, False)
                        # Effective onset trigger rises above steady background music floor
                        eff_thresh = max(thresh, floor * 2.2 + 0.012)
                        is_above = peak >= eff_thresh
                        self._above[pid] = is_above
                        # Update adaptive floor slowly when not in a spike
                        if not is_above:
                            self._floors[pid] = floor * 0.92 + peak * 0.08

                    if is_above and not was_above:
                        try:
                            self._on_onset(hwnd, peak)
                        except Exception:
                            pass

                time.sleep(0.10)
        finally:
            try:
                import comtypes

                comtypes.CoUninitialize()
            except Exception:
                pass
