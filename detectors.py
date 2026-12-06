"""Visual (WGC / PrintWindow) and Audio (WASAPI) per-client detectors for RS3."""

from __future__ import annotations

import os
import threading
import time
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Set, Tuple

import cv2
import numpy as np

from win_api import capture_window_printwindow, is_window_minimized, is_window_valid


@dataclass
class VisualSettings:
    enabled: bool = True
    seren_enabled: bool = True
    inv_full_enabled: bool = True
    progress_enabled: bool = True
    progress_alert_pct: int = 100  # 100 = alert when bar finishes/closes; <100 = early warning %
    arch_popup_enabled: bool = True
    engine: str = "wgc"  # "wgc" or "printwindow"
    mode: str = "both"  # "both", "tint", "solid"
    target_rgb: Tuple[int, int, int] = (255, 0, 255)  # Magenta default
    tolerance: int = 45  # RGB channel tolerance for solid/popup match
    threshold_pct: float = 15.0  # Trigger threshold (0..100)
    interval_ms: int = 200
    preview_enabled: bool = False


@dataclass
class AudioSettings:
    enabled: bool = True
    threshold: float = 0.015  # 0.001 .. 1.0
    poll_ms: int = 100


@dataclass
class ClientMetrics:
    visual_score: float = 0.0
    solid_pct: float = 0.0
    tint_pct: float = 0.0
    audio_peak: float = 0.0
    crafting_active: bool = False
    crafting_pct: float = 0.0
    capture_ok: bool = False
    capture_error: str = ""
    last_frame_ts: float = 0.0
    thumbnail_rgb: Optional[np.ndarray] = None
    baseline_rgb: Optional[np.ndarray] = None


