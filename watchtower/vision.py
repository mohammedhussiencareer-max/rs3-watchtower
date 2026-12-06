"""Shared FrameContext and optimized vision detectors for RS3 Watchtower (<5% CPU across 5 clients)."""

from __future__ import annotations

import os
import threading
import time
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

import cv2
import numpy as np

from watchtower.events import AlertKind, CustomSnipRule
from watchtower.store import ROOT_DIR, SNIPS_DIR, WatchtowerConfig

# Keep OpenCV single-threaded so 5 concurrent clients don't fight RS3 for CPU cores
try:
    cv2.setNumThreads(1)
except Exception:
    pass


class FrameContext:
    """Lazy shared views of one BGRA frame so grayscale & half-res are computed at most once."""

    __slots__ = ("bgra", "h", "w", "_bgr", "_gray", "_half_bgr", "_half_gray", "_sample_rgb")

    def __init__(self, bgra: np.ndarray) -> None:
        self.bgra = bgra
        self.h, self.w = bgra.shape[:2]
        self._bgr: Optional[np.ndarray] = None
        self._gray: Optional[np.ndarray] = None
        self._half_bgr: Optional[np.ndarray] = None
        self._half_gray: Optional[np.ndarray] = None
        self._sample_rgb: Optional[np.ndarray] = None

    @property
    def bgr(self) -> np.ndarray:
        if self._bgr is None:
            self._bgr = self.bgra[:, :, :3]
        return self._bgr

    @property
    def gray(self) -> np.ndarray:
        if self._gray is None:
            self._gray = cv2.cvtColor(self.bgra, cv2.COLOR_BGRA2GRAY)
        return self._gray

    @property
    def half_bgr(self) -> np.ndarray:
        if self._half_bgr is None:
            self._half_bgr = cv2.resize(
                self.bgr, (max(1, self.w // 2), max(1, self.h // 2)), interpolation=cv2.INTER_AREA
            )
        return self._half_bgr

    @property
    def half_gray(self) -> np.ndarray:
        if self._half_gray is None:
            self._half_gray = cv2.resize(
                self.gray, (max(1, self.w // 2), max(1, self.h // 2)), interpolation=cv2.INTER_AREA
            )
        return self._half_gray

    @property
    def sample_rgb(self) -> np.ndarray:
        if self._sample_rgb is None:
            sy = max(1, self.h // 64)
            sx = max(1, self.w // 96)
            self._sample_rgb = self.bgr[::sy, ::sx, ::-1].astype(np.int16, copy=False)
        return self._sample_rgb

    def is_nonblack(self) -> bool:
        return bool(self.bgra.size > 0 and int(self.sample_rgb.max()) > 0)


@dataclass
class VisionResult:
    triggers: List[Tuple[AlertKind, str, str, str, float]] = field(default_factory=list)
    # Each trigger: (kind, rule_id, title, detail, score)
    visual_score: float = 0.0
    crafting_active: bool = False
    crafting_pct: float = 0.0
    crafting_eta_sec: Optional[float] = None
    rule_scores: Dict[str, float] = field(default_factory=dict)


@dataclass
class _FlashState:
    baseline_rgb: Optional[np.ndarray] = None
    was_above: bool = False


@dataclass
class _ChatState:
    seeded: bool = False
    known_stamps: List[np.ndarray] = field(default_factory=list)
    last_count: int = 0
    last_max_y: int = -1
    last_alert_ts: float = 0.0
    last_check_ts: float = 0.0
    last_full_scan_ts: float = 0.0
    chat_roi: Optional[Tuple[int, int, int, int]] = None  # (x1, y1, x2, y2)


@dataclass
class _ProgressState:
    active: bool = False
    pos: Optional[Tuple[int, int]] = None
    started_ts: float = 0.0
    first_pct: float = 0.0
    first_pct_ts: float = 0.0
    progress_pct: float = 0.0
    eta_sec: Optional[float] = None
    missing_streak: int = 0
    early_alerted: bool = False
    last_search_ts: float = 0.0


@dataclass
class _EdgeState:
    seeded: bool = False
    present: bool = False
    missing_streak: int = 0
    last_check_ts: float = 0.0
    last_alert_ts: float = 0.0


class WatchtowerVision:
    """Runs all vision detectors over a shared FrameContext per RS3 client."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._seren_tmpl = self._load_gray("seren_template.png")
        self._inv_tmpl = self._load_gray("inv_full_template.png")
        self._cancel_tmpl = self._load_gray("makex_cancel_template.png")
        self._cancel_half = self._make_half(self._cancel_tmpl)
        self._arch_btn_tmpl = self._load_gray("arch_continue_template.png")
        self._arch_btn_half = self._make_half(self._arch_btn_tmpl)
        self._arch_yf_tmpl = self._load_gray("arch_youfind_template.png")

        self._flash_states: Dict[int, _FlashState] = {}
        self._seren_states: Dict[int, _ChatState] = {}
        self._inv_states: Dict[int, _ChatState] = {}
        self._prog_states: Dict[int, _ProgressState] = {}
        self._arch_states: Dict[int, _EdgeState] = {}
        self._snip_states: Dict[Tuple[int, str], _EdgeState] = {}
        self._snip_check_ts: Dict[int, float] = {}
        self._chat_rois: Dict[int, Tuple[int, int, int, int]] = {}  # shared per client

        self._custom_entries: List[dict] = []

    @staticmethod
    def _load_gray(filename: str) -> Optional[np.ndarray]:
        p = os.path.join(ROOT_DIR, filename)
        if not os.path.isfile(p):
            return None
        t = cv2.imread(p, cv2.IMREAD_GRAYSCALE)
        return t if (t is not None and t.size > 0) else None

    @staticmethod
    def _make_half(t: Optional[np.ndarray]) -> Optional[np.ndarray]:
        if t is None or t.shape[0] < 14 or t.shape[1] < 14:
            return None
        return cv2.resize(t, (t.shape[1] // 2, t.shape[0] // 2), interpolation=cv2.INTER_AREA)

    def reset_client(self, hwnd: int) -> None:
        with self._lock:
            self._flash_states.pop(hwnd, None)
            self._seren_states.pop(hwnd, None)
            self._inv_states.pop(hwnd, None)
            self._prog_states.pop(hwnd, None)
            self._arch_states.pop(hwnd, None)
            self._chat_rois.pop(hwnd, None)
            self._snip_check_ts.pop(hwnd, None)
            for k in [k for k in self._snip_states if k[0] == hwnd]:
                self._snip_states.pop(k, None)

    def set_custom_snips(self, rules: List[CustomSnipRule]) -> None:
        loaded = []
        valid_ids = set()
        for r in rules:
            if not r.enabled:
                continue
            p = os.path.join(SNIPS_DIR, os.path.basename(r.image_file))
            if not os.path.isfile(p):
                continue
            flag = cv2.IMREAD_COLOR if r.color_mode == "color" else cv2.IMREAD_GRAYSCALE
            t = cv2.imread(p, flag)
            if t is None or t.size == 0 or t.shape[0] < 6 or t.shape[1] < 6:
                continue
            half = None
            if t.shape[0] >= 20 and t.shape[1] >= 20:
                half = cv2.resize(t, (t.shape[1] // 2, t.shape[0] // 2), interpolation=cv2.INTER_AREA)
            loaded.append({"rule": r, "tmpl": t, "half": half})
            valid_ids.add(r.snip_id)

        with self._lock:
            self._custom_entries = loaded
            for k in [k for k in self._snip_states if k[1] not in valid_ids]:
                self._snip_states.pop(k, None)

    def evaluate_template_on_frame(
        self,
        frame_bgra: np.ndarray,
        tmpl_bgr: np.ndarray,
        color_mode: str = "gray",
        roi: Optional[Tuple[int, int, int, int]] = None,
    ) -> float:
        """Compute live match score (0..1) of a candidate snip against a client's latest frame."""
        if frame_bgra is None or frame_bgra.size == 0 or tmpl_bgr is None or tmpl_bgr.size == 0:
            return 0.0
        ctx = FrameContext(frame_bgra)
        use_color = color_mode == "color"
        src = ctx.bgr if use_color else ctx.gray
        tmpl = tmpl_bgr if use_color else cv2.cvtColor(tmpl_bgr, cv2.COLOR_BGR2GRAY)
        if roi is not None:
            x1, y1, x2, y2 = roi
            x1 = max(0, min(ctx.w - 1, x1))
            y1 = max(0, min(ctx.h - 1, y1))
            x2 = max(x1 + 1, min(ctx.w, x2))
            y2 = max(y1 + 1, min(ctx.h, y2))
            src = src[y1:y2, x1:x2]
        if src.shape[0] < tmpl.shape[0] or src.shape[1] < tmpl.shape[1]:
            return 0.0
        res = cv2.matchTemplate(src, tmpl, cv2.TM_CCOEFF_NORMED)
        return max(0.0, min(1.0, float(res.max())))

    def process_frame(
        self,
        hwnd: int,
        bgra: np.ndarray,
        cfg: WatchtowerConfig,
        collect_rule_scores: bool = False,
    ) -> VisionResult:
        out = VisionResult()
        if bgra is None or bgra.size == 0 or bgra.ndim != 3:
            return out
        ctx = FrameContext(bgra)
        if not ctx.is_nonblack():
            return out

        now = time.time()

        # 1) Visual Flash / Solid Color (onset-gated)
        if cfg.flash_enabled:
            score, solid_p, tint_p, trig = self._check_flash(hwnd, ctx, cfg)
            out.visual_score = score
            if collect_rule_scores:
                out.rule_scores["flash"] = round(score, 1)
            if trig:
                out.triggers.append(
                    (
                        AlertKind.FLASH,
                        "flash",
                        "Flash Alert",
                        f"Visual {score:.0f}% (tint {tint_p:.0f}% / solid {solid_p:.0f}%)",
                        score,
                    )
                )

        # 2) Seren Spirit (cyan chat line + locked chatbox ROI + strict digit-strip timestamp dedup)
        if cfg.seren_enabled and self._seren_tmpl is not None:
            trig, sc = self._check_chat_line(
                hwnd, ctx, self._seren_tmpl, self._seren_states, "cyan", 0.78, 0.0, now
            )
            if collect_rule_scores:
                out.rule_scores["seren"] = round(sc * 100.0, 1)
            if trig:
                out.triggers.append(
                    (AlertKind.SEREN, "seren", "Seren Spirit", "A Seren spirit appeared in chat", sc * 100.0)
                )

        # 3) Inventory Full (white chat line + locked chatbox ROI)
        if cfg.inv_full_enabled and self._inv_tmpl is not None:
            trig, sc = self._check_chat_line(
                hwnd, ctx, self._inv_tmpl, self._inv_states, "white", 0.80, 0.55, now
            )
            if collect_rule_scores:
                out.rule_scores["inv_full"] = round(sc * 100.0, 1)
            if trig:
                out.triggers.append(
                    (
                        AlertKind.INV_FULL,
                        "inv_full",
                        "Inventory Full",
                        "Not enough inventory space in chat",
                        sc * 100.0,
                    )
                )

        # 4) Make-X Progress Bar + ETA forecast
        if cfg.progress_enabled and self._cancel_tmpl is not None:
            reason, active, pct, eta = self._check_progress_bar(hwnd, ctx, cfg.progress_alert_pct, now)
            out.crafting_active = active
            out.crafting_pct = pct
            out.crafting_eta_sec = eta
            if collect_rule_scores:
                out.rule_scores["crafting"] = round(pct if active else 0.0, 1)
            if reason:
                out.triggers.append(
                    (AlertKind.CRAFTING, "crafting", "Crafting Done", reason, pct if pct > 0 else 100.0)
                )

        # 5) Archaeology Artefact Popup (grayscale + 'You find:' + contrast)
        if cfg.arch_popup_enabled and self._arch_btn_tmpl is not None:
            trig, sc = self._check_arch_popup(hwnd, ctx, now)
            if collect_rule_scores:
                out.rule_scores["artefact"] = round(sc * 100.0, 1)
            if trig:
                out.triggers.append(
                    (
                        AlertKind.ARTEFACT,
                        "artefact",
                        "Artefact Found",
                        "Archaeology discovery banner appeared",
                        sc * 100.0,
                    )
                )

        # 6) Custom Snip & Watch rules
        with self._lock:
            entries = list(self._custom_entries)
        if entries:
            last_s = self._snip_check_ts.get(hwnd, 0.0)
            if collect_rule_scores or (now - last_s) >= 0.55:
                self._snip_check_ts[hwnd] = now
                for entry in entries:
                    r: CustomSnipRule = entry["rule"]
                    trig, sc = self._check_custom_snip(hwnd, ctx, entry, now)
                    if collect_rule_scores:
                        out.rule_scores[r.snip_id] = round(sc * 100.0, 1)
                    if trig:
                        verb = "disappeared" if r.trigger_on == "disappears" else "appeared"
                        out.triggers.append(
                            (AlertKind.CUSTOM, r.snip_id, r.name, f"Custom snip '{r.name}' {verb}", sc * 100.0)
                        )

        return out

    # ---------- 1) Visual Flash ----------
    def _check_flash(
        self, hwnd: int, ctx: FrameContext, cfg: WatchtowerConfig
    ) -> Tuple[float, float, float, bool]:
        st = self._flash_states.setdefault(hwnd, _FlashState())
        sample = ctx.sample_rgb
        tr, tg, tb = cfg.flash_rgb
        tol = int(cfg.flash_tolerance)

        matched = (
            (np.abs(sample[:, :, 0] - tr) <= tol)
            & (np.abs(sample[:, :, 1] - tg) <= tol)
            & (np.abs(sample[:, :, 2] - tb) <= tol)
        )
        solid_pct = float(matched.mean() * 100.0)

        mean_rgb = sample.reshape(-1, 3).mean(axis=0).astype(np.float32)
        tint_pct = 0.0
        target_vec = np.array([tr, tg, tb], dtype=np.float32)

        if st.baseline_rgb is None:
            st.baseline_rgb = mean_rgb.copy()
        else:
            expected = target_vec - st.baseline_rgb
            exp_norm_sq = float(np.dot(expected, expected))
            delta = mean_rgb - st.baseline_rgb
            delta_norm = float(np.linalg.norm(delta))
            chroma_span = float(max(tr, tg, tb) - min(tr, tg, tb))

            if exp_norm_sq > 400.0 and delta_norm > 8.0:
                dot_rgb = float(np.dot(delta, expected))
                cos_rgb = dot_rgb / (delta_norm * float(np.sqrt(exp_norm_sq)))
                if chroma_span >= 30.0:
                    tc = target_vec - target_vec.mean()
                    bc = st.baseline_rgb - st.baseline_rgb.mean()
                    mc = mean_rgb - mean_rgb.mean()
                    exp_c = tc - bc
                    del_c = mc - bc
                    exp_c_sq = float(np.dot(exp_c, exp_c))
                    del_c_norm = float(np.linalg.norm(del_c))
                    if exp_c_sq > 150.0 and del_c_norm > 5.0:
                        cos_c = float(np.dot(del_c, exp_c)) / (del_c_norm * float(np.sqrt(exp_c_sq)))
                        if cos_c > 0.85 and cos_rgb > 0.80 and dot_rgb > 0.0:
                            ac = max(0.0, min(1.0, float(np.dot(del_c, exp_c)) / exp_c_sq))
                            ar = max(0.0, min(1.0, dot_rgb / exp_norm_sq))
                            tint_pct = min(ac, ar) * 100.0
                else:
                    if cos_rgb > 0.94 and dot_rgb > 0.0:
                        tint_pct = max(0.0, min(1.0, dot_rgb / exp_norm_sq)) * 100.0

            if tint_pct < 10.0 and solid_pct < 5.0:
                st.baseline_rgb = st.baseline_rgb * 0.90 + mean_rgb * 0.10

        if cfg.flash_mode == "solid":
            score = solid_pct
        elif cfg.flash_mode == "tint":
            score = tint_pct
        else:
            score = max(solid_pct, tint_pct)

        above = score >= cfg.flash_threshold_pct
        # Onset gating: fire when transitioning below -> above threshold
        trig = above and not st.was_above
        st.was_above = above
        return (score, solid_pct, tint_pct, trig)

    # ---------- 2 & 3) Chat Line (Seren Spirit / Inventory Full) ----------
    @staticmethod
    def _extract_stamp(bgra: np.ndarray, mx: int, my: int, th: int) -> Optional[np.ndarray]:
        h, w = bgra.shape[:2]
        x1 = max(0, mx - 58)
        x2 = max(0, mx - 1)
        y1 = max(0, my)
        y2 = min(h, my + th)
        if x2 - x1 < 10 or y2 - y1 < 8:
            return None
        patch = bgra[y1:y2, x1:x2, :3]
        gray = patch.max(axis=2).astype(np.float32)
        bg_med = float(np.median(gray))
        norm = np.clip(gray - bg_med, 0.0, 255.0)
        if float(norm.std()) < 10.0 or float(norm.max()) < 45.0:
            return None
        return norm

    @staticmethod
    def _stamp_is_known(stamp: np.ndarray, known_list: List[np.ndarray]) -> bool:
        """Stricter digit-segment timestamp comparison so a 1-digit change (:02 vs :03) never collides."""
        sh, sw = stamp.shape
        for k in known_list:
            kh, kw = k.shape
            mh, mw = min(sh, kh), min(sw, kw)
            if mh < 6 or mw < 10:
                continue
            a = stamp[:mh, sw - mw : sw]
            b = k[:mh, kw - mw : kw]
            if float(a.std()) < 1e-3 or float(b.std()) < 1e-3:
                continue
            overall = float(cv2.matchTemplate(a, b, cv2.TM_CCOEFF_NORMED)[0, 0])
            if overall < 0.90:
                continue
            # Also check the rightmost 16px (the seconds digits right next to ']') specifically!
            sec_w = min(16, mw)
            sa = a[:, mw - sec_w :]
            sb = b[:, mw - sec_w :]
            if float(sa.std()) > 1e-3 and float(sb.std()) > 1e-3:
                sec_corr = float(cv2.matchTemplate(sa, sb, cv2.TM_CCOEFF_NORMED)[0, 0])
                if sec_corr < 0.87:
                    continue
            return True
        return False

    def _check_chat_line(
        self,
        hwnd: int,
        ctx: FrameContext,
        tmpl: np.ndarray,
        store: Dict[int, _ChatState],
        channel_mode: str,
        thresh: float,
        min_interval: float,
        now: float,
    ) -> Tuple[bool, float]:
        th, tw = tmpl.shape
        if ctx.h < th + 2 or ctx.w < tw + 2:
            return (False, 0.0)
        st = store.setdefault(hwnd, _ChatState())
        if min_interval > 0.0 and st.seeded and (now - st.last_check_ts) < min_interval:
            return (False, 0.0)
        st.last_check_ts = now

        # Use locked chatbox ROI if known (with periodic full-frame fallback every 15s)
        roi_box = self._chat_rois.get(hwnd)
        if roi_box is not None and (now - st.last_full_scan_ts) > 15.0:
            roi_box = None
            st.last_full_scan_ts = now

        if roi_box is not None:
            x1, y1, x2, y2 = roi_box
            x1, y1 = max(0, x1), max(0, y1)
            x2, y2 = min(ctx.w, x2), min(ctx.h, y2)
        elif channel_mode == "cyan":
            sub = ctx.bgr[::2, ::2, :]
            sb = sub[:, :, 0].astype(np.int16)
            sg = sub[:, :, 1].astype(np.int16)
            sr = sub[:, :, 2].astype(np.int16)
            ys, xs = np.where((np.minimum(sg, sb) - sr) > 95)
            if ys.size < 35:
                st.seeded = True
                st.last_count = 0
                st.last_max_y = -1
                return (False, 0.0)
            y1 = max(0, int(ys.min()) * 2 - 20)
            y2 = min(ctx.h, int(ys.max()) * 2 + 24)
            x1 = max(0, int(xs.min()) * 2 - 20)
            x2 = min(ctx.w, int(xs.max()) * 2 + 24)
        else:
            x1, y1, x2, y2 = 0, 0, ctx.w, ctx.h

        if (y2 - y1) < th or (x2 - x1) < tw:
            st.seeded = True
            return (False, 0.0)

        crop = ctx.bgr[y1:y2, x1:x2, :]
        cb = crop[:, :, 0].astype(np.int16)
        cg = crop[:, :, 1].astype(np.int16)
        cr = crop[:, :, 2].astype(np.int16)
        if channel_mode == "cyan":
            chan = np.clip(np.minimum(cg, cb) - cr, 0, 255).astype(np.uint8)
        else:
            mn = np.minimum(np.minimum(cr, cg), cb)
            mx = np.maximum(np.maximum(cr, cg), cb)
            chan = np.clip(mn - (mx - mn), 0, 255).astype(np.uint8)

        res = cv2.matchTemplate(chan, tmpl, cv2.TM_CCOEFF_NORMED)
        best = float(res.max())
        if best < thresh:
            st.seeded = True
            st.last_count = 0
            st.last_max_y = -1
            return (False, max(0.0, best))

        my_arr, mx_arr = np.where(res >= thresh)
        cands = sorted(
            [(float(res[yy, xx]), int(xx) + x1, int(yy) + y1) for yy, xx in zip(my_arr, mx_arr)],
            reverse=True,
        )
        matches: List[Tuple[int, int, float]] = []
        for sc, fx, fy in cands:
            if all(abs(fy - ey) >= 12 for _ex, ey, _esc in matches):
                matches.append((fx, fy, sc))
        matches.sort(key=lambda m: m[1])

        # Lock chatbox ROI around discovered chat column for ultra-low CPU (<1ms per scan)
        fx0, fy0, _ = matches[-1]
        self._chat_rois[hwnd] = (
            max(0, fx0 - 80),
            max(0, fy0 - 260),
            min(ctx.w, fx0 + 460),
            min(ctx.h, fy0 + 90),
        )

        new_detected = False
        stamps_used = False
        for fx, fy, _sc in matches:
            stamp = self._extract_stamp(ctx.bgra, fx, fy, th)
            if stamp is not None:
                stamps_used = True
                if not self._stamp_is_known(stamp, st.known_stamps):
                    st.known_stamps.append(stamp)
                    if len(st.known_stamps) > 14:
                        st.known_stamps = st.known_stamps[-14:]
                    if st.seeded:
                        new_detected = True

        max_y = matches[-1][1]
        if not stamps_used and st.seeded:
            if (
                len(matches) > st.last_count
                or (st.last_max_y >= 0 and max_y > st.last_max_y + 8)
                or st.last_count == 0
            ):
                new_detected = True

        st.seeded = True
        st.last_count = len(matches)
        st.last_max_y = max_y

        if new_detected and (now - st.last_alert_ts) >= 1.5:
            st.last_alert_ts = now
            return (True, best)
        return (False, best)

    # ---------- 4) Make-X Progress Bar + ETA Forecast ----------
    def _verify_bar_frame(self, ctx: FrameContext, cx: int, cy: int) -> bool:
        y1, y2 = cy - 34, cy - 29
        x1, x2 = cx - 96, cx + 210
        if y1 < 0 or x1 < 0 or y2 > ctx.h or x2 > ctx.w:
            return False
        strip = ctx.bgr[y1:y2, x1:x2, :]
        b = strip[:, :, 0].astype(np.int16)
        g = strip[:, :, 1].astype(np.int16)
        r = strip[:, :, 2].astype(np.int16)
        sat = np.maximum(np.maximum(r, g), b) - np.minimum(np.minimum(r, g), b)
        lum = (r + g + b) // 3
        return float(((lum > 68) & (sat < 32)).any(axis=0).mean()) >= 0.70

    def _measure_green_pct(self, ctx: FrameContext, cx: int, cy: int) -> float:
        y1, y2 = cy - 28, cy - 14
        x1, x2 = cx - 96, cx + 210
        if y1 < 0 or x1 < 0 or y2 > ctx.h or x2 > ctx.w:
            return 0.0
        interior = ctx.bgr[y1:y2, x1:x2, :]
        b = interior[:, :, 0].astype(np.int16)
        g = interior[:, :, 1].astype(np.int16)
        r = interior[:, :, 2].astype(np.int16)
        green = (g > r + 12) & (g > b + 12) & (g > 65)
        g_cols = np.where(green.sum(axis=0) >= 4)[0]
        if g_cols.size == 0:
            return 0.0
        return max(0.0, min(100.0, float(g_cols[-1] + 1) / float(interior.shape[1]) * 100.0))

    def _check_cancel_at(self, ctx: FrameContext, cx: int, cy: int) -> Optional[Tuple[int, int]]:
        tmpl = self._cancel_tmpl
        if tmpl is None:
            return None
        th, tw = tmpl.shape
        pad = 12
        x1, y1 = max(0, cx - pad), max(0, cy - pad)
        x2, y2 = min(ctx.w, cx + tw + pad), min(ctx.h, cy + th + pad)
        if (x2 - x1) < tw or (y2 - y1) < th:
            return None
        res = cv2.matchTemplate(ctx.gray[y1:y2, x1:x2], tmpl, cv2.TM_CCOEFF_NORMED)
        if float(res.max()) < 0.78:
            return None
        my, mx = np.unravel_index(int(np.argmax(res)), res.shape)
        fx, fy = int(mx) + x1, int(my) + y1
        return (fx, fy) if self._verify_bar_frame(ctx, fx, fy) else None

    def _search_cancel_full(self, ctx: FrameContext) -> Optional[Tuple[int, int]]:
        if self._cancel_half is None or self._cancel_tmpl is None:
            return None
        if ctx.half_gray.shape[0] < self._cancel_half.shape[0] or ctx.half_gray.shape[1] < self._cancel_half.shape[1]:
            return None
        res = cv2.matchTemplate(ctx.half_gray, self._cancel_half, cv2.TM_CCOEFF_NORMED)
        for _ in range(4):
            if float(res.max()) < 0.70:
                break
            hy, hx = np.unravel_index(int(np.argmax(res)), res.shape)
            found = self._check_cancel_at(ctx, int(hx) * 2, int(hy) * 2)
            if found is not None:
                return found
            res[max(0, hy - 10) : min(res.shape[0], hy + 11), max(0, hx - 25) : min(res.shape[1], hx + 26)] = 0.0
        return None

    def _check_progress_bar(
        self, hwnd: int, ctx: FrameContext, alert_at_pct: int, now: float
    ) -> Tuple[Optional[str], bool, float, Optional[float]]:
        st = self._prog_states.setdefault(hwnd, _ProgressState())
        if st.active and st.pos is not None:
            found = self._check_cancel_at(ctx, st.pos[0], st.pos[1]) or self._search_cancel_full(ctx)
            if found is not None:
                st.pos = found
                st.missing_streak = 0
                pct = self._measure_green_pct(ctx, found[0], found[1])
                # Reset rate estimator if bar restarted (dropped significantly)
                if pct + 15.0 < st.progress_pct:
                    st.first_pct = pct
                    st.first_pct_ts = now
                    st.early_alerted = False
                    st.eta_sec = None
                st.progress_pct = pct
                # Compute linear ETA once at least 5% progress elapsed over >=2s
                dp = pct - st.first_pct
                dt = now - st.first_pct_ts
                if dp >= 5.0 and dt >= 2.0 and pct < 99.5:
                    rate = dp / dt  # % per sec
                    st.eta_sec = max(0.0, min(3600.0, (100.0 - pct) / rate))
                if alert_at_pct < 100 and not st.early_alerted and pct >= float(alert_at_pct):
                    if (now - st.started_ts) >= 1.5:
                        st.early_alerted = True
                        return (f"Crafting reached {pct:.0f}%", True, pct, st.eta_sec)
                return (None, True, pct, st.eta_sec)
            else:
                st.missing_streak += 1
                # Require 3 consecutive misses (~0.6-1.0s) to avoid flicker false positives
                if st.missing_streak >= 3:
                    was_long = (now - st.started_ts) >= 1.5
                    already_early = st.early_alerted
                    st.active = False
                    st.pos = None
                    st.missing_streak = 0
                    st.progress_pct = 0.0
                    st.eta_sec = None
                    st.early_alerted = False
                    if was_long and not already_early:
                        return ("Make-X progress bar completed", False, 0.0, None)
                return (None, st.active, st.progress_pct, st.eta_sec)
        else:
            if (now - st.last_search_ts) < 0.55:
                return (None, False, 0.0, None)
            st.last_search_ts = now
            found = self._search_cancel_full(ctx)
            if found is not None:
                pct = self._measure_green_pct(ctx, found[0], found[1])
                st.active = True
                st.pos = found
                st.started_ts = now
                st.first_pct = pct
                st.first_pct_ts = now
                st.progress_pct = pct
                st.eta_sec = None
                st.missing_streak = 0
                st.early_alerted = False
                return (None, True, pct, None)
            return (None, False, 0.0, None)

    # ---------- 5) Archaeology Artefact Popup ----------
    def _verify_arch_banner(self, gray: np.ndarray, cx: int, cy: int) -> bool:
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
        if self._arch_yf_tmpl is not None:
            ty1, ty2 = max(0, cy - 80), max(1, cy - 25)
            tx1, tx2 = max(0, cx - 150), min(w, cx + 160)
            if (ty2 - ty1) >= self._arch_yf_tmpl.shape[0] and (tx2 - tx1) >= self._arch_yf_tmpl.shape[1]:
                if float(cv2.matchTemplate(gray[ty1:ty2, tx1:tx2], self._arch_yf_tmpl, cv2.TM_CCOEFF_NORMED).max()) < 0.72:
                    return False
        return True

    def _check_arch_popup(self, hwnd: int, ctx: FrameContext, now: float) -> Tuple[bool, float]:
        if self._arch_btn_tmpl is None or self._arch_btn_half is None:
            return (False, 0.0)
        st = self._arch_states.setdefault(hwnd, _EdgeState())
        if st.seeded and (now - st.last_check_ts) < 0.50:
            return (False, 0.0)
        st.last_check_ts = now

        th, tw = self._arch_btn_tmpl.shape
        if ctx.half_gray.shape[0] < self._arch_btn_half.shape[0] or ctx.half_gray.shape[1] < self._arch_btn_half.shape[1]:
            return (False, 0.0)
        res = cv2.matchTemplate(ctx.half_gray, self._arch_btn_half, cv2.TM_CCOEFF_NORMED)
        found = False
        best_score = max(0.0, float(res.max()))
        for _ in range(4):
            if float(res.max()) < 0.66:
                break
            hy, hx = np.unravel_index(int(np.argmax(res)), res.shape)
            cx0, cy0 = int(hx) * 2, int(hy) * 2
            pad = 10
            rx1, ry1 = max(0, cx0 - pad), max(0, cy0 - pad)
            rx2, ry2 = min(ctx.w, cx0 + tw + pad), min(ctx.h, cy0 + th + pad)
            if (rx2 - rx1) >= tw and (ry2 - ry1) >= th:
                fine = cv2.matchTemplate(ctx.gray[ry1:ry2, rx1:rx2], self._arch_btn_tmpl, cv2.TM_CCOEFF_NORMED)
                fmax = float(fine.max())
                if fmax >= 0.78:
                    fy, fx = np.unravel_index(int(np.argmax(fine)), fine.shape)
                    if self._verify_arch_banner(ctx.gray, int(fx) + rx1, int(fy) + ry1):
                        found = True
                        best_score = fmax
                        break
            res[max(0, hy - 10) : min(res.shape[0], hy + 11), max(0, hx - 22) : min(res.shape[1], hx + 23)] = 0.0

        if found:
            st.missing_streak = 0
            if not st.present:
                st.present = True
                if st.seeded and (now - st.last_alert_ts) >= 2.0:
                    st.last_alert_ts = now
                    return (True, best_score)
            st.seeded = True
            return (False, best_score)
        st.seeded = True
        if st.present:
            st.missing_streak += 1
            if st.missing_streak >= 3:
                st.present = False
                st.missing_streak = 0
        return (False, best_score if best_score < 0.78 else 0.0)

    # ---------- 6) Custom Snips ----------
    def _check_custom_snip(
        self, hwnd: int, ctx: FrameContext, entry: dict, now: float
    ) -> Tuple[bool, float]:
        r: CustomSnipRule = entry["rule"]
        tmpl: np.ndarray = entry["tmpl"]
        half_tmpl: Optional[np.ndarray] = entry["half"]
        use_color = r.color_mode == "color"
        th, tw = tmpl.shape[:2]

        # Optional search ROI
        if r.roi is not None:
            rx1, ry1, rx2, ry2 = r.roi
            rx1, ry1 = max(0, rx1), max(0, ry1)
            rx2, ry2 = min(ctx.w, rx2), min(ctx.h, ry2)
            src = (ctx.bgr if use_color else ctx.gray)[ry1:ry2, rx1:rx2]
            if src.shape[0] < th or src.shape[1] < tw:
                return (False, 0.0)
            score = max(0.0, float(cv2.matchTemplate(src, tmpl, cv2.TM_CCOEFF_NORMED).max()))
        elif half_tmpl is not None:
            src_half = ctx.half_bgr if use_color else ctx.half_gray
            if src_half.shape[0] < half_tmpl.shape[0] or src_half.shape[1] < half_tmpl.shape[1]:
                return (False, 0.0)
            coarse = cv2.matchTemplate(src_half, half_tmpl, cv2.TM_CCOEFF_NORMED)
            cmax = float(coarse.max())
            if cmax < (r.threshold - 0.14):
                score = max(0.0, cmax)
            else:
                hy, hx = np.unravel_index(int(np.argmax(coarse)), coarse.shape)
                cx0, cy0 = int(hx) * 2, int(hy) * 2
                pad = 12
                x1, y1 = max(0, cx0 - pad), max(0, cy0 - pad)
                x2, y2 = min(ctx.w, cx0 + tw + pad), min(ctx.h, cy0 + th + pad)
                src_full = (ctx.bgr if use_color else ctx.gray)[y1:y2, x1:x2]
                if src_full.shape[0] >= th and src_full.shape[1] >= tw:
                    score = max(0.0, float(cv2.matchTemplate(src_full, tmpl, cv2.TM_CCOEFF_NORMED).max()))
                else:
                    score = 0.0
        else:
            src_full = ctx.bgr if use_color else ctx.gray
            if src_full.shape[0] < th or src_full.shape[1] < tw:
                return (False, 0.0)
            score = max(0.0, float(cv2.matchTemplate(src_full, tmpl, cv2.TM_CCOEFF_NORMED).max()))

        found = score >= r.threshold
        st = self._snip_states.setdefault((hwnd, r.snip_id), _EdgeState())
        if r.trigger_on == "disappears":
            if found:
                st.present = True
                st.missing_streak = 0
                st.seeded = True
                return (False, score)
            if st.present:
                st.missing_streak += 1
                # Require 4 misses (~2.2s) for disappearing buffs to avoid false fires when covered briefly
                if st.missing_streak >= 4:
                    st.present = False
                    st.missing_streak = 0
                    if st.seeded and (now - st.last_alert_ts) >= 2.5:
                        st.last_alert_ts = now
                        return (True, score)
            st.seeded = True
            return (False, score)
        else:
            if found:
                st.missing_streak = 0
                if not st.present:
                    st.present = True
                    if st.seeded and (now - st.last_alert_ts) >= 2.5:
                        st.last_alert_ts = now
                        return (True, score)
                st.seeded = True
                return (False, score)
            st.seeded = True
            if st.present:
                st.missing_streak += 1
                if st.missing_streak >= 3:
                    st.present = False
                    st.missing_streak = 0
            return (False, score)
