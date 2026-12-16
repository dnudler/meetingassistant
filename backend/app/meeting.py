"""Orquestación de una reunión en vivo."""
from __future__ import annotations

import asyncio
import difflib
import json
import logging
import re
import time
from typing import Callable

import anthropic

from .audio import AudioSource
from .config import load_settings
from .db import Database
from .knowledge import KnowledgeBase
from .llm import Assistant, format_transcript
from .transcriber import Transcriber, TranscriptResult

log = logging.getLogger("meeting")

SPEAKER_NAMES = {"me": "Yo", "them": "Ellos", "typed": "Pregunta escrita"}

_Q_START = re.compile(
    r"^(¿|qu[eé]|c[oó]mo|cu[aá]ndo|d[oó]nde|por qu[eé]|cu[aá]l|cu[aá]les|cu[aá]nt[oa]s?|qui[eé]n|"
    r"podr[ií]as|puede[sn]?|pod[eé]s|tiene[sn]?|ten[eé]s|hay|es posible|existe|me (cont[aá]s|explic[aá]s|dec[ií]s)|"
    r"contame|cu[eé]ntame|expl[ií]ca(me)?|what|how|when|where|why|which|who|whom|whose|could you|can you|would you|"
    r"will you|do you|does|did|is there|are there|is it|are you|have you|tell me|walk me|explain)\b",
    re.IGNORECASE,
)
_Q_ANY = re.compile(r"\?|\b(tell me about|walk me through|contame|cu[eé]ntame|explicame|expl[ií]came)\b", re.IGNORECASE)


def looks_like_question(text: str) -> bool:
    t = text.strip()
    if len(t.split()) < 3:
        return False
    return bool(_Q_ANY.search(t) or _Q_START.search(t))


