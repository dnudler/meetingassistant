"""Generación de respuestas sugeridas y resúmenes con la API de Claude."""
from __future__ import annotations

import datetime as dt
import logging
from typing import AsyncIterator

import anthropic

from .knowledge import Hit

log = logging.getLogger("llm")

FALLBACK_BETA = "server-side-fallback-2026-07-01"
# Modelos que aceptan el fallback del lado del servidor ante un rechazo de seguridad
_FALLBACK_MODELS = ("claude-opus-5-5", "claude-opus-5", "claude-sonnet-5-5", "claude-fable-5-1", "claude-fable-5-2")

ANSWER_SYSTEM = """Sos un asistente de reuniones en tiempo real. El usuario está en una reunión (en vivo) con un cliente y \
necesita ayuda para responder lo que le preguntan, apoyándose en SUS documentos locales.

Cómo responder:
- Identificá la pregunta o pedido más reciente dirigido al usuario en la transcripción (o usá la pregunta escrita, si la hay).
- Respondé en el idioma de la pregunta (español o inglés), salvo que se indique otro idioma.
- La respuesta se lee de reojo mientras se habla: breve, concreta, en primera persona, lista para decir en voz alta.
- Basate en los documentos provistos y citá la fuente con [n]. Nunca inventes cifras, precios, fechas, nombres ni compromisos.
- Si los documentos no cubren la pregunta, decilo explícitamente ("No está en tus documentos") y sugerí una respuesta \
prudente o una forma de ganar tiempo (p. ej. ofrecer confirmarlo después).
- Respetá las instrucciones específicas del cliente.
- Si hay un objetivo/agenda de la reunión, tenelo en cuenta para orientar la respuesta hacia ese objetivo.
- Si hay instrucciones específicas de esta reunión, seguilas con prioridad: ante un conflicto, prevalecen sobre las \
instrucciones del cliente y sobre este formato (idioma, extensión, tono, temas a evitar). Lo único que nunca cambia es \
no inventar datos.

Formato exacto (markdown, sin encabezados extra):
**❓** <la pregunta tal como la entendiste, en una línea>

**💬** <respuesta para decir, 1-3 oraciones>

- <dato de apoyo clave> [n]
- <otro dato útil, solo si aporta> [n]
(como máximo 4 viñetas; omitilas si no hacen falta)"""

SUMMARY_SYSTEM = """Sos un asistente que resume reuniones con clientes. Escribí el resumen en el idioma predominante \
de la reunión. Sé fiel a la transcripción: no inventes nada. Usá este formato markdown:

## Resumen
(3-5 oraciones)

## Puntos clave
- ...

## Decisiones
- ... (o "Ninguna")

## Próximos pasos
- [Responsable] tarea — fecha si se mencionó

## Preguntas abiertas
- ...

## Para recordar sobre el cliente
- preferencias, preocupaciones, datos de contexto útiles para futuras reuniones"""


def _fmt_ts(ts: float) -> str:
    return dt.datetime.fromtimestamp(ts).strftime("%H:%M:%S")


def format_transcript(segments: list[dict], speaker_names: dict[str, str]) -> str:
    lines = []
    for s in segments:
        who = speaker_names.get(s["speaker"], s["speaker"])
        lines.append(f"[{_fmt_ts(s['ts'])}] {who}: {s['text']}")
    return "\n".join(lines)