def analyze_frame_bgra(
    bgra: np.ndarray,
    settings: VisualSettings,
    baseline_rgb: Optional[np.ndarray],
) -> Tuple[float, float, float, Optional[np.ndarray], bool]:
    """
    Fast stride-sampled color & semi-transparent screen-flash analysis.
    Returns: (combined_score, solid_pct, tint_pct, updated_baseline_rgb, is_nonblack)
    """
    if bgra is None or bgra.size == 0 or bgra.ndim != 3 or bgra.shape[2] < 3:
        return (0.0, 0.0, 0.0, baseline_rgb, False)

    h, w = bgra.shape[:2]
    if h < 16 or w < 16:
        return (0.0, 0.0, 0.0, baseline_rgb, False)

    # Stride sample ~100x60 grid for <0.2ms analysis
    step_y = max(1, h // 64)
    step_x = max(1, w // 96)
    sample_bgr = bgra[::step_y, ::step_x, :3]
    # Convert to RGB int16 for fast arithmetic
    sample_rgb = sample_bgr[:, :, ::-1].astype(np.int16, copy=False)

    # Check if frame is completely black (e.g., failed PrintWindow on OpenGL)
    max_val = int(sample_rgb.max())
    if max_val == 0:
        return (0.0, 0.0, 0.0, baseline_rgb, False)

    tr, tg, tb = settings.target_rgb
    tol = int(settings.tolerance)

    # 1) Direct solid / pop-up pixel match
    diff_r = np.abs(sample_rgb[:, :, 0] - tr)
    diff_g = np.abs(sample_rgb[:, :, 1] - tg)
    diff_b = np.abs(sample_rgb[:, :, 2] - tb)
    matched = (diff_r <= tol) & (diff_g <= tol) & (diff_b <= tol)
    solid_pct = float(matched.mean() * 100.0)

    # 2) Semi-transparent screen flash (whole-frame tint shift toward target RGB)
    mean_rgb = sample_rgb.reshape(-1, 3).mean(axis=0).astype(np.float32)
    tint_pct = 0.0
    target_vec = np.array([tr, tg, tb], dtype=np.float32)

    if baseline_rgb is None:
        new_baseline = mean_rgb.copy()
    else:
        expected = target_vec - baseline_rgb
        exp_norm_sq = float(np.dot(expected, expected))
        delta = mean_rgb - baseline_rgb
        delta_norm = float(np.linalg.norm(delta))

        target_chroma_span = float(max(tr, tg, tb) - min(tr, tg, tb))

        if exp_norm_sq > 400.0 and delta_norm > 8.0:
            exp_norm = float(np.sqrt(exp_norm_sq))
            dot_rgb = float(np.dot(delta, expected))
            cos_rgb = dot_rgb / (delta_norm * exp_norm)

            if target_chroma_span >= 30.0:
                # Chromatic target color (Magenta, Red, Green, Cyan, Yellow, etc.):
                # Project in zero-mean chroma space so pure brightness/snow changes score 0%
                t_c = target_vec - target_vec.mean()
                b_c = baseline_rgb - baseline_rgb.mean()
                m_c = mean_rgb - mean_rgb.mean()
                exp_c = t_c - b_c
                del_c = m_c - b_c
                exp_c_sq = float(np.dot(exp_c, exp_c))
                del_c_norm = float(np.linalg.norm(del_c))
                if exp_c_sq > 150.0 and del_c_norm > 5.0:
                    cos_c = float(np.dot(del_c, exp_c)) / (del_c_norm * float(np.sqrt(exp_c_sq)))
                    if cos_c > 0.85 and cos_rgb > 0.80 and dot_rgb > 0.0:
                        alpha_c = max(0.0, min(1.0, float(np.dot(del_c, exp_c)) / exp_c_sq))
                        alpha_rgb = max(0.0, min(1.0, dot_rgb / exp_norm_sq))
                        tint_pct = min(alpha_c, alpha_rgb) * 100.0
            else:
                # Achromatic target color (e.g., pure White flash): require tight uniform RGB shift
                if cos_rgb > 0.94 and dot_rgb > 0.0:
                    alpha_rgb = max(0.0, min(1.0, dot_rgb / exp_norm_sq))
                    tint_pct = alpha_rgb * 100.0

        # Slowly adapt baseline ONLY when no flash is occurring
        if tint_pct < 10.0 and solid_pct < 5.0:
            new_baseline = baseline_rgb * 0.90 + mean_rgb * 0.10
        else:
            new_baseline = baseline_rgb

    if settings.mode == "solid":
        score = solid_pct
    elif settings.mode == "tint":
        score = tint_pct
    else:
        score = max(solid_pct, tint_pct)

    return (score, solid_pct, tint_pct, new_baseline, True)


class _WGCClientSession:
    """Manages a single Windows Graphics Capture session bound to one HWND."""

    def __init__(
        self,
        hwnd: int,
        interval_ms: int,
        on_frame: Callable[[int, np.ndarray], None],
        on_closed: Callable[[int], None],
    ) -> None:
        self.hwnd = hwnd
        self.interval_ms = max(50, int(interval_ms))
        self.on_frame = on_frame
        self.on_closed = on_closed
        self._control = None
        self._stopped = False
        self.error: str = ""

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
                    self.on_frame(self.hwnd, frame.frame_buffer)
                except Exception:
                    pass

            @cap.event
            def on_closed():
                self._stopped = True
                try:
                    self.on_closed(self.hwnd)
                except Exception:
                    pass

            self._control = cap.start_free_threaded()
            return True
        except Exception as exc:
            self.error = str(exc)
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


@dataclass
class _ChatLineState:
    seeded: bool = False
    known_stamps: List[np.ndarray] = field(default_factory=list)
    last_count: int = 0
    last_max_y: int = -1
    last_alert_ts: float = 0.0
    last_check_ts: float = 0.0


class ChatTemplateDetector:
    """Detects new specific chat messages per client via crisp channel-extracted template matching."""

    def __init__(
        self,
        template_filename: str,
        channel_mode: str = "cyan",  # "cyan" or "white"
        match_thresh: float = 0.78,
        min_check_interval: float = 0.0,
    ) -> None:
        template_path = os.path.join(
            os.path.dirname(os.path.abspath(__file__)), template_filename
        )
        self.channel_mode = channel_mode
        self.match_thresh = float(match_thresh)
        self.min_check_interval = float(min_check_interval)
        self._tmpl: Optional[np.ndarray] = None
        if os.path.isfile(template_path):
            t = cv2.imread(template_path, cv2.IMREAD_GRAYSCALE)
            if t is not None and t.size > 0:
                self._tmpl = t
        self._states: Dict[int, _ChatLineState] = {}

    @property
    def ready(self) -> bool:
        return self._tmpl is not None

    def reset_client(self, hwnd: int) -> None:
        self._states.pop(hwnd, None)

    def _extract_stamp(self, bgra: np.ndarray, mx: int, my: int, th: int) -> Optional[np.ndarray]:
        h, w = bgra.shape[:2]
        x1 = max(0, mx - 58)
        x2 = max(0, mx - 1)
        y1 = max(0, my)
        y2 = min(h, my + th)
        if x2 - x1 < 8 or y2 - y1 < 8:
            return None
        patch_bgr = bgra[y1:y2, x1:x2, :3]
        gray = patch_bgr.max(axis=2).astype(np.float32)
        bg_med = float(np.median(gray))
        norm = np.clip(gray - bg_med, 0.0, 255.0)
        if float(norm.std()) < 10.0 or float(norm.max()) < 45.0:
            return None
        return norm

    @staticmethod
    def _stamp_matches_known(stamp: np.ndarray, known_list: List[np.ndarray]) -> bool:
        sh, sw = stamp.shape
        for k in known_list:
            kh, kw = k.shape
            mh, mw = min(sh, kh), min(sw, kw)
            if mh < 6 or mw < 6:
                continue
            a = stamp[:mh, sw - mw : sw]
            b = k[:mh, kw - mw : kw]
            if float(a.std()) < 1e-3 or float(b.std()) < 1e-3:
                continue
            corr = float(cv2.matchTemplate(a, b, cv2.TM_CCOEFF_NORMED)[0, 0])
            if corr >= 0.88:
                return True
        return False

    def _extract_channel(self, bgr: np.ndarray) -> np.ndarray:
        b = bgr[:, :, 0].astype(np.int16)
        g = bgr[:, :, 1].astype(np.int16)
        r = bgr[:, :, 2].astype(np.int16)
        if self.channel_mode == "cyan":
            return np.clip(np.minimum(g, b) - r, 0, 255).astype(np.uint8)
        mn = np.minimum(np.minimum(r, g), b)
        mx = np.maximum(np.maximum(r, g), b)
        return np.clip(mn - (mx - mn), 0, 255).astype(np.uint8)

    def check_frame(self, hwnd: int, bgra: np.ndarray) -> Tuple[bool, float]:
        """Returns (new_line_detected, best_match_score)."""
        if self._tmpl is None or bgra is None or bgra.size == 0:
            return (False, 0.0)
        h, w = bgra.shape[:2]
        th, tw = self._tmpl.shape
        if h < th + 2 or w < tw + 2:
            return (False, 0.0)

        state = self._states.setdefault(hwnd, _ChatLineState())
        now = time.time()
        if self.min_check_interval > 0.0 and state.seeded and (now - state.last_check_ts) < self.min_check_interval:
            return (False, 0.0)
        state.last_check_ts = now

        if self.channel_mode == "cyan":
            # Fast 2x pre-filter for cyan text
            sub = bgra[::2, ::2, :3]
            sb = sub[:, :, 0].astype(np.int16)
            sg = sub[:, :, 1].astype(np.int16)
            sr = sub[:, :, 2].astype(np.int16)
            sub_cyan = np.minimum(sg, sb) - sr
            ys, xs = np.where(sub_cyan > 95)
            if ys.size < 35:
                state.seeded = True
                state.last_count = 0
                state.last_max_y = -1
                return (False, 0.0)
            y1 = max(0, int(ys.min()) * 2 - 20)
            y2 = min(h, int(ys.max()) * 2 + 24)
            x1 = max(0, int(xs.min()) * 2 - 20)
            x2 = min(w, int(xs.max()) * 2 + 24)
            if y2 - y1 < th or x2 - x1 < tw:
                state.seeded = True
                return (False, 0.0)
            chan_roi = self._extract_channel(bgra[y1:y2, x1:x2, :3])
        else:
            # White text: scan full frame (throttled via min_check_interval)
            y1, x1 = 0, 0
            chan_roi = self._extract_channel(bgra[:, :, :3])

        res = cv2.matchTemplate(chan_roi, self._tmpl, cv2.TM_CCOEFF_NORMED)
        best_score = float(res.max())
        if best_score < self.match_thresh:
            state.seeded = True
            state.last_count = 0
            state.last_max_y = -1
            return (False, best_score)

        # Collect distinct chat line matches (vertical NMS >= 12px)
        my_arr, mx_arr = np.where(res >= self.match_thresh)
        candidates = sorted(
            [(float(res[yy, xx]), int(xx) + x1, int(yy) + y1) for yy, xx in zip(my_arr, mx_arr)],
            reverse=True,
        )
        matches: List[Tuple[int, int, float]] = []
        for sc, fx, fy in candidates:
            if all(abs(fy - ey) >= 12 for _ex, ey, _esc in matches):
                matches.append((fx, fy, sc))
        matches.sort(key=lambda m: m[1])  # top -> bottom

        new_detected = False
        stamps_used = False
        for fx, fy, _sc in matches:
            stamp = self._extract_stamp(bgra, fx, fy, th)
            if stamp is not None:
                stamps_used = True
                if not self._stamp_matches_known(stamp, state.known_stamps):
                    state.known_stamps.append(stamp)
                    if len(state.known_stamps) > 12:
                        state.known_stamps = state.known_stamps[-12:]
                    if state.seeded:
                        new_detected = True

        max_y = matches[-1][1]
        if not stamps_used and state.seeded:
            if (
                len(matches) > state.last_count
                or (state.last_max_y >= 0 and max_y > state.last_max_y + 8)
                or state.last_count == 0
            ):
                new_detected = True

        state.seeded = True
        state.last_count = len(matches)
        state.last_max_y = max_y

        if new_detected:
            if now - state.last_alert_ts >= 1.5:
                state.last_alert_ts = now
                return (True, best_score)
        return (False, best_score)


class SerenSpiritDetector(ChatTemplateDetector):
    """Detects 'A Seren spirit appears, interested in your actions.' chat lines."""

    def __init__(self, match_thresh: float = 0.78) -> None:
        super().__init__(
            template_filename="seren_template.png",
            channel_mode="cyan",
            match_thresh=match_thresh,
            min_check_interval=0.0,
        )


class InventoryFullDetector(ChatTemplateDetector):
    """Detects 'You don't have enough inventory space to do that.' chat lines."""

    def __init__(self, match_thresh: float = 0.80) -> None:
        super().__init__(
            template_filename="inv_full_template.png",
            channel_mode="white",
            match_thresh=match_thresh,
            min_check_interval=0.55,
        )


@dataclass
class _ProgressClientState:
    active: bool = False
    pos: Optional[Tuple[int, int]] = None  # locked (cx, cy) of CANCEL button
    started_ts: float = 0.0
    progress_pct: float = 0.0
    missing_streak: int = 0
    early_alerted: bool = False
    last_search_ts: float = 0.0


class ProgressBarDetector:
    """
    Auto-locates RS3's Make-X skilling progress window ANYWHERE on each client independently,
    tracks its live green fill percentage, and triggers when crafting finishes (or hits early %).
    """

    def __init__(self, match_thresh: float = 0.78) -> None:
        tmpl_path = os.path.join(
            os.path.dirname(os.path.abspath(__file__)), "makex_cancel_template.png"
        )
        self.match_thresh = float(match_thresh)
        self._tmpl: Optional[np.ndarray] = None
        self._tmpl_half: Optional[np.ndarray] = None
        if os.path.isfile(tmpl_path):
            t = cv2.imread(tmpl_path, cv2.IMREAD_GRAYSCALE)
            if t is not None and t.size > 0:
                self._tmpl = t
                self._tmpl_half = cv2.resize(
                    t, (max(8, t.shape[1] // 2), max(6, t.shape[0] // 2)), interpolation=cv2.INTER_AREA
                )
        self._states: Dict[int, _ProgressClientState] = {}

    @property
    def ready(self) -> bool:
        return self._tmpl is not None and self._tmpl_half is not None

    def reset_client(self, hwnd: int) -> None:
        self._states.pop(hwnd, None)

    def _verify_bar_frame(self, bgra: np.ndarray, cx: int, cy: int) -> bool:
        """Confirm the silver metallic Make-X progress bar frame sits 33px above CANCEL."""
        h, w = bgra.shape[:2]
        y1, y2 = cy - 34, cy - 29
        x1, x2 = cx - 96, cx + 210
        if y1 < 0 or x1 < 0 or y2 > h or x2 > w:
            return False
        strip = bgra[y1:y2, x1:x2, :3]
        b = strip[:, :, 0].astype(np.int16)
        g = strip[:, :, 1].astype(np.int16)
        r = strip[:, :, 2].astype(np.int16)
        sat = np.maximum(np.maximum(r, g), b) - np.minimum(np.minimum(r, g), b)
        lum = (r + g + b) // 3
        metal_ratio = float(((lum > 68) & (sat < 32)).any(axis=0).mean())
        return metal_ratio >= 0.70

    def _measure_green_pct(self, bgra: np.ndarray, cx: int, cy: int) -> float:
        """Measure live green fill percentage (0..100%) inside the 306px bar above CANCEL."""
        h, w = bgra.shape[:2]
        y1, y2 = cy - 28, cy - 14
        x1, x2 = cx - 96, cx + 210
        if y1 < 0 or x1 < 0 or y2 > h or x2 > w:
            return 0.0
        interior = bgra[y1:y2, x1:x2, :3]
        b = interior[:, :, 0].astype(np.int16)
        g = interior[:, :, 1].astype(np.int16)
        r = interior[:, :, 2].astype(np.int16)
        green = (g > r + 12) & (g > b + 12) & (g > 65)
        col_green = green.sum(axis=0) >= 4
        g_cols = np.where(col_green)[0]
        if g_cols.size == 0:
            return 0.0
        return max(0.0, min(100.0, float(g_cols[-1] + 1) / float(interior.shape[1]) * 100.0))

    def _check_at_locked_pos(self, bgra: np.ndarray, cx: int, cy: int) -> Optional[Tuple[int, int]]:
        """Ultra-fast (~0.2ms) verification around the locked CANCEL coordinates."""
        if self._tmpl is None:
            return None
        h, w = bgra.shape[:2]
        th, tw = self._tmpl.shape
        pad = 12
        x1 = max(0, cx - pad)
        y1 = max(0, cy - pad)
        x2 = min(w, cx + tw + pad)
        y2 = min(h, cy + th + pad)
        if x2 - x1 < tw or y2 - y1 < th:
            return None
        roi_gray = cv2.cvtColor(bgra[y1:y2, x1:x2, :3], cv2.COLOR_BGR2GRAY)
        res = cv2.matchTemplate(roi_gray, self._tmpl, cv2.TM_CCOEFF_NORMED)
        best = float(res.max())
        if best < self.match_thresh:
            return None
        my, mx = np.unravel_index(int(np.argmax(res)), res.shape)
        fx, fy = int(mx) + x1, int(my) + y1
        if self._verify_bar_frame(bgra, fx, fy):
            return (fx, fy)
        return None

    def _search_full_frame(self, bgra: np.ndarray) -> Optional[Tuple[int, int]]:
        """Fast (~3.5ms) 0.5x coarse search + 1.0x fine verification anywhere on screen."""
        if self._tmpl is None or self._tmpl_half is None:
            return None
        h, w = bgra.shape[:2]
        th, tw = self._tmpl.shape
        if h < th + 50 or w < tw + 220:
            return None

        half_bgr = bgra[::2, ::2, :3]
        half_gray = cv2.cvtColor(half_bgr, cv2.COLOR_BGR2GRAY)
        if half_gray.shape[0] < self._tmpl_half.shape[0] or half_gray.shape[1] < self._tmpl_half.shape[1]:
            return None

        res = cv2.matchTemplate(half_gray, self._tmpl_half, cv2.TM_CCOEFF_NORMED)
        # Check top few peaks in case another CANCEL button exists elsewhere on screen
        for _ in range(4):
            best = float(res.max())
            if best < (self.match_thresh - 0.08):
                break
            hy, hx = np.unravel_index(int(np.argmax(res)), res.shape)
            cand_x, cand_y = int(hx) * 2, int(hy) * 2
            verified = self._check_at_locked_pos(bgra, cand_x, cand_y)
            if verified is not None:
                return verified
            # Mask out this false peak and keep looking
            y0 = max(0, int(hy) - 10)
            y1 = min(res.shape[0], int(hy) + 11)
            x0 = max(0, int(hx) - 25)
            x1 = min(res.shape[1], int(hx) + 26)
            res[y0:y1, x0:x1] = 0.0
        return None

    def check_frame(
        self, hwnd: int, bgra: np.ndarray, alert_at_pct: int = 100
    ) -> Tuple[Optional[str], bool, float]:
        """
        Returns: (alert_reason_or_None, is_crafting_active, current_progress_pct)
        """
        if not self.ready or bgra is None or bgra.size == 0:
            return (None, False, 0.0)

        state = self._states.setdefault(hwnd, _ProgressClientState())
        now = time.time()

        if state.active and state.pos is not None:
            # 1) Ultra-fast check at locked position
            found_pos = self._check_at_locked_pos(bgra, state.pos[0], state.pos[1])
            if found_pos is None:
                # Could the user have dragged the progress bar to a new location?
                found_pos = self._search_full_frame(bgra)

            if found_pos is not None:
                state.pos = found_pos
                state.missing_streak = 0
                pct = self._measure_green_pct(bgra, found_pos[0], found_pos[1])
                state.progress_pct = pct

                if alert_at_pct < 100 and not state.early_alerted and pct >= float(alert_at_pct):
                    if (now - state.started_ts) >= 1.2:
                        state.early_alerted = True
                        return (f"Crafting Almost Done! ({pct:.0f}%)", True, pct)
                return (None, True, pct)
            else:
                state.missing_streak += 1
                if state.missing_streak >= 2:
                    was_long_enough = (now - state.started_ts) >= 1.2
                    already_early = state.early_alerted
                    state.active = False
                    state.pos = None
                    state.missing_streak = 0
                    state.progress_pct = 0.0
                    state.early_alerted = False
                    if was_long_enough and not already_early:
                        return ("Crafting Done!", False, 0.0)
                return (None, state.active, state.progress_pct)
        else:
            # Idle: search full frame at throttled interval (~0.55s)
            if (now - state.last_search_ts) < 0.55:
                return (None, False, 0.0)
            state.last_search_ts = now
            found_pos = self._search_full_frame(bgra)
            if found_pos is not None:
                state.active = True
                state.pos = found_pos
                state.started_ts = now
                state.missing_streak = 0
                state.early_alerted = False
                pct = self._measure_green_pct(bgra, found_pos[0], found_pos[1])
                state.progress_pct = pct
                return (None, True, pct)
            return (None, False, 0.0)


@dataclass
class _ArchPopupState:
    seeded: bool = False
    present: bool = False
    missing_streak: int = 0
    last_check_ts: float = 0.0
    last_alert_ts: float = 0.0


class ArchaeologyPopupDetector:
    """
    Auto-locates the RS3 Archaeology 'You find: <artefact> (damaged)!' discovery banner
    anywhere on screen on each client independently.
    Uses grayscale [ > ] + 'You find:' + structural contrast so it works regardless of
    normal beige parchment OR any colored screen-flash tint.
    """

    def __init__(self, match_thresh: float = 0.78) -> None:
        base_dir = os.path.dirname(os.path.abspath(__file__))
        btn_path = os.path.join(base_dir, "arch_continue_template.png")
        yf_path = os.path.join(base_dir, "arch_youfind_template.png")
        self.match_thresh = float(match_thresh)
        self._tmpl: Optional[np.ndarray] = None
        self._tmpl_half: Optional[np.ndarray] = None
        self._tmpl_yf: Optional[np.ndarray] = None
        if os.path.isfile(btn_path):
            t = cv2.imread(btn_path, cv2.IMREAD_GRAYSCALE)
            if t is not None and t.size > 0:
                self._tmpl = t
                self._tmpl_half = cv2.resize(
                    t, (max(8, t.shape[1] // 2), max(6, t.shape[0] // 2)), interpolation=cv2.INTER_AREA
                )
        if os.path.isfile(yf_path):
            ty = cv2.imread(yf_path, cv2.IMREAD_GRAYSCALE)
            if ty is not None and ty.size > 0:
                self._tmpl_yf = ty
        self._states: Dict[int, _ArchPopupState] = {}

    @property
    def ready(self) -> bool:
        return self._tmpl is not None and self._tmpl_half is not None

    def reset_client(self, hwnd: int) -> None:
        self._states.pop(hwnd, None)

    def _verify_banner(self, gray: np.ndarray, cx: int, cy: int) -> bool:
        """Verify bright parchment body + dark top bar + 'You find:' text above [ > ] button."""
        h, w = gray.shape[:2]
        x1, x2 = cx - 60, cx + 140
        by1, by2 = cy - 25, cy - 8
        hy1, hy2 = cy - 108, cy - 92
        if x1 < 0 or hy1 < 0 or x2 > w or by2 > h:
            return False

        body = gray[by1:by2, x1:x2]
        hdr = gray[hy1:hy2, x1:x2]
        body_med = float(np.median(body))
        body_std = float(np.std(body))
        hdr_med = float(np.median(hdr))
        if not (body_med > 110.0 and body_std < 26.0 and hdr_med < 95.0 and (body_med - hdr_med) > 55.0):
            return False

        # Verify 'You find:' text anywhere in the dialogue text band above the button
        if self._tmpl_yf is not None:
            ty1 = max(0, cy - 80)
            ty2 = max(ty1 + 1, cy - 25)
            tx1 = max(0, cx - 150)
            tx2 = min(w, cx + 160)
            if (ty2 - ty1) >= self._tmpl_yf.shape[0] and (tx2 - tx1) >= self._tmpl_yf.shape[1]:
                r_yf = cv2.matchTemplate(gray[ty1:ty2, tx1:tx2], self._tmpl_yf, cv2.TM_CCOEFF_NORMED)
                if float(r_yf.max()) < 0.72:
                    return False
        return True

    def _detect_popup(self, bgra: np.ndarray) -> bool:
        if self._tmpl is None or self._tmpl_half is None:
            return False
        h, w = bgra.shape[:2]
        th, tw = self._tmpl.shape[:2]
        if h < 140 or w < 240:
            return False

        half_gray = cv2.cvtColor(bgra[::2, ::2, :3], cv2.COLOR_BGR2GRAY)
        if half_gray.shape[0] < self._tmpl_half.shape[0] or half_gray.shape[1] < self._tmpl_half.shape[1]:
            return False

        res = cv2.matchTemplate(half_gray, self._tmpl_half, cv2.TM_CCOEFF_NORMED)
        full_gray: Optional[np.ndarray] = None
        for _ in range(4):
            best = float(res.max())
            if best < (self.match_thresh - 0.12):
                break
            hy, hx = np.unravel_index(int(np.argmax(res)), res.shape)
            cand_x, cand_y = int(hx) * 2, int(hy) * 2

            if full_gray is None:
                full_gray = cv2.cvtColor(bgra[:, :, :3], cv2.COLOR_BGR2GRAY)

            pad = 10
            rx1 = max(0, cand_x - pad)
            ry1 = max(0, cand_y - pad)
            rx2 = min(w, cand_x + tw + pad)
            ry2 = min(h, cand_y + th + pad)
            if rx2 - rx1 >= tw and ry2 - ry1 >= th:
                fine = cv2.matchTemplate(full_gray[ry1:ry2, rx1:rx2], self._tmpl, cv2.TM_CCOEFF_NORMED)
                if float(fine.max()) >= self.match_thresh:
                    fy, fx = np.unravel_index(int(np.argmax(fine)), fine.shape)
                    cx, cy = int(fx) + rx1, int(fy) + ry1
                    if self._verify_banner(full_gray, cx, cy):
                        return True

            y0 = max(0, int(hy) - 10)
            y1 = min(res.shape[0], int(hy) + 11)
            x0 = max(0, int(hx) - 22)
            x1 = min(res.shape[1], int(hx) + 23)
            res[y0:y1, x0:x1] = 0.0
        return False

    def check_frame(self, hwnd: int, bgra: np.ndarray) -> bool:
        """Returns True ONCE when a new Archaeology artefact popup appears."""
        if not self.ready or bgra is None or bgra.size == 0:
            return False
        state = self._states.setdefault(hwnd, _ArchPopupState())
        now = time.time()
        if state.seeded and (now - state.last_check_ts) < 0.50:
            return False
        state.last_check_ts = now

        found = self._detect_popup(bgra)
        if found:
            state.missing_streak = 0
            if not state.present:
                state.present = True
                if state.seeded and (now - state.last_alert_ts) >= 2.0:
                    state.last_alert_ts = now
                    return True
            state.seeded = True
            return False
        else:
            state.seeded = True
            if state.present:
                state.missing_streak += 1
                if state.missing_streak >= 2:
                    state.present = False
                    state.missing_streak = 0
            return False


@dataclass
class CustomSnipRule:
    snip_id: str
    name: str
    image_path: str
    enabled: bool = True
    color_mode: str = "gray"  # "gray" or "color"
    trigger_on: str = "appears"  # "appears" or "disappears"
    threshold: float = 0.82


@dataclass
class _SnipClientState:
    seeded: bool = False
    present: bool = False
    missing_streak: int = 0
    last_alert_ts: float = 0.0


class CustomSnipDetector:
    """Watches every RS3 client for user-snipped templates anywhere on screen."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._rules: List[dict] = []  # {"rule": CustomSnipRule, "tmpl": np.ndarray, "half": Optional[np.ndarray]}
        self._states: Dict[Tuple[int, str], _SnipClientState] = {}
        self._last_check_ts: Dict[int, float] = {}

    def set_rules(self, rules: List[CustomSnipRule]) -> None:
        loaded = []
        valid_ids = set()
        for r in rules:
            if not r.enabled or not os.path.isfile(r.image_path):
                continue
            flag = cv2.IMREAD_COLOR if r.color_mode == "color" else cv2.IMREAD_GRAYSCALE
            t = cv2.imread(r.image_path, flag)
            if t is None or t.size == 0 or t.shape[0] < 6 or t.shape[1] < 6:
                continue
            th, tw = t.shape[:2]
            half = None
            if th >= 20 and tw >= 20:
                half = cv2.resize(t, (tw // 2, th // 2), interpolation=cv2.INTER_AREA)
            loaded.append({"rule": r, "tmpl": t, "half": half})
            valid_ids.add(r.snip_id)

        with self._lock:
            self._rules = loaded
            for key in list(self._states.keys()):
                if key[1] not in valid_ids:
                    self._states.pop(key, None)

    @property
    def has_active_rules(self) -> bool:
        with self._lock:
            return len(self._rules) > 0

    def reset_client(self, hwnd: int) -> None:
        with self._lock:
            self._last_check_ts.pop(hwnd, None)
            for key in list(self._states.keys()):
                if key[0] == hwnd:
                    self._states.pop(key, None)

    @staticmethod
    def _match_one(
        bgr: np.ndarray,
        gray: Optional[np.ndarray],
        half_bgr: np.ndarray,
        half_gray: Optional[np.ndarray],
        entry: dict,
    ) -> Tuple[bool, Optional[np.ndarray], Optional[np.ndarray]]:
        r: CustomSnipRule = entry["rule"]
        tmpl: np.ndarray = entry["tmpl"]
        half_tmpl: Optional[np.ndarray] = entry["half"]
        h, w = bgr.shape[:2]
        th, tw = tmpl.shape[:2]
        if h < th + 2 or w < tw + 2:
            return (False, gray, half_gray)

        use_color = r.color_mode == "color"
        if not use_color:
            if half_gray is None:
                half_gray = cv2.cvtColor(half_bgr, cv2.COLOR_BGR2GRAY)
            if gray is None:
                gray = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)

        # Fast 0.5x coarse -> 1.0x fine search for templates >= 20x20
        if half_tmpl is not None:
            src_half = half_bgr if use_color else half_gray
            if src_half.shape[0] >= half_tmpl.shape[0] and src_half.shape[1] >= half_tmpl.shape[1]:
                res = cv2.matchTemplate(src_half, half_tmpl, cv2.TM_CCOEFF_NORMED)
                best_coarse = float(res.max())
                if best_coarse < (r.threshold - 0.14):
                    return (False, gray, half_gray)
                hy, hx = np.unravel_index(int(np.argmax(res)), res.shape)
                cx, cy = int(hx) * 2, int(hy) * 2
                pad = 12
                rx1 = max(0, cx - pad)
                ry1 = max(0, cy - pad)
                rx2 = min(w, cx + tw + pad)
                ry2 = min(h, cy + th + pad)
                src_full = bgr if use_color else gray
                if rx2 - rx1 >= tw and ry2 - ry1 >= th:
                    fine = cv2.matchTemplate(src_full[ry1:ry2, rx1:rx2], tmpl, cv2.TM_CCOEFF_NORMED)
                    return (float(fine.max()) >= r.threshold, gray, half_gray)
            return (False, gray, half_gray)

        # Small icon (<20px): direct full-res match
        src_full = bgr if use_color else gray
        res = cv2.matchTemplate(src_full, tmpl, cv2.TM_CCOEFF_NORMED)
        return (float(res.max()) >= r.threshold, gray, half_gray)

    def check_frame(self, hwnd: int, bgra: np.ndarray) -> List[str]:
        """Returns list of triggered custom snip reasons (e.g. 'Custom: Blessing of the Gods')."""
        with self._lock:
            rules = list(self._rules)
            last_ts = self._last_check_ts.get(hwnd, 0.0)
        if not rules or bgra is None or bgra.size == 0:
            return []

        now = time.time()
        if (now - last_ts) < 0.60:
            return []
        with self._lock:
            self._last_check_ts[hwnd] = now

        bgr = bgra[:, :, :3]
        half_bgr = bgr[::2, ::2, :]
        gray = None
        half_gray = None
        triggered: List[str] = []

        for entry in rules:
            r: CustomSnipRule = entry["rule"]
            found, gray, half_gray = self._match_one(bgr, gray, half_bgr, half_gray, entry)
            with self._lock:
                st = self._states.setdefault((hwnd, r.snip_id), _SnipClientState())
                if r.trigger_on == "disappears":
                    if found:
                        st.present = True
                        st.missing_streak = 0
                        st.seeded = True
                    else:
                        if st.present:
                            st.missing_streak += 1
                            if st.missing_streak >= 2:
                                st.present = False
                                st.missing_streak = 0
                                if st.seeded and (now - st.last_alert_ts) >= 2.0:
                                    st.last_alert_ts = now
                                    triggered.append(f"Custom: {r.name}")
                        st.seeded = True
                else:
                    # trigger_on == "appears"
                    if found:
                        st.missing_streak = 0
                        if not st.present:
                            st.present = True
                            if st.seeded and (now - st.last_alert_ts) >= 2.0:
                                st.last_alert_ts = now
                                triggered.append(f"Custom: {r.name}")
                        st.seeded = True
                    else:
                        st.seeded = True
                        if st.present:
                            st.missing_streak += 1
                            if st.missing_streak >= 2:
                                st.present = False
                                st.missing_streak = 0

        return triggered


class VisualFlashWatcher:
    """Watches multiple RS3 HWNDs for flashes, Seren Spirits, Inv Full, Progress Bars, Arch & Custom Snips."""

    def __init__(
        self,
        settings: VisualSettings,
        on_trigger: Callable[[int, str, float], None],
    ) -> None:
        self.settings = settings
        self.on_trigger = on_trigger
        self._lock = threading.Lock()
        self._hwnds: Set[int] = set()
        self._metrics: Dict[int, ClientMetrics] = {}
        self._wgc_sessions: Dict[int, _WGCClientSession] = {}
        self._seren_detector = SerenSpiritDetector()
        self._inv_detector = InventoryFullDetector()
        self._prog_detector = ProgressBarDetector()
        self._arch_detector = ArchaeologyPopupDetector()
        self._snip_detector = CustomSnipDetector()
        self._pw_thread: Optional[threading.Thread] = None
        self._running = False
        self._active_engine = settings.engine
        self._active_interval = settings.interval_ms

    def set_custom_snips(self, rules: List[CustomSnipRule]) -> None:
        was_needed = self._capture_needed(self.settings)
        self._snip_detector.set_rules(rules)
        now_needed = self._capture_needed(self.settings)
        if now_needed != was_needed:
            with self._lock:
                hwnds = list(self._hwnds)
            self.set_clients(hwnds)

    def _capture_needed(self, s: VisualSettings) -> bool:
        return bool(
            s.enabled
            or s.seren_enabled
            or s.inv_full_enabled
            or s.progress_enabled
            or s.arch_popup_enabled
            or self._snip_detector.has_active_rules
        )

    def start(self) -> None:
        with self._lock:
            if self._running:
                return
            self._running = True
            self._pw_thread = threading.Thread(
                target=self._poll_loop, name="RS3PrintWindowLoop", daemon=True
            )
            self._pw_thread.start()

    def stop(self) -> None:
        with self._lock:
            self._running = False
            sessions = list(self._wgc_sessions.values())
            self._wgc_sessions.clear()
        for sess in sessions:
            sess.stop()

    def update_settings(self, new_settings: VisualSettings) -> None:
        need_restart_wgc = False
        with self._lock:
            was_needed = self._capture_needed(self.settings)
            now_needed = self._capture_needed(new_settings)
            if (
                new_settings.engine != self._active_engine
                or new_settings.interval_ms != self._active_interval
                or now_needed != was_needed
            ):
                need_restart_wgc = True
            self.settings = new_settings
            self._active_engine = new_settings.engine
            self._active_interval = new_settings.interval_ms
            if need_restart_wgc:
                old_sessions = list(self._wgc_sessions.values())
                self._wgc_sessions.clear()
            else:
                old_sessions = []

        for sess in old_sessions:
            sess.stop()

        if need_restart_wgc:
            with self._lock:
                hwnds = list(self._hwnds)
            self.set_clients(hwnds)

    def set_clients(self, hwnds: list[int]) -> None:
        target_set = set(hwnds)
        to_stop = []
        to_start = []

        with self._lock:
            removed = self._hwnds - target_set
            for h in removed:
                self._metrics.pop(h, None)
                self._seren_detector.reset_client(h)
                self._inv_detector.reset_client(h)
                self._prog_detector.reset_client(h)
                self._arch_detector.reset_client(h)
                self._snip_detector.reset_client(h)
                sess = self._wgc_sessions.pop(h, None)
                if sess:
                    to_stop.append(sess)

            self._hwnds = target_set
            for h in target_set:
                self._metrics.setdefault(h, ClientMetrics())

            if self._running and self._capture_needed(self.settings) and self.settings.engine == "wgc":
                for h in target_set:
                    if h not in self._wgc_sessions and is_window_valid(h) and not is_window_minimized(h):
                        to_start.append(h)

        for sess in to_stop:
            sess.stop()

        for h in to_start:
            self._start_wgc_for(h)

    def _start_wgc_for(self, hwnd: int) -> None:
        sess = _WGCClientSession(
            hwnd=hwnd,
            interval_ms=self.settings.interval_ms,
            on_frame=self._handle_frame,
            on_closed=self._handle_wgc_closed,
        )
        ok = sess.start()
        should_stop = False
        old_sess = None
        with self._lock:
            if ok and hwnd in self._hwnds and self._running and self._capture_needed(self.settings):
                old_sess = self._wgc_sessions.get(hwnd)
                self._wgc_sessions[hwnd] = sess
                m = self._metrics.setdefault(hwnd, ClientMetrics())
                m.capture_error = ""
            else:
                should_stop = True
                if hwnd in self._metrics and not ok:
                    self._metrics[hwnd].capture_error = sess.error or "WGC init failed"
        # Always stop native capture sessions OUTSIDE self._lock to prevent callback deadlocks
        if old_sess is not None:
            old_sess.stop()
        if should_stop:
            sess.stop()

    def _handle_wgc_closed(self, hwnd: int) -> None:
        with self._lock:
            self._wgc_sessions.pop(hwnd, None)

    def _handle_frame(self, hwnd: int, bgra: np.ndarray) -> None:
        with self._lock:
            if not self._capture_needed(self.settings) or hwnd not in self._hwnds:
                return
            settings = self.settings
            m = self._metrics.setdefault(hwnd, ClientMetrics())
            baseline = m.baseline_rgb

        if settings.enabled:
            score, solid_pct, tint_pct, new_baseline, nonblack = analyze_frame_bgra(
                bgra, settings, baseline
            )
        else:
            score, solid_pct, tint_pct, new_baseline = 0.0, 0.0, 0.0, baseline
            nonblack = bool(bgra is not None and bgra.size > 0 and int(bgra[::32, ::32, :3].max()) > 0)

        seren_triggered = False
        if nonblack and settings.seren_enabled and self._seren_detector.ready:
            try:
                seren_triggered, _seren_score = self._seren_detector.check_frame(hwnd, bgra)
            except Exception:
                seren_triggered = False

        inv_triggered = False
        if nonblack and settings.inv_full_enabled and self._inv_detector.ready:
            try:
                inv_triggered, _inv_score = self._inv_detector.check_frame(hwnd, bgra)
            except Exception:
                inv_triggered = False

        prog_reason: Optional[str] = None
        prog_active = False
        prog_pct = 0.0
        if nonblack and settings.progress_enabled and self._prog_detector.ready:
            try:
                prog_reason, prog_active, prog_pct = self._prog_detector.check_frame(
                    hwnd, bgra, alert_at_pct=settings.progress_alert_pct
                )
            except Exception:
                prog_reason, prog_active, prog_pct = (None, False, 0.0)

        arch_triggered = False
        if nonblack and settings.arch_popup_enabled and self._arch_detector.ready:
            try:
                arch_triggered = self._arch_detector.check_frame(hwnd, bgra)
            except Exception:
                arch_triggered = False

        custom_reasons: List[str] = []
        if nonblack and self._snip_detector.has_active_rules:
            try:
                custom_reasons = self._snip_detector.check_frame(hwnd, bgra)
            except Exception:
                custom_reasons = []

        thumb = None
        if settings.preview_enabled and bgra is not None and bgra.size > 0:
            try:
                small_bgr = cv2.resize(bgra[:, :, :3], (192, 108), interpolation=cv2.INTER_AREA)
                thumb = cv2.cvtColor(small_bgr, cv2.COLOR_BGR2RGB)
            except Exception:
                thumb = None

        flash_triggered = False
        with self._lock:
            m = self._metrics.get(hwnd)
            if m is None:
                return
            m.visual_score = score
            m.solid_pct = solid_pct
            m.tint_pct = tint_pct
            m.crafting_active = prog_active
            m.crafting_pct = prog_pct
            m.baseline_rgb = new_baseline
            m.capture_ok = nonblack
            m.last_frame_ts = time.time()
            if thumb is not None:
                m.thumbnail_rgb = thumb
            elif not settings.preview_enabled:
                m.thumbnail_rgb = None
            if settings.enabled and nonblack and score >= settings.threshold_pct:
                flash_triggered = True

        if seren_triggered:
            self.on_trigger(hwnd, "Seren Spirit!", 100.0)
        if arch_triggered:
            self.on_trigger(hwnd, "Artefact Found!", 100.0)
        for creason in custom_reasons:
            self.on_trigger(hwnd, creason, 100.0)
        if inv_triggered:
            self.on_trigger(hwnd, "Inventory Full!", 100.0)
        if prog_reason:
            self.on_trigger(hwnd, prog_reason, prog_pct)
        if flash_triggered:
            detail = f"Visual {score:.0f}% (tint {tint_pct:.0f}% / solid {solid_pct:.0f}%)"
            self.on_trigger(hwnd, detail, score)

    def _poll_loop(self) -> None:
        """Handles PrintWindow polling OR auto-restarting WGC if a window was restored."""
        while True:
            with self._lock:
                if not self._running:
                    break
                settings = self.settings
                hwnds = list(self._hwnds)
                active_wgc = set(self._wgc_sessions.keys())

            if self._capture_needed(settings):
                if settings.engine == "printwindow":
                    for h in hwnds:
                        if not is_window_valid(h) or is_window_minimized(h):
                            continue
                        frame = capture_window_printwindow(h)
                        if frame is not None:
                            self._handle_frame(h, frame)
                    time.sleep(max(0.08, settings.interval_ms / 1000.0))
                else:
                    # WGC mode: retry starting any window that wasn't running yet (e.g. unminimized)
                    for h in hwnds:
                        if h not in active_wgc and is_window_valid(h) and not is_window_minimized(h):
                            self._start_wgc_for(h)
                    time.sleep(1.0)
            else:
                time.sleep(0.3)

    def get_metrics(self, hwnd: int) -> ClientMetrics:
        with self._lock:
            m = self._metrics.get(hwnd)
            if m is None:
                return ClientMetrics()
            return ClientMetrics(
                visual_score=m.visual_score,
                solid_pct=m.solid_pct,
                tint_pct=m.tint_pct,
                audio_peak=m.audio_peak,
                crafting_active=m.crafting_active,
                crafting_pct=m.crafting_pct,
                capture_ok=m.capture_ok,
                capture_error=m.capture_error,
                last_frame_ts=m.last_frame_ts,
                thumbnail_rgb=m.thumbnail_rgb,
                baseline_rgb=None,
            )


class AudioPeakWatcher:
    """Monitors per-process WASAPI audio peak levels for every rs2client.exe PID."""

    def __init__(
        self,
        settings: AudioSettings,
        on_trigger: Callable[[int, str, float], None],
    ) -> None:
        self.settings = settings
        self.on_trigger = on_trigger
        self._lock = threading.Lock()
        self._pid_to_hwnd: Dict[int, int] = {}
        self._peaks: Dict[int, float] = {}
        self._running = False
        self._thread: Optional[threading.Thread] = None
        self.last_error: str = ""

    def start(self) -> None:
        with self._lock:
            if self._running:
                return
            self._running = True
            self._thread = threading.Thread(
                target=self._run_loop, name="RS3AudioWatcher", daemon=True
            )
            self._thread.start()

    def stop(self) -> None:
        with self._lock:
            self._running = False

    def update_settings(self, new_settings: AudioSettings) -> None:
        with self._lock:
            self.settings = new_settings

    def set_pid_map(self, pid_to_hwnd: Dict[int, int]) -> None:
        with self._lock:
            self._pid_to_hwnd = dict(pid_to_hwnd)
            for pid in list(self._peaks.keys()):
                if pid not in self._pid_to_hwnd:
                    self._peaks.pop(pid, None)

    def get_peak(self, pid: int) -> float:
        with self._lock:
            return self._peaks.get(pid, 0.0)

    def _run_loop(self) -> None:
        try:
            import comtypes
            from pycaw.pycaw import AudioUtilities, IAudioMeterInformation

            comtypes.CoInitialize()
        except Exception as exc:
            self.last_error = f"Audio init failed: {exc}"
            return

        meters: Dict[int, list] = {}
        last_refresh = 0.0

        try:
            while True:
                with self._lock:
                    if not self._running:
                        break
                    settings = self.settings
                    pid_map = dict(self._pid_to_hwnd)

                if not settings.enabled or not pid_map:
                    time.sleep(0.25)
                    continue

                now = time.time()
                if now - last_refresh >= 2.0 or any(pid not in meters for pid in pid_map):
                    new_meters: Dict[int, list] = {}
                    try:
                        sessions = AudioUtilities.GetAllSessions()
                        for s in sessions:
                            proc = s.Process
                            if proc is None:
                                continue
                            pid = proc.pid
                            if pid in pid_map:
                                try:
                                    m = s._ctl.QueryInterface(IAudioMeterInformation)
                                    new_meters.setdefault(pid, []).append(m)
                                except Exception:
                                    pass
                        meters = new_meters
                        self.last_error = ""
                    except Exception as exc:
                        self.last_error = str(exc)
                    last_refresh = now

                for pid, hwnd in pid_map.items():
                    peak_val = 0.0
                    for m in meters.get(pid, []):
                        try:
                            v = float(m.GetPeakValue())
                            if v > peak_val:
                                peak_val = v
                        except Exception:
                            pass
                    with self._lock:
                        self._peaks[pid] = peak_val
                    if peak_val >= settings.threshold:
                        self.on_trigger(hwnd, f"Audio peak {peak_val * 100:.1f}%", peak_val)

                time.sleep(max(0.05, settings.poll_ms / 1000.0))
        finally:
            try:
                comtypes.CoUninitialize()
            except Exception:
                pass
