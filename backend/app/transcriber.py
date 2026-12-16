"""Transcripción local con faster-whisper (GPU NVIDIA si está disponible), español/inglés."""
from __future__ import annotations

import logging
import os
import queue
import re
import sys
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

import numpy as np

from .config import MODELS_DIR

log = logging.getLogger("transcriber")

TARGET_RATE = 16000
ALLOWED_LANGS = ("es", "en")

# Alucinaciones típicas de Whisper sobre silencio/ruido
_HALLUCINATIONS = re.compile(
    r"(amara\.org|subt[ií]tulos|gracias por ver|suscr[ií]bete|thanks? for watching|thank you for watching|"
    r"please subscribe|www\.|\.com)",
    re.IGNORECASE,
)


def _add_cuda_dll_dirs() -> None:
    """Los wheels nvidia-cublas/cudnn dejan las DLL en site-packages/nvidia/*/bin."""
    if sys.platform != "win32":
        return
    for base in map(Path, sys.path):
        nvidia = base / "nvidia"
        if not nvidia.is_dir():
            continue
        for bin_dir in nvidia.glob("*/bin"):
            try:
                os.add_dll_directory(str(bin_dir))
            except OSError:
                pass
            os.environ["PATH"] = str(bin_dir) + os.pathsep + os.environ.get("PATH", "")


@dataclass
class TranscriptResult:
    speaker: str
    text: str
    language: str
    start_ts: float


class Transcriber:
    def __init__(self, on_result: Callable[[TranscriptResult], None], on_status: Callable[[str], None] | None = None):
        self.on_result = on_result
        self.on_status = on_status or (lambda s: None)
        self._model = None
        self._model_key = None
        self._load_lock = threading.Lock()
        self._queue: "queue.Queue[tuple]" = queue.Queue()
        self._idle = threading.Event()
        self._idle.set()
        self.language = "auto"
        self.prompt = ""
        self.device_used = ""
        self._history: dict[str, list[str]] = {}  # idiomas recientes por interlocutor
        threading.Thread(target=self._run, daemon=True, name="transcriber").start()

    # ---------------------------------------------------------------- model
    def load(self, model_name: str, device: str = "auto") -> str:
        with self._load_lock:
            key = (model_name, device)
            if self._model is not None and self._model_key == key:
                return self.device_used
            _add_cuda_dll_dirs()
            from faster_whisper import WhisperModel

            attempts = []
            if device in ("auto", "cuda"):
                attempts.append(("cuda", "float16"))
            if device in ("auto", "cpu"):
                attempts.append(("cpu", "int8"))
            last_err = None
            for dev, compute in attempts:
                try:
                    self.on_status(f"Cargando Whisper '{model_name}' en {dev.upper()} (la primera vez se descarga)…")
                    model = WhisperModel(model_name, device=dev, compute_type=compute,
                                         download_root=str(MODELS_DIR / "whisper"))
                    # prueba rápida: falla acá si faltan DLLs de CUDA
                    list(model.transcribe(np.zeros(TARGET_RATE, dtype=np.float32), language="es")[0])
                    self._model, self._model_key, self.device_used = model, key, dev
                    self.on_status(f"Whisper listo ({model_name}, {dev.upper()})")
                    return dev
                except Exception as exc:
                    last_err = exc
                    log.warning("No se pudo cargar Whisper en %s: %s", dev, exc)
            raise RuntimeError(f"No se pudo cargar Whisper: {last_err}")

    @property
    def ready(self) -> bool:
        return self._model is not None

    # ---------------------------------------------------------------- queue
    def submit(self, speaker: str, audio: np.ndarray, rate: int, start_ts: float) -> None:
        self._idle.clear()
        self._queue.put((speaker, audio, rate, start_ts))

    def wait_idle(self, timeout: float = 6.0) -> bool:
        return self._idle.wait(timeout)

    def _run(self):
        while True:
            item = self._queue.get()
            try:
                if self._model is not None:
                    self._transcribe(*item)
            except Exception:
                log.exception("Error transcribiendo")
            finally:
                if self._queue.empty():
                    self._idle.set()

    def _transcribe(self, speaker: str, audio: np.ndarray, rate: int, start_ts: float) -> None:
        if rate != TARGET_RATE:
            from math import gcd

            from scipy.signal import resample_poly

            g = gcd(rate, TARGET_RATE)
            audio = resample_poly(audio, TARGET_RATE // g, rate // g).astype(np.float32)
        peak = float(np.max(np.abs(audio))) if audio.size else 0.0
        if peak < 1e-3:
            return
        if peak < 0.3:  # normalización suave para voces bajas
            audio = audio * (0.3 / peak)

        lang = self.language if self.language in ALLOWED_LANGS else None
        if lang is None and len(audio) < TARGET_RATE * 2.5:
            # frases cortas: la detección es poco confiable, usar el idioma dominante reciente
            lang = self._dominant(speaker)
        text, detected = self._run_whisper(audio, lang)
        if lang is None and detected not in ALLOWED_LANGS:
            # detectó otro idioma: forzar al más probable entre es/en
            text, detected = self._run_whisper(audio, self._best_allowed(audio))
        text = text.strip()
        if not text or _HALLUCINATIONS.search(text) or not re.search(r"\w", text):
            return
        hist = self._history.setdefault(speaker, [])
        hist.append(detected)
        del hist[:-6]
        self.on_result(TranscriptResult(speaker, text, detected, start_ts))

    def reset_language_history(self) -> None:
        self._history.clear()

    def _dominant(self, speaker: str) -> str | None:
        hist = self._history.get(speaker, [])
        if len(hist) < 2:
            return None
        best = max(ALLOWED_LANGS, key=hist.count)
        return best if hist.count(best) / len(hist) >= 0.6 else None

    def _run_whisper(self, audio: np.ndarray, language: str | None) -> tuple[str, str]:
        segments, info = self._model.transcribe(
            audio,
            language=language,
            beam_size=3,
            vad_filter=True,
            vad_parameters={"min_silence_duration_ms": 400},
            condition_on_previous_text=False,
            initial_prompt=self.prompt or None,
            no_speech_threshold=0.6,
        )
        parts = []
        for s in segments:
            if s.no_speech_prob > 0.7 and s.avg_logprob < -0.8:
                continue
            parts.append(s.text)
        self._last_info = info
        return "".join(parts), info.language

    def _best_allowed(self, audio: np.ndarray) -> str:
        info = getattr(self, "_last_info", None)
        probs = dict(info.all_language_probs or []) if info is not None else {}
        return max(ALLOWED_LANGS, key=lambda l: probs.get(l, 0.0))
