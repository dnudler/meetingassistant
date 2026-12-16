"""Captura de audio en Windows: micrófono + loopback WASAPI (audio del sistema).

Cada fuente alimenta un segmentador por energía (VAD simple con piso de ruido
adaptativo) que corta el audio en frases usando las pausas.
"""
from __future__ import annotations

import logging
import threading
import time
from collections import deque
from typing import Callable

import numpy as np

log = logging.getLogger("audio")

# segment_callback(speaker, audio_float32_mono, sample_rate, start_ts)
SegmentCallback = Callable[[str, np.ndarray, int, float], None]


def _pa():
    import pyaudiowpatch as pyaudio

    return pyaudio


def list_devices() -> dict:
    pyaudio = _pa()
    p = pyaudio.PyAudio()
    try:
        try:
            wasapi = p.get_host_api_info_by_type(pyaudio.paWASAPI)
        except OSError:
            wasapi = None
        mics, loopbacks = [], []
        default_mic = default_loop = None
        if wasapi:
            default_mic = wasapi.get("defaultInputDevice")
            try:
                default_loop = p.get_default_wasapi_loopback()["index"]
            except Exception:
                default_loop = None
        for i in range(p.get_device_count()):
            d = p.get_device_info_by_index(i)
            if wasapi and d["hostApi"] != wasapi["index"]:
                continue  # solo WASAPI: evita duplicados MME/DirectSound
            entry = {"index": i, "name": d["name"], "rate": int(d["defaultSampleRate"])}
            if d.get("isLoopbackDevice"):
                loopbacks.append(entry)
            elif d["maxInputChannels"] > 0:
                mics.append(entry)
        return {"mics": mics, "loopbacks": loopbacks, "default_mic": default_mic, "default_loopback": default_loop}
    finally:
        p.terminate()


class Segmenter:
    """Acumula frames y emite segmentos de voz cuando hay una pausa."""

    FRAME_MS = 30
    PRE_ROLL_MS = 300
    END_SILENCE_MS = 700
    MAX_SEGMENT_S = 14.0
    MIN_SPEECH_MS = 350

    def __init__(self, speaker: str, rate: int, callback: SegmentCallback):
        self.speaker = speaker
        self.rate = rate
        self.callback = callback
        self.frame_len = int(rate * self.FRAME_MS / 1000)
        self._pending = np.zeros(0, dtype=np.float32)
        self._pre = deque(maxlen=self.PRE_ROLL_MS // self.FRAME_MS)
        self._frames: list[np.ndarray] = []
        self._in_speech = False
        self._speech_frames = 0
        self._silence_frames = 0
        self._start_ts = 0.0
        self._noise_db = -60.0
        self._lock = threading.Lock()
        self.level = 0.0  # para el vúmetro de la UI (0..1)

    def feed(self, samples: np.ndarray) -> None:
        with self._lock:
            self._pending = np.concatenate([self._pending, samples])
            while len(self._pending) >= self.frame_len:
                frame = self._pending[: self.frame_len]
                self._pending = self._pending[self.frame_len:]
                self._process(frame)

    def _process(self, frame: np.ndarray) -> None:
        rms = float(np.sqrt(np.mean(frame * frame)) + 1e-10)
        db = 20 * np.log10(rms)
        self.level = max(0.0, min(1.0, (db + 60) / 50))
        threshold = max(self._noise_db + 9.0, -48.0)
        is_speech = db > threshold
        if not is_speech:
            # piso de ruido: sube lento, baja rápido
            alpha = 0.05 if db > self._noise_db else 0.3
            self._noise_db = (1 - alpha) * self._noise_db + alpha * db

        if not self._in_speech:
            self._pre.append(frame)
            if is_speech:
                self._in_speech = True
                self._frames = list(self._pre)
                self._pre.clear()
                self._speech_frames = 1
                self._silence_frames = 0
                self._start_ts = time.time() - len(self._frames) * self.FRAME_MS / 1000
            return

        self._frames.append(frame)
        if is_speech:
            self._speech_frames += 1
            self._silence_frames = 0
        else:
            self._silence_frames += 1

        duration = len(self._frames) * self.FRAME_MS / 1000
        if self._silence_frames * self.FRAME_MS >= self.END_SILENCE_MS or duration >= self.MAX_SEGMENT_S:
            self._emit()

    def _emit(self) -> None:
        frames, speech = self._frames, self._speech_frames
        start = self._start_ts
        self._frames, self._in_speech, self._speech_frames, self._silence_frames = [], False, 0, 0
        if speech * self.FRAME_MS < self.MIN_SPEECH_MS or not frames:
            return
        audio = np.concatenate(frames)
        try:
            self.callback(self.speaker, audio, self.rate, start)
        except Exception:
            log.exception("Error en callback de segmento")

    def flush(self) -> None:
        """Fuerza la emisión de lo que se está diciendo ahora (para 'responder ya')."""
        with self._lock:
            if self._in_speech:
                self._emit()


class AudioSource:
    def __init__(self, speaker: str, device_index: int | None, loopback: bool, callback: SegmentCallback):
        self.speaker = speaker
        self.device_index = device_index
        self.loopback = loopback
        self.callback = callback
        self.segmenter: Segmenter | None = None
        self.device_name = ""
        self._p = None
        self._stream = None

    def start(self) -> None:
        pyaudio = _pa()
        self._p = pyaudio.PyAudio()
        if self.loopback:
            info = (
                self._p.get_device_info_by_index(self.device_index)
                if self.device_index is not None
                else self._p.get_default_wasapi_loopback()
            )
        else:
            if self.device_index is not None:
                info = self._p.get_device_info_by_index(self.device_index)
            else:
                wasapi = self._p.get_host_api_info_by_type(pyaudio.paWASAPI)
                info = self._p.get_device_info_by_index(wasapi["defaultInputDevice"])
        self.device_name = info["name"]
        rate = int(info["defaultSampleRate"])
        channels = max(1, min(int(info["maxInputChannels"]), 2))
        self.segmenter = Segmenter(self.speaker, rate, self.callback)
        seg = self.segmenter

        def on_audio(in_data, frame_count, time_info, status):
            data = np.frombuffer(in_data, dtype=np.float32)
            if channels > 1:
                data = data.reshape(-1, channels).mean(axis=1)
            seg.feed(data.astype(np.float32, copy=False))
            return (None, pyaudio.paContinue)

        self._stream = self._p.open(
            format=pyaudio.paFloat32,
            channels=channels,
            rate=rate,
            input=True,
            input_device_index=info["index"],
            frames_per_buffer=int(rate * 0.05),
            stream_callback=on_audio,
        )
        self._stream.start_stream()
        log.info("Capturando %s desde '%s' @ %d Hz", self.speaker, self.device_name, rate)

    def stop(self) -> None:
        try:
            if self._stream is not None:
                self._stream.stop_stream()
                self._stream.close()
        finally:
            self._stream = None
            if self.segmenter:
                self.segmenter.flush()
            if self._p is not None:
                self._p.terminate()
                self._p = None