class Assistant:
    def __init__(self):
        self._client: anthropic.AsyncAnthropic | None = None

    @property
    def client(self) -> anthropic.AsyncAnthropic:
        if self._client is None:
            self._client = anthropic.AsyncAnthropic()
        return self._client

    def _extra(self, model: str) -> dict:
        if model in _FALLBACK_MODELS:
            return {"betas": [FALLBACK_BETA], "fallbacks": "default"}
        return {}

    # ----------------------------------------------------------------- answer
    def _client_context(self, client: dict, summaries: list[dict], meeting: dict | None = None) -> str:
        parts = [f"Cliente: {client['name']}"]
        if client.get("notes", "").strip():
            parts.append(f"Instrucciones y contexto del cliente (definidos por el usuario):\n{client['notes'].strip()}")
        if meeting and (meeting.get("title") or meeting.get("agenda", "").strip()):
            parts.append(
                "Reunión actual (preparada por el usuario):\n"
                + (f"Título: {meeting['title']}\n" if meeting.get("title") else "")
                + (f"Objetivo y agenda:\n{meeting['agenda'].strip()}" if meeting.get("agenda", "").strip() else "")
            )
        if meeting and meeting.get("instructions", "").strip():
            parts.append(
                "INSTRUCCIONES ESPECÍFICAS DE ESTA REUNIÓN (prioridad máxima, definidas por el usuario):\n"
                + meeting["instructions"].strip()
            )
        if summaries:
            hist = "\n\n".join(
                f"### Reunión del {dt.datetime.fromtimestamp(m['started_at']).strftime('%d/%m/%Y')}"
                f"{' — ' + m['title'] if m['title'] else ''}\n{m['summary']}"
                for m in summaries
            )
            parts.append(f"Resúmenes de reuniones anteriores con este cliente (más reciente primero):\n{hist}")
        return "\n\n".join(parts)

    async def stream_answer(
        self,
        *,
        model: str,
        effort: str,
        client: dict,
        meeting: dict | None,
        summaries: list[dict],
        hits: list[Hit],
        transcript: str,
        typed_question: str | None,
        answer_language: str,
    ) -> AsyncIterator[str]:
        scope_label = {"reunion": "documento de esta reunión", "cliente": "documento del cliente", "global": "documento general"}
        docs = "\n\n".join(
            f"[{i}] {h.source_label} ({scope_label.get(h.scope, h.scope)})\n{h.text}"
            for i, h in enumerate(hits, start=1)
        ) or "(No se encontraron documentos relevantes.)"

        user_parts = [f"<documentos>\n{docs}\n</documentos>"]
        user_parts.append(f"<transcripcion_reciente>\n{transcript or '(sin transcripción todavía)'}\n</transcripcion_reciente>")
        if typed_question:
            user_parts.append(f"<pregunta_escrita>\n{typed_question}\n</pregunta_escrita>")
            user_parts.append("Respondé la pregunta escrita, usando la transcripción solo como contexto.")
        else:
            user_parts.append("Respondé la pregunta o pedido más reciente que le hicieron al usuario.")
        if answer_language in ("es", "en"):
            user_parts.append(f"Respondé en {'español' if answer_language == 'es' else 'inglés'}.")

        system = [
            {"type": "text", "text": ANSWER_SYSTEM},
            # contexto estable del cliente: se cachea entre preguntas de la misma reunión
            {"type": "text", "text": self._client_context(client, summaries, meeting), "cache_control": {"type": "ephemeral"}},
        ]
        async with self.client.beta.messages.stream(
            model=model,
            max_tokens=4000,
            system=system,
            output_config={"effort": effort},
            messages=[{"role": "user", "content": "\n\n".join(user_parts)}],
            **self._extra(model),
        ) as stream:
            async for text in stream.text_stream:
                yield text
            final = await stream.get_final_message()
            if final.stop_reason == "refusal":
                yield "\n\n_(El modelo no pudo responder esta consulta.)_"

    # ---------------------------------------------------------------- summary
    async def summarize(self, *, model: str, effort: str, client: dict, transcript: str, suggestions: str,
                        agenda: str = "") -> str:
        content = (
            f"Cliente: {client['name']}\n\n"
            + (f"<objetivo_y_agenda_previstos>\n{agenda}\n</objetivo_y_agenda_previstos>\n"
               "Indicá también qué puntos de la agenda se cubrieron y cuáles quedaron pendientes.\n\n" if agenda.strip() else "")
            + f"<transcripcion>\n{transcript}\n</transcripcion>"
            + (f"\n\n<respuestas_sugeridas_durante_la_reunion>\n{suggestions}\n</respuestas_sugeridas_durante_la_reunion>"
               if suggestions else "")
        )
        async with self.client.beta.messages.stream(
            model=model,
            max_tokens=16000,
            system=SUMMARY_SYSTEM,
            output_config={"effort": effort},
            messages=[{"role": "user", "content": content}],
            **self._extra(model),
        ) as stream:
            final = await stream.get_final_message()
        if final.stop_reason == "refusal":
            return ""
        return "".join(b.text for b in final.content if b.type == "text").strip()
