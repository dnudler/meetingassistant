"""Rutas y configuración persistente de la app."""
from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from typing import Any

APP_NAME = "MeetingAssistant"

_APP_HOME = Path(os.environ.get("APPDATA", Path.home())) / APP_NAME
DATA_DIR = Path(os.environ.get("MA_DATA_DIR") or _APP_HOME)
DATA_DIR.mkdir(parents=True, exist_ok=True)
DB_PATH = DATA_DIR / "assistant.db"
SETTINGS_PATH = DATA_DIR / "settings.json"
# Los modelos (Whisper, embeddings) se comparten aunque se cambie la carpeta de datos
MODELS_DIR = _APP_HOME / "models"
MODELS_DIR.mkdir(parents=True, exist_ok=True)

DEFAULT_SETTINGS: dict[str, Any] = {
    # Carpeta con documentos que aplican a todos los clientes (CV, info de tu empresa, etc.)
    "global_docs_folder": "",
    # Transcripción local
    "whisper_model": "large-v3-turbo",
    "whisper_device": "auto",          # auto | cuda | cpu
    "transcription_language": "auto",  # auto | es | en
    "mic_device": None,                # índice PyAudio o None = default
    "loopback_device": None,           # índice PyAudio o None = default del sistema
    "capture_mic": True,
    "capture_system": True,
    # IA
    "claude_model": "claude-opus-5-5",
    "answer_effort": "low",            # low = respuestas rápidas durante la reunión
    "summary_effort": "medium",
    "answer_language": "auto",         # auto (idioma de la pregunta) | es | en
    # Disparo de respuestas
    "trigger_mode": "manual",          # manual | auto
    "hotkeys": {
        "answer": "CommandOrControl+Shift+Space",
        "next_question": "CommandOrControl+Shift+J",   # discovery: próxima pregunta
        "toggle_mode": "CommandOrControl+Shift+M",
        "toggle_window": "CommandOrControl+Shift+H",
    },
    # Ventana
    "hide_from_screen_share": True,
    "hide_from_taskbar": True,         # sin ícono en la barra de tareas (se muestra con el atajo)
    "always_on_top": True,
    "window_opacity": 0.95,
}

_lock = threading.Lock()


def load_settings() -> dict[str, Any]:
    with _lock:
        data: dict[str, Any] = {}
        if SETTINGS_PATH.exists():
            try:
                data = json.loads(SETTINGS_PATH.read_text(encoding="utf-8-sig"))  # tolera BOM (editores de Windows)
            except json.JSONDecodeError:
                data = {}
        merged = {**DEFAULT_SETTINGS, **data}
        merged["hotkeys"] = {**DEFAULT_SETTINGS["hotkeys"], **(data.get("hotkeys") or {})}
        return merged


def save_settings(patch: dict[str, Any]) -> dict[str, Any]:
    current = load_settings()
    for key, value in patch.items():
        if key not in DEFAULT_SETTINGS:
            continue
        if key == "hotkeys" and isinstance(value, dict):
            current["hotkeys"] = {**current["hotkeys"], **value}
        else:
            current[key] = value
    with _lock:
        SETTINGS_PATH.write_text(json.dumps(current, indent=2, ensure_ascii=False), encoding="utf-8")
    return current