class MeetingManager:
    def __init__(self, db: Database, kb: KnowledgeBase, broadcast: Callable[[dict], None]):
        self.db = db
        self.kb = kb
        self.broadcast = broadcast  # thread-safe
        self.assistant = Assistant()
        self.transcriber = Transcriber(self._on_transcript, on_status=lambda m: self.broadcast({"type": "status", "message": m}))
        self.loop: asyncio.AbstractEventLoop | None = None
        self.meeting_id: int | None = None
        self.client: dict | None = None
        self.sources: list[AudioSource] = []
        self.mode = load_settings()["trigger_mode"]
        self._answer_task: asyncio.Task | None = None
        self._auto_handle: asyncio.TimerHandle | None = None
        self._level_task: asyncio.Task | None = None
        self._recent_them: list[tuple[float, str]] = []

    # ----------------------------------------------------------------- state
    def state(self) -> dict:
        return {
            "active": self.meeting_id is not None,
            "meeting_id": self.meeting_id,
            "client": self.client,
            "title": (self.db.get_meeting(self.meeting_id) or {}).get("title", "") if self.meeting_id else "",
            "mode": self.mode,
            "whisper_ready": self.transcriber.ready,
            "whisper_device": self.transcriber.device_used,
            "sources": [{"speaker": s.speaker, "device": s.device_name} for s in self.sources],
        }

    def set_mode(self, mode: str) -> None:
        self.mode = "auto" if mode == "auto" else "manual"
        self.broadcast({"type": "mode", "mode": self.mode})

    # ----------------------------------------------------------------- start
    async def start(self, client_id: int, title: str, planned_id: int | None = None) -> dict:
        """Inicia una reunión rápida, o una preparada de antemano si se pasa planned_id."""
        client = self.db.get_client(client_id)
        if not client:
            raise ValueError("Cliente inexistente")
        if planned_id is not None:
            planned = self.db.get_meeting(planned_id)
            if not planned or planned["client_id"] != client_id or planned["status"] != "planned":
                raise ValueError("La reunión preparada no existe o ya se usó")
        if self.meeting_id is not None:
            await self.stop(summarize=True)
        settings = load_settings()

        if not self.transcriber.ready:
            await asyncio.to_thread(self.transcriber.load, settings["whisper_model"], settings["whisper_device"])
        lang = client.get("language") or "auto"
        self.transcriber.language = lang if lang in ("es", "en") else settings["transcription_language"]
        self.transcriber.prompt = f"Reunión con {client['name']}."

        self.client = client
        if planned_id is not None:
            self.db.start_planned(planned_id)
            if title:
                self.db.update_meeting(planned_id, title=title)
            self.meeting_id = planned_id
            self.kb.request_meeting_sync(planned_id)  # por si algún archivo cambió desde que se preparó
        else:
            self.meeting_id = self.db.create_meeting(client_id, title or "")
        self._recent_them.clear()
        self.transcriber.reset_language_history()

        self.sources = []
        errors = []
        if settings["capture_system"]:
            self.sources.append(AudioSource("them", settings["loopback_device"], True, self.transcriber.submit))
        if settings["capture_mic"]:
            self.sources.append(AudioSource("me", settings["mic_device"], False, self.transcriber.submit))
        started = []
        for src in self.sources:
            try:
                src.start()
                started.append(src)
            except Exception as exc:
                log.exception("No se pudo iniciar captura %s", src.speaker)
                errors.append(f"{SPEAKER_NAMES[src.speaker]}: {exc}")
        self.sources = started
        self._level_task = asyncio.create_task(self._levels())
        state = self.state()
        self.broadcast({"type": "meeting_started", **state, "errors": errors})
        return {**state, "errors": errors}

    async def _levels(self):
        while self.meeting_id is not None:
            levels = {s.speaker: round(s.segmenter.level, 2) for s in self.sources if s.segmenter}
            self.broadcast({"type": "levels", "levels": levels})
            await asyncio.sleep(0.2)

    # ------------------------------------------------------------------ stop
    async def stop(self, summarize: bool = True) -> dict | None:
        if self.meeting_id is None:
            return None
        meeting_id, client = self.meeting_id, self.client
        for src in self.sources:
            try:
                src.stop()
            except Exception:
                log.exception("Error deteniendo captura")
        self.sources = []
        await asyncio.to_thread(self.transcriber.wait_idle, 15.0)
        self.meeting_id = None
        self.client = None
        if self._level_task:
            self._level_task.cancel()
        self.db.end_meeting(meeting_id)
        self.broadcast({"type": "meeting_stopped", "meeting_id": meeting_id})
        if summarize and self.db.get_segments(meeting_id):
            asyncio.create_task(self.summarize(meeting_id))
        return {"meeting_id": meeting_id, "client_id": client["id"] if client else None}

    async def summarize(self, meeting_id: int) -> str:
        meeting = self.db.get_meeting(meeting_id)
        client = self.db.get_client(meeting["client_id"]) if meeting else None
        segments = self.db.get_segments(meeting_id)
        if not meeting or not client or not segments:
            return ""
        settings = load_settings()
        self.broadcast({"type": "summary_status", "meeting_id": meeting_id, "state": "working"})
        suggestions = "\n\n".join(
            f"P: {s['question']}\nR: {s['answer']}" for s in self.db.get_suggestions(meeting_id)
        )
        try:
            summary = await self.assistant.summarize(
                model=settings["claude_model"], effort=settings["summary_effort"], client=client,
                transcript=format_transcript(segments, SPEAKER_NAMES), suggestions=suggestions,
                agenda=meeting.get("agenda", ""),
            )
        except anthropic.APIError as exc:
            log.exception("Error generando resumen")
            self.broadcast({"type": "summary_status", "meeting_id": meeting_id, "state": "error", "message": _api_error(exc)})
            return ""
        self.db.set_summary(meeting_id, summary)
        self.broadcast({"type": "summary_status", "meeting_id": meeting_id, "state": "done", "summary": summary})
        return summary

    # ------------------------------------------------------------ transcripts
    def _on_transcript(self, r: TranscriptResult) -> None:
        """Se llama desde el hilo del transcriptor."""
        if self.meeting_id is None or self.loop is None:
            return
        self.loop.call_soon_threadsafe(self._handle_transcript, r)

    def _handle_transcript(self, r: TranscriptResult) -> None:
        if self.meeting_id is None:
            return
        now = time.time()
        self._recent_them = [(t, s) for t, s in self._recent_them if now - t < 20]
        if r.speaker == "me" and self._is_echo(r.text):
            return  # el micrófono captó el audio de los parlantes
        if r.speaker == "them":
            self._recent_them.append((now, r.text))
        seg_id = self.db.add_segment(self.meeting_id, r.speaker, r.text, r.language, r.start_ts)
        self.broadcast({
            "type": "segment", "id": seg_id, "speaker": r.speaker, "text": r.text,
            "language": r.language, "ts": r.start_ts, "is_question": r.speaker == "them" and looks_like_question(r.text),
        })
        if self.mode == "auto" and r.speaker == "them":
            # esperar un momento por si la pregunta sigue en el próximo segmento
            if self._auto_handle:
                self._auto_handle.cancel()
                self._auto_handle = None
            if looks_like_question(r.text):
                self._auto_handle = self.loop.call_later(1.2, lambda: asyncio.ensure_future(self.answer(auto=True)))

    def _is_echo(self, text: str) -> bool:
        norm = text.lower().strip()
        for _, other in self._recent_them:
            if difflib.SequenceMatcher(None, norm, other.lower()).ratio() > 0.7:
                return True
        return False

    # ----------------------------------------------------------------- answer
    async def answer(self, question: str | None = None, client_id: int | None = None, auto: bool = False) -> None:
        if self._answer_task and not self._answer_task.done():
            self._answer_task.cancel()
        self._answer_task = asyncio.create_task(self._answer(question, client_id, auto))

    async def _answer(self, question: str | None, client_id: int | None, auto: bool) -> None:
        settings = load_settings()
        sug_id = f"s{time.time_ns()}"
        meeting_id = self.meeting_id
        client = self.client if meeting_id else self.db.get_client(client_id) if client_id else None
        if not client:
            self.broadcast({"type": "error", "message": "Elegí un cliente o iniciá una reunión para pedir respuestas."})
            return

        self.broadcast({"type": "suggestion_start", "id": sug_id, "auto": auto, "question": question or ""})
        try:
            segments: list[dict] = []
            if meeting_id:
                if not auto:  # incluir lo que se está diciendo en este instante
                    for src in self.sources:
                        if src.segmenter:
                            src.segmenter.flush()
                    await asyncio.to_thread(self.transcriber.wait_idle, 5.0)
                segments = self.db.get_segments(meeting_id)
                if question:
                    self.db.add_segment(meeting_id, "typed", question, "", time.time())
            cutoff = time.time() - 240
            recent = [s for s in segments if s["ts"] >= cutoff][-40:] or segments[-12:]
            transcript = format_transcript(recent, SPEAKER_NAMES)

            if question:
                query = question
            else:
                theirs = [s["text"] for s in recent if s["speaker"] == "them"][-3:]
                query = " ".join(theirs or [s["text"] for s in recent[-3:]])
            if not query.strip():
                self.broadcast({"type": "suggestion_error", "id": sug_id,
                                "message": "Todavía no hay nada transcripto para responder. Escribí la pregunta."})
                return

            meeting = self.db.get_meeting(meeting_id) if meeting_id else None
            hits = await asyncio.to_thread(self.kb.search, client["id"], query, 6, meeting_id)
            sources = [{"n": i, "label": h.source_label, "path": h.path, "scope": h.scope, "text": h.text[:400]}
                       for i, h in enumerate(hits, start=1)]
            self.broadcast({"type": "suggestion_sources", "id": sug_id, "sources": sources})

            summaries = self.db.recent_summaries(client["id"], meeting_id, limit=5)
            answer_lang = settings["answer_language"]  # auto = idioma de la pregunta
            full = []
            async for token in self.assistant.stream_answer(
                model=settings["claude_model"], effort=settings["answer_effort"], client=client,
                meeting=meeting, summaries=summaries, hits=hits, transcript=transcript, typed_question=question,
                answer_language=answer_lang,
            ):
                full.append(token)
                self.broadcast({"type": "suggestion_delta", "id": sug_id, "text": token})
            answer = "".join(full)
            if meeting_id:
                self.db.add_suggestion(meeting_id, question or query, answer, json.dumps(sources, ensure_ascii=False))
            self.broadcast({"type": "suggestion_done", "id": sug_id})
        except asyncio.CancelledError:
            self.broadcast({"type": "suggestion_error", "id": sug_id, "message": "Reemplazada por una pregunta más nueva."})
            raise
        except anthropic.APIError as exc:
            log.exception("Error de la API de Claude")
            self.broadcast({"type": "suggestion_error", "id": sug_id, "message": _api_error(exc)})
        except Exception as exc:
            log.exception("Error generando respuesta")
            self.broadcast({"type": "suggestion_error", "id": sug_id, "message": str(exc)})


def _api_error(exc: anthropic.APIError) -> str:
    if isinstance(exc, anthropic.AuthenticationError):
        return "API key de Claude inválida o ausente (configurá ANTHROPIC_API_KEY)."
    if isinstance(exc, anthropic.RateLimitError):
        return "Límite de uso de la API alcanzado. Probá en unos segundos."
    if isinstance(exc, anthropic.APIConnectionError):
        return "No hay conexión con la API de Claude."
    if isinstance(exc, anthropic.APIStatusError):
        return f"Error de la API ({exc.status_code}): {exc.message}"
    return str(exc)
