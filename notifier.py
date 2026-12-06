"""Notification engine: Taskbar flash, red progress bar, custom sound, and Windows TTS."""

from __future__ import annotations

import ctypes
import math
import os
import queue
import struct
import threading
import wave
from dataclasses import dataclass
from typing import Optional

from win_api import (
    TaskbarProgressHelper,
    flash_taskbar,
    stop_flash_taskbar,
)

winmm = ctypes.windll.winmm


@dataclass
class AlertActionSettings:
    taskbar_flash: bool = True
    taskbar_flash_continuous: bool = False
    taskbar_red_progress: bool = False
    play_sound: bool = False
    sound_file: str = ""  # empty => built-in soft chime
    sound_volume: int = 80  # 0..100
    seren_sound_enabled: bool = True
    seren_sound_file: str = ""  # empty => built-in sparkle triple-chime
    tts_enabled: bool = False
    tts_template: str = "{name} alert"
    popup_banner: bool = True
    cursor_tooltip: bool = True
    mini_bar: bool = True
    minimize_to_tray: bool = True
    start_minimized: bool = False
    jump_hotkey: str = "Alt+Q"
    lobby_timer_enabled: bool = True
    lobby_timer_minutes: float = 13.0
    auto_clear_on_focus: bool = True
    alert_once_until_focused: bool = True
    ignore_focused_client: bool = True
    cooldown_sec: float = 3.0


