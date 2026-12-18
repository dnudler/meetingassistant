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
from .llm import Assistant, format_guide, format_transcript, parse_guide
from .transcriber import Transcriber, TranscriptResult

log = logging.getLogger("meeting")

SPEAKER_NAMES = {"me": "Yo", "them": "Ellos", "typed": "Pregunta escrita"}

# Discovery: cuánto tiene que hablar el cliente antes de sugerir la próxima pregunta (modo Auto)
# y antes de re-evaluar qué preguntas de la guía ya se respondieron
AUTO_NEXT_WORDS = 35
AUTO_NEXT_PAUSE = 3.0
COVERAGE_WORDS = 90
COVERAGE_PAUSE = 4.0
# Preguntas que la IA agrega a la guía a partir de lo que se habla (tope total, para que no se llene de relleno)
EMERGENT_TOPIC = "Surgidas en la reunión"
MAX_EMERGENT = 8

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
        # discovery
        self.kind = "standard"
        self._guide: list[dict] = []
        self._coverage: dict[int, dict] = {}
        self._context: list[str] = []  # lo aprendido en la reunión (útil cuando se llega sin contexto)
        self._words_since_next = 0
        self._words_since_coverage = 0
        self._coverage_handle: asyncio.TimerHandle | None = None
        self._coverage_task: asyncio.Task | None = None

    # ----------------------------------------------------------------- state
    def state(self) -> dict:
        return {
            "active": self.meeting_id is not None,
            "meeting_id": self.meeting_id,
            "client": self.client,
            "title": (self.db.get_meeting(self.meeting_id) or {}).get("title", "") if self.meeting_id else "",
            "mode": self.mode,
            "kind": self.kind,
            "whisper_ready": self.transcriber.ready,
            "whisper_device": self.transcriber.device_used,
            "sources": [{"speaker": s.speaker, "device": s.device_name} for s in self.sources],
        }

    def set_mode(self, mode: str) -> None:
        self.mode = "auto" if mode == "auto" else "manual"
        self.broadcast({"type": "mode", "mode": self.mode})

    # ----------------------------------------------------------------- start
    async def start(self, client_id: int, title: str, planned_id: int | None = None, kind: str = "standard") -> dict:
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
            self.meeting_id = self.db.create_meeting(client_id, title or "", kind=kind if kind == "discovery" else "standard")
        self._recent_them.clear()
        self._load_discovery()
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
        if self.kind == "discovery":
            self._broadcast_coverage()
        return {**state, "errors": errors}

    def _load_discovery(self) -> None:
        meeting = self.db.get_meeting(self.meeting_id) or {}
        self.kind = meeting.get("kind") or "standard"
        self._guide = parse_guide(meeting.get("questions", "")) if self.kind == "discovery" else []
        self._coverage = {}
        self._context = []
        try:
            saved = json.loads(meeting.get("coverage") or "[]")
            if isinstance(saved, list):  # formato anterior: solo la lista de preguntas
                saved = {"items": saved}
            for c in saved.get("items", []):
                self._coverage[int(c["n"])] = c
            self._context = [str(x) for x in saved.get("context", [])]
        except (ValueError, KeyError, TypeError, AttributeError):
            pass
        self._words_since_next = 0
        self._words_since_coverage = 0

    def coverage_items(self) -> list[dict]:
        return [{**it, "status": (self._coverage.get(it["n"]) or {}).get("status", "pending"),
                 "note": (self._coverage.get(it["n"]) or {}).get("note", "")} for it in self._guide]

    def _broadcast_coverage(self, state: str = "idle") -> None:
        self.broadcast({"type": "coverage", "meeting_id": self.meeting_id, "items": self.coverage_items(),
                        "context": self._context, "state": state})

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
        self.kind = "standard"
        for h in (self._auto_handle, self._coverage_handle):
            if h:
                h.cancel()
        self._auto_handle = self._coverage_handle = None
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
        discovery = meeting.get("kind") == "discovery"
        guide = format_guide(parse_guide(meeting.get("questions", ""))) if discovery else ""
        try:
            summary = await self.assistant.summarize(
                model=settings["claude_model"], effort=settings["summary_effort"], client=client,
                transcript=format_transcript(segments, SPEAKER_NAMES), suggestions=suggestions,
                agenda=meeting.get("agenda", ""), discovery=discovery, guide=guide,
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
        if self.kind == "discovery":
            self._discovery_segment(r)
            return
        if self.mode == "auto" and r.speaker == "them":
            # esperar un momento por si la pregunta sigue en el próximo segmento
            if self._auto_handle:
                self._auto_handle.cancel()
                self._auto_handle = None
            if looks_like_question(r.text):
                self._auto_handle = self.loop.call_later(1.2, lambda: asyncio.ensure_future(self.answer(auto=True)))

    def _discovery_segment(self, r: TranscriptResult) -> None:
        """Discovery: el usuario pregunta. Auto = sugerir la próxima pregunta cuando el cliente terminó de hablar."""
        if self._auto_handle:
            self._auto_handle.cancel()
            self._auto_handle = None
        if r.speaker == "me":
            self._words_since_next = 0  # el usuario ya está preguntando / hablando
        elif r.speaker == "them":
            words = len(r.text.split())
            self._words_since_next += words
            self._words_since_coverage += words
            if self.mode == "auto" and self._words_since_next >= AUTO_NEXT_WORDS:
                self._auto_handle = self.loop.call_later(
                    AUTO_NEXT_PAUSE, lambda: asyncio.ensure_future(self.next_question(auto=True)))
        if self._words_since_coverage >= COVERAGE_WORDS:
            if self._coverage_handle:
                self._coverage_handle.cancel()
            self._coverage_handle = self.loop.call_later(COVERAGE_PAUSE, self.refresh_coverage)

    # --------------------------------------------------------------- coverage
    def refresh_coverage(self) -> None:
        """Re-evalúa en segundo plano qué preguntas de la guía ya se respondieron."""
        self._coverage_handle = None
        if self.meeting_id is None or self.kind != "discovery":
            return
        if self._coverage_task and not self._coverage_task.done():
            return  # ya hay una en curso; la próxima se dispara con más transcripción
        self._words_since_coverage = 0
        self._coverage_task = asyncio.create_task(self._refresh_coverage(self.meeting_id))

    async def _refresh_coverage(self, meeting_id: int) -> None:
        segments = self.db.get_segments(meeting_id)
        if not segments:
            return
        self._broadcast_coverage("working")
        try:
            result = await self.assistant.track_coverage(
                model=load_settings()["claude_model"], guide=format_guide(self._guide) if self._guide else "",
                transcript=format_transcript(segments, SPEAKER_NAMES),
            )
        except anthropic.APIError as exc:
            log.exception("Error evaluando la guía de discovery")
            if self.meeting_id == meeting_id:
                self._broadcast_coverage("idle")
                self.broadcast({"type": "error", "message": "Guía de preguntas: " + _api_error(exc)})
            return
        if self.meeting_id != meeting_id:
            return
        if not result:
            self._broadcast_coverage("idle")
            return
        self._context = [str(x).strip() for x in result.get("context", []) if str(x).strip()][:12]
        valid = {it["n"] for it in self._guide}
        for c in result.get("items", []):
            if c.get("n") in valid and c.get("status") in ("pending", "partial", "covered"):
                prev = self._coverage.get(c["n"])
                # una pregunta marcada a mano como respondida no vuelve atrás
                if prev and prev.get("manual") and prev.get("status") == "covered":
                    continue
                self._coverage[c["n"]] = {"n": c["n"], "status": c["status"], "note": (c.get("note") or "").strip()}
        self._save_coverage()
        if not self._add_emergent(result.get("new_questions") or []):
            self._broadcast_coverage()

    def _add_emergent(self, proposals: list) -> bool:
        """Agrega a la guía las preguntas que surgieron en la conversación. True si cambió la guía."""
        emergent = sum(1 for it in self._guide if it["topic"] == EMERGENT_TOPIC)
        existing = [it["text"].lower() for it in self._guide]
        new = []
        for q in proposals:
            q = " ".join(str(q).split())
            if len(q) < 8 or emergent + len(new) >= MAX_EMERGENT:
                continue
            low = q.lower()
            if any(difflib.SequenceMatcher(None, low, e).ratio() > 0.75 for e in existing):
                continue
            existing.append(low)
            new.append(q)
        if not new:
            return False
        text = (self.db.get_meeting(self.meeting_id) or {}).get("questions", "").rstrip()
        headers = [l.strip() for l in text.splitlines() if l.strip().startswith("#")]
        if not headers or headers[-1].lstrip("#").strip() != EMERGENT_TOPIC:
            text += ("\n\n" if text else "") + f"# {EMERGENT_TOPIC}"
        text += "".join(f"\n- {q}" for q in new)
        self.db.update_meeting(self.meeting_id, questions=text)
        self.set_questions(text)  # re-parsea conservando el estado de las preguntas existentes
        self.broadcast({"type": "guide_added", "meeting_id": self.meeting_id, "questions": new, "text": text})
        return True

    def _save_coverage(self) -> None:
        if self.meeting_id is not None:
            self.db.update_meeting(self.meeting_id, coverage=json.dumps(
                {"items": list(self._coverage.values()), "context": self._context}, ensure_ascii=False))

    def set_coverage(self, n: int, status: str) -> None:
        """Marca a mano una pregunta (p. ej. respondida, o vuelta a pendiente)."""
        if self.meeting_id is None or status not in ("pending", "partial", "covered"):
            return
        prev = self._coverage.get(n) or {}
        self._coverage[n] = {"n": n, "status": status, "note": prev.get("note", ""), "manual": True}
        self._save_coverage()
        self._broadcast_coverage()

    def set_questions(self, questions: str) -> None:
        """La guía se editó durante la reunión: re-parsear y conservar el estado por texto de pregunta."""
        if self.meeting_id is None or self.kind != "discovery":
            return
        old = {it["text"]: self._coverage.get(it["n"]) for it in self._guide}
        self._guide = parse_guide(questions)
        self._coverage = {}
        for it in self._guide:
            c = old.get(it["text"])
            if c:
                self._coverage[it["n"]] = {**c, "n": it["n"]}
        self._save_coverage()
        self._broadcast_coverage()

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

    # ---------------------------------------------------------- next question
    async def next_question(self, focus: str | None = None, auto: bool = False) -> None:
        """Discovery: sugerir la mejor próxima pregunta (o cómo formular la que el usuario quiere hacer)."""
        if self._answer_task and not self._answer_task.done():
            if auto:
                return  # no pisar una sugerencia en curso con una automática
            self._answer_task.cancel()
        self._words_since_next = 0
        self._answer_task = asyncio.create_task(self._next_question(focus, auto))

    async def _next_question(self, focus: str | None, auto: bool) -> None:
        settings = load_settings()
        sug_id = f"s{time.time_ns()}"
        meeting_id, client = self.meeting_id, self.client
        if not meeting_id or not client:
            self.broadcast({"type": "error", "message": "Iniciá una reunión de discovery para pedir preguntas."})
            return
        self.broadcast({"type": "suggestion_start", "id": sug_id, "auto": auto, "question": focus or "",
                        "kind": "question"})
        try:
            if not auto:
                for src in self.sources:
                    if src.segmenter:
                        src.segmenter.flush()
                await asyncio.to_thread(self.transcriber.wait_idle, 5.0)
            segments = self.db.get_segments(meeting_id)
            cutoff = time.time() - 480  # discovery: más contexto (8 min) para no repetir preguntas
            recent = [s for s in segments if s["ts"] >= cutoff][-70:] or segments[-20:]
            transcript = format_transcript(recent, SPEAKER_NAMES)
            theirs = [s["text"] for s in recent if s["speaker"] == "them"][-3:]
            query = focus or " ".join(theirs) or (self.db.get_meeting(meeting_id) or {}).get("agenda", "")
            hits = await asyncio.to_thread(self.kb.search, client["id"], query, 4, meeting_id) if query.strip() else []
            sources = [{"n": i, "label": h.source_label, "path": h.path, "scope": h.scope, "text": h.text[:400]}
                       for i, h in enumerate(hits, start=1)]
            self.broadcast({"type": "suggestion_sources", "id": sug_id, "sources": sources})
            # la cobertura se actualiza en paralelo si hay transcripción nueva; se usa la última conocida
            if self._words_since_coverage >= 25:
                self.refresh_coverage()
            full = []
            async for token in self.assistant.stream_next_question(
                model=settings["claude_model"], effort=settings["answer_effort"], client=client,
                meeting=self.db.get_meeting(meeting_id),
                summaries=self.db.recent_summaries(client["id"], meeting_id, limit=5), hits=hits,
                transcript=transcript, guide=format_guide(self._guide, self._coverage) if self._guide else "",
                focus=focus, language=settings["answer_language"], known=self._context,
            ):
                full.append(token)
                self.broadcast({"type": "suggestion_delta", "id": sug_id, "text": token})
            self.db.add_suggestion(meeting_id, f"[Próxima pregunta] {focus or ''}".strip(), "".join(full),
                                   json.dumps(sources, ensure_ascii=False))
            self.broadcast({"type": "suggestion_done", "id": sug_id})
        except asyncio.CancelledError:
            self.broadcast({"type": "suggestion_error", "id": sug_id, "message": "Reemplazada por un pedido más nuevo."})
            raise
        except anthropic.APIError as exc:
            log.exception("Error de la API de Claude")
            self.broadcast({"type": "suggestion_error", "id": sug_id, "message": _api_error(exc)})
        except Exception as exc:
            log.exception("Error sugiriendo pregunta")
            self.broadcast({"type": "suggestion_error", "id": sug_id, "message": str(exc)})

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
