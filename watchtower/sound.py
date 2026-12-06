"""Fixed MCI audio player (type mpegvideo for true WAV/MP3 volume) and queued SAPI TTS."""

from __future__ import annotations

import ctypes
import math
import os
import queue
import struct
import threading
import wave
from typing import Optional

from watchtower.events import AlertKind
from watchtower.store import ROOT_DIR, WatchtowerConfig

winmm = ctypes.windll.winmm


def ensure_default_chimes(folder: str = ROOT_DIR) -> tuple[str, str]:
    default_wav = os.path.join(folder, "default_chime.wav")
    seren_wav = os.path.join(folder, "seren_chime.wav")

    if not os.path.isfile(default_wav):
        _write_wav(
            default_wav,
            0.42,
            [(0.0, 1046.5, 10.0, 0.0), (0.16, 1318.5, 9.0, 0.0)],
            amp=22000,
        )
    if not os.path.isfile(seren_wav):
        _write_wav(
            seren_wav,
            0.62,
            [(0.00, 1318.5, 8.5, 0.25), (0.13, 1661.2, 8.5, 0.25), (0.26, 1975.5, 8.5, 0.25)],
            amp=18000,
        )
    return (default_wav, seren_wav)


def _write_wav(path: str, duration: float, notes: list, amp: int) -> None:
    sr = 44100
    n = int(sr * duration)
    frames = bytearray()
    for i in range(n):
        t = i / sr
        val = 0.0
        for start_t, freq, decay, harmonic in notes:
            dt = t - start_t
            if dt >= 0.0:
                env = math.sin(math.pi * min(1.0, dt / 0.014)) * math.exp(-dt * decay)
                wave_v = math.sin(2.0 * math.pi * freq * dt)
                if harmonic > 0:
                    wave_v = (1.0 - harmonic) * wave_v + harmonic * math.sin(4.0 * math.pi * freq * dt)
                val += wave_v * env
        sample = max(-32767, min(32767, int(val * amp)))
        frames.extend(struct.pack("<h", sample))
    try:
        with wave.open(path, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(sr)
            wf.writeframes(bytes(frames))
    except Exception:
        pass


class SoundAndVoice:
    """Volume-accurate MCI sound player + queued (non-purging) SAPI TTS."""

    def __init__(self, folder: str = ROOT_DIR) -> None:
        self.default_wav, self.seren_wav = ensure_default_chimes(folder)
        self._lock = threading.Lock()
        self._counter = 0
        self._tts_q: "queue.Queue[Optional[str]]" = queue.Queue(maxsize=8)
        self._tts_thread = threading.Thread(target=self._tts_loop, name="WatchtowerTTS", daemon=True)
        self._tts_thread.start()

    def play_file(self, path: str, volume: int = 80, fallback: Optional[str] = None) -> None:
        target = path.strip() if path else ""
        if not target or not os.path.isfile(target):
            target = fallback if (fallback and os.path.isfile(fallback)) else self.default_wav
        if not os.path.isfile(target):
            return
        vol = max(0, min(100, int(volume)))
        threading.Thread(target=self._play_mci, args=(target, vol), daemon=True).start()

    def _play_mci(self, path: str, vol_pct: int) -> None:
        with self._lock:
            self._counter += 1
            alias = f"wt_snd_{self._counter}"
        buf = ctypes.create_unicode_buffer(256)
        try:
            # Always open as 'type mpegvideo' so setaudio volume works on WAV as well as MP3!
            rc = winmm.mciSendStringW(f'open "{path}" type mpegvideo alias {alias}', buf, 255, 0)
            if rc != 0:
                winmm.mciSendStringW(f'open "{path}" alias {alias}', buf, 255, 0)
            winmm.mciSendStringW(f"setaudio {alias} volume to {vol_pct * 10}", buf, 255, 0)
            winmm.mciSendStringW(f"play {alias} wait", buf, 255, 0)
        except Exception:
            pass
        finally:
            try:
                winmm.mciSendStringW(f"close {alias}", buf, 255, 0)
            except Exception:
                pass

    def speak(self, text: str) -> None:
        clean = text.strip()
        if not clean:
            return
        try:
            self._tts_q.put_nowait(clean)
        except queue.Full:
            pass

    def dispatch_for_alert(
        self, kind: AlertKind, title: str, client_name: str, cfg: WatchtowerConfig
    ) -> None:
        if kind == AlertKind.SEREN and cfg.seren_sound_enabled:
            self.play_file(cfg.seren_sound_file, cfg.sound_volume, fallback=self.seren_wav)
        elif cfg.play_sound:
            self.play_file(cfg.sound_file, cfg.sound_volume)

        if cfg.tts_enabled:
            if kind == AlertKind.SEREN:
                msg = f"Seren spirit on {client_name}"
            elif kind == AlertKind.ARTEFACT:
                msg = f"Artefact found on {client_name}"
            elif kind == AlertKind.INV_FULL:
                msg = f"Inventory full on {client_name}"
            elif kind == AlertKind.CRAFTING:
                msg = f"Crafting done on {client_name}"
            elif kind == AlertKind.LOGOUT:
                msg = f"Logout warning on {client_name}"
            elif kind == AlertKind.CUSTOM:
                msg = f"{title} on {client_name}"
            else:
                try:
                    msg = cfg.tts_template.format(name=client_name)
                except Exception:
                    msg = f"{client_name} alert"
            self.speak(msg)

    def shutdown(self) -> None:
        try:
            self._tts_q.put_nowait(None)
        except Exception:
            pass

    def _tts_loop(self) -> None:
        voice = None
        try:
            import comtypes
            import comtypes.client as cc

            comtypes.CoInitialize()
            voice = cc.CreateObject("SAPI.SpVoice")
        except Exception:
            voice = None
        try:
            while True:
                item = self._tts_q.get()
                if item is None:
                    break
                if voice is not None:
                    try:
                        # Synchronous speak on worker thread => alerts queue cleanly without overwriting!
                        voice.Speak(item, 0)
                    except Exception:
                        pass
        finally:
            try:
                import comtypes

                comtypes.CoUninitialize()
            except Exception:
                pass