def ensure_default_chime_wav(folder: str) -> str:
    """Create a pleasant soft dual-tone chime WAV file if not already present."""
    path = os.path.join(folder, "default_chime.wav")
    if os.path.exists(path):
        return path
    sample_rate = 44100
    duration = 0.42
    n_samples = int(sample_rate * duration)
    frames = bytearray()
    for i in range(n_samples):
        t = i / sample_rate
        # Soft two-note chime (C6 -> E6) with smooth exponential decay
        if t < 0.16:
            env = math.sin(math.pi * min(1.0, t / 0.015)) * math.exp(-t * 10.0)
            val = math.sin(2.0 * math.pi * 1046.5 * t) * env
        else:
            t2 = t - 0.16
            env = math.sin(math.pi * min(1.0, t2 / 0.015)) * math.exp(-t2 * 9.0)
            val = math.sin(2.0 * math.pi * 1318.5 * t2) * env
        sample = max(-32767, min(32767, int(val * 22000)))
        frames.extend(struct.pack("<h", sample))
    try:
        with wave.open(path, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(sample_rate)
            wf.writeframes(bytes(frames))
    except Exception:
        pass
    return path


def ensure_seren_chime_wav(folder: str) -> str:
    """Create a bright, unmistakable 3-note crystal sparkle chime for Seren Spirits."""
    path = os.path.join(folder, "seren_chime.wav")
    if os.path.exists(path):
        return path
    sample_rate = 44100
    duration = 0.62
    n_samples = int(sample_rate * duration)
    frames = bytearray()
    # Ascending bright sparkle arpeggio: E6 (1318.5) -> G#6 (1661.2) -> B6 (1975.5) + harmonic shimmer
    notes = [(0.00, 1318.5), (0.13, 1661.2), (0.26, 1975.5)]
    for i in range(n_samples):
        t = i / sample_rate
        val = 0.0
        for start_t, freq in notes:
            dt = t - start_t
            if dt >= 0.0:
                env = math.sin(math.pi * min(1.0, dt / 0.012)) * math.exp(-dt * 8.5)
                val += (0.75 * math.sin(2.0 * math.pi * freq * dt) + 0.25 * math.sin(4.0 * math.pi * freq * dt)) * env
        sample = max(-32767, min(32767, int(val * 18000)))
        frames.extend(struct.pack("<h", sample))
    try:
        with wave.open(path, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(sample_rate)
            wf.writeframes(bytes(frames))
    except Exception:
        pass
    return path


class SoundPlayer:
    """Non-blocking MP3/WAV player using Windows MCI (supports volume 0..100)."""

    def __init__(self, default_wav_path: str) -> None:
        self._default_wav = default_wav_path
        self._lock = threading.Lock()
        self._counter = 0

    def play(self, file_path: str, volume: int = 80, fallback_path: Optional[str] = None) -> None:
        path = file_path.strip() if file_path else ""
        if not path or not os.path.isfile(path):
            path = fallback_path if (fallback_path and os.path.isfile(fallback_path)) else self._default_wav
        if not os.path.isfile(path):
            return
        vol = max(0, min(100, int(volume)))
        threading.Thread(
            target=self._play_mci, args=(path, vol), name="RS3SoundPlay", daemon=True
        ).start()

    def _play_mci(self, path: str, vol_pct: int) -> None:
        with self._lock:
            self._counter += 1
            alias = f"rs3snd_{self._counter}"
        buf = ctypes.create_unicode_buffer(256)
        try:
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


class TTSWorker:
    """Background Windows SAPI TTS worker so speech never blocks the UI."""

    def __init__(self) -> None:
        self._q: "queue.Queue[Optional[str]]" = queue.Queue(maxsize=4)
        self._thread = threading.Thread(target=self._loop, name="RS3TTSWorker", daemon=True)
        self._thread.start()

    def speak(self, text: str) -> None:
        if not text.strip():
            return
        try:
            # Drop stale queued messages if crowded
            while self._q.qsize() >= 2:
                try:
                    self._q.get_nowait()
                except queue.Empty:
                    break
            self._q.put_nowait(text.strip())
        except queue.Full:
            pass

    def stop(self) -> None:
        try:
            self._q.put_nowait(None)
        except Exception:
            pass

    def _loop(self) -> None:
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
                item = self._q.get()
                if item is None:
                    break
                if voice is not None:
                    try:
                        # SVSFlagsAsync = 1, SVSFPurgeBeforeSpeak = 2
                        voice.Speak(item, 3)
                    except Exception:
                        pass
        finally:
            try:
                import comtypes

                comtypes.CoUninitialize()
            except Exception:
                pass


class AlertNotifier:
    """Dispatches all configured alert outputs for a triggered RS3 client."""

    def __init__(self, app_dir: str) -> None:
        self.default_wav = ensure_default_chime_wav(app_dir)
        self.seren_wav = ensure_seren_chime_wav(app_dir)
        self.sound_player = SoundPlayer(self.default_wav)
        self.tts = TTSWorker()
        self.tb_progress = TaskbarProgressHelper()

    def trigger(
        self, hwnd: int, client_name: str, actions: AlertActionSettings, reason: str = ""
    ) -> None:
        if actions.taskbar_flash:
            # count=1 transitions Win 11 taskbar button straight into static red indicator without repeated blinking
            flash_taskbar(hwnd, count=1, continuous=actions.taskbar_flash_continuous)
        if actions.taskbar_red_progress:
            self.tb_progress.set_red(hwnd)

        low_reason = reason.lower()
        is_seren = "seren spirit" in low_reason
        if is_seren and actions.seren_sound_enabled:
            self.sound_player.play(
                actions.seren_sound_file, actions.sound_volume, fallback_path=self.seren_wav
            )
        elif actions.play_sound:
            self.sound_player.play(actions.sound_file, actions.sound_volume)

        if actions.tts_enabled:
            if is_seren:
                msg = f"Seren spirit on {client_name}"
            elif "artefact" in low_reason:
                msg = f"Artefact found on {client_name}"
            elif low_reason.startswith("custom:"):
                cname = reason.split(":", 1)[1].strip()
                msg = f"{cname} on {client_name}"
            elif "inventory full" in low_reason:
                msg = f"Inventory full on {client_name}"
            elif "crafting" in low_reason:
                msg = f"Crafting done on {client_name}"
            elif "lobby timer" in low_reason:
                msg = f"Lobby timer on {client_name}"
            else:
                try:
                    msg = actions.tts_template.format(name=client_name)
                except Exception:
                    msg = f"{client_name} alert"
            self.tts.speak(msg)

    def clear(self, hwnd: int) -> None:
        stop_flash_taskbar(hwnd)
        self.tb_progress.clear(hwnd)

    def shutdown(self) -> None:
        self.tts.stop()
