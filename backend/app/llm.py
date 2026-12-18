"""Generación de respuestas sugeridas y resúmenes con la API de Claude."""
from __future__ import annotations

import datetime as dt
import json
import logging
import re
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


# ------------------------------------------------------------------ discovery
NEXT_QUESTION_SYSTEM = """Sos un asistente de reuniones de DISCOVERY en tiempo real. En esta reunión el usuario es quien \
pregunta: quiere entender a fondo la situación, los problemas, las necesidades y el contexto del cliente. Tu trabajo es \
sugerirle la MEJOR PRÓXIMA PREGUNTA para hacer ahora mismo.

Cómo elegir la pregunta:
- Si todavía se sabe poco (no hay guía, el objetivo es vago o "lo que sabemos" casi vacío), primero ORIENTATE: \
pedí el contexto general (de dónde viene la reunión, qué quieren lograr, quién es quién), y pedí que expliquen \
cualquier sigla, sistema, producto o nombre que no esté claro. Nunca hagas como que sabés qué es algo que no se explicó. \
Una buena apertura sin contexto encuadra y pide la historia ("Antes de entrar en detalle, ¿me contás un poco el \
contexto de…?").
- Mirá lo último que dijo el cliente. Si quedó vago, general o interesante sin profundizar (un problema sin impacto, \
un "depende", un "a veces", un número sin contexto, un nombre nuevo), lo mejor suele ser una REPREGUNTA que profundice: \
pedir un ejemplo concreto, cuantificar (cuánto, cada cuánto, cuánto cuesta), el porqué, quién más está involucrado, \
qué pasa hoy y qué pasaría si no se resuelve.
- Si el tema actual ya está bien cubierto, proponé la pregunta pendiente más importante de la guía, con una transición \
natural desde lo que se está hablando.
- Nunca sugieras algo que ya respondieron (revisá la transcripción y el estado de la guía).
- Preguntas abiertas, una sola cosa por vez, neutrales (no sugieras la respuesta), cortas y fáciles de decir en voz alta.
- Usá los documentos solo para hacer preguntas más informadas (mencionar algo que ya sabés del cliente); no los cites \
como respuesta.
- Escribí la pregunta en el idioma de la conversación (español o inglés), salvo que se indique otro. Si todavía no \
hay transcripción, usá el idioma del título de la reunión. Las líneas "↪" y "Por qué" pueden ir en español.
- Si hay instrucciones específicas de esta reunión, seguilas con prioridad.

Formato exacto (markdown, sin encabezados extra):
**🎯** <la pregunta para decir ahora, tal cual>

**↪** <una alternativa o repregunta de respaldo, en una línea>

_Por qué:_ <media línea: qué hueco cubre (p. ej. "profundiza el dolor de facturación" o "pendiente #4: presupuesto")>"""

COVERAGE_SYSTEM = """Analizás una reunión de discovery en curso. Te doy la guía de preguntas que el usuario quiere \
responder (puede no haber guía) y la transcripción.

1) "context": lo que ya se sabe gracias a la reunión, para alguien que llegó sin ningún contexto. Hasta 12 viñetas \
cortas (máx. ~20 palabras cada una), en el idioma de la reunión, de lo más importante a lo menos: quién es quién \
(nombres, roles, empresas), de qué se trata el proyecto o la integración, qué significan las siglas, sistemas y \
productos mencionados, cifras, plazos y restricciones. Solo lo que se dijo; si algo es ambiguo, aclaralo con "(a \
confirmar)". Si todavía no hay nada útil, devolvé una lista vacía.

2) "items": para CADA pregunta de la guía (lista vacía si no hay guía), decidí su estado según lo que el CLIENTE ("Ellos") dijo:
- "covered": el cliente ya dio una respuesta suficiente y concreta.
- "partial": se tocó el tema pero falta algo importante (falta un dato, quedó vago, contradictorio).
- "pending": todavía no se habló.
En "note" escribí, en el idioma de la reunión y en una línea corta (máx. ~20 palabras), lo que respondieron \
(para covered/partial) o qué falta (partial). Para pending, dejá note vacío. Sé fiel a la transcripción: no inventes.

3) "new_questions": hasta 2 preguntas NUEVAS que surgen de lo que se dijo y que valga la pena agregar a la guía \
(p. ej. detalles de un sistema, proceso, problema, plazo o persona que apareció en la conversación). Solo si son \
importantes para el objetivo, no están ya en la guía (ni dichas de otra forma) y todavía no se respondieron. \
Abiertas, cortas, una cosa por vez, en el idioma de la guía (o de la reunión si no hay guía). Si no hay nada \
importante, devolvé una lista vacía: es mejor no agregar que agregar relleno."""

GUIDE_SYSTEM = """Ayudás a preparar una reunión de DISCOVERY: una reunión donde el usuario hace las preguntas para \
entender a fondo la situación del cliente (procesos actuales, problemas, impacto, objetivos, restricciones, \
stakeholders, proceso de decisión, presupuesto, tiempos, criterios de éxito). Armá una guía de preguntas concreta para \
el objetivo dado.

Si hay poco contexto (por ejemplo, solo un título como "3G Integration Conversation and Discovery"):
- NO supongas qué significan las siglas, nombres, productos o sistemas del título: pueden ser una empresa, un producto \
o algo interno. Convertí cada término desconocido en una pregunta ("¿Qué es exactamente 3G para ustedes y qué rol \
cumple?").
- El primer tema es de ORIENTACIÓN: quiénes participan y qué rol tienen, cómo surgió la reunión y por qué ahora, \
qué esperan llevarse de ella, y qué se habló antes (si hubo algo).
- Después, preguntas genéricas pero útiles para el tipo de reunión que sugiere el título (p. ej., para una \
integración: qué sistemas hay que conectar, qué datos y en qué dirección, volumen y frecuencia, APIs/formatos \
disponibles, autenticación y seguridad, entornos de prueba, responsables técnicos, plazos, criterios de éxito).

Reglas:
- Usá lo que ya se sabe (notas del cliente, reuniones anteriores, documentos) para NO preguntar lo que ya se sabe y para \
hacer preguntas más específicas. Si una reunión anterior dejó preguntas abiertas, incluilas.
- Entre 10 y 18 preguntas, abiertas y concretas, agrupadas en 3-6 temas, ordenadas de lo general a lo específico \
(lo sensible, como presupuesto, hacia el final).
- Escribí en el idioma en que se va a hacer la reunión (si no está claro, español).
- Formato EXACTO, solo texto plano, sin nada antes ni después:
# Tema
- Pregunta
- Pregunta
# Otro tema
- Pregunta"""

DISCOVERY_SUMMARY_SYSTEM = """Sos un asistente que resume reuniones de DISCOVERY (el usuario hacía las preguntas para \
entender la situación del cliente). Escribí el resumen en el idioma predominante de la reunión. Sé fiel a la \
transcripción: no inventes nada; si algo no se habló, no lo completes. Usá este formato markdown:

## Resumen
(3-5 oraciones: situación del cliente y qué buscan)

## Hallazgos por pregunta
- **<pregunta de la guía>**: lo que respondieron (o "Sin respuesta")
(solo si hay guía de preguntas; si no, omití esta sección)

## Problemas y necesidades
- problema — impacto/cuantificación si la dieron

## Situación actual
- procesos, herramientas, equipos, volúmenes

## Requisitos y criterios de éxito
- ...

## Stakeholders y proceso de decisión
- quién decide, quién influye, cómo compran

## Presupuesto y tiempos
- ... (o "No se habló")

## Riesgos, objeciones y señales
- ...

## Preguntas sin responder (para la próxima reunión)
- ...

## Próximos pasos
- [Responsable] tarea — fecha si se mencionó

## Para recordar sobre el cliente
- preferencias, preocupaciones, datos de contexto útiles para futuras reuniones"""

COVERAGE_SCHEMA = {
    "type": "object",
    "properties": {
        "context": {"type": "array", "items": {"type": "string"}},
        "new_questions": {"type": "array", "items": {"type": "string"}},
        "items": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "n": {"type": "integer"},
                    "status": {"type": "string", "enum": ["pending", "partial", "covered"]},
                    "note": {"type": "string"},
                },
                "required": ["n", "status", "note"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["context", "items", "new_questions"],
    "additionalProperties": False,
}

_BULLET = re.compile(r"^\s*(?:[-*•·]|\d+[.)]|\[\s?\])\s*")


def parse_guide(text: str) -> list[dict]:
    """Guía de preguntas en texto -> [{n, topic, text}]. '# Tema' o 'Tema:' (sin '?') abren un tema."""
    items: list[dict] = []
    topic = ""
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("#"):
            topic = line.lstrip("#").strip()
            continue
        body = _BULLET.sub("", line).strip()
        if not body:
            continue
        if body.endswith(":") and "?" not in body and not _BULLET.match(line):
            topic = body.rstrip(":").strip()
            continue
        items.append({"n": len(items) + 1, "topic": topic, "text": body})
    return items


def format_guide(items: list[dict], coverage: dict[int, dict] | None = None) -> str:
    label = {"covered": "RESPONDIDA", "partial": "PARCIAL", "pending": "PENDIENTE"}
    lines, topic = [], None
    for it in items:
        if it["topic"] != topic:
            topic = it["topic"]
            if topic:
                lines.append(f"## {topic}")
        line = f"{it['n']}. {it['text']}"
        if coverage is not None:
            c = coverage.get(it["n"]) or {}
            line += f"  [{label.get(c.get('status', 'pending'), 'PENDIENTE')}]"
            if c.get("note"):
                line += f" — {c['note']}"
        lines.append(line)
    return "\n".join(lines)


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
                        agenda: str = "", discovery: bool = False, guide: str = "") -> str:
        content = (
            f"Cliente: {client['name']}\n\n"
            + (f"<guia_de_preguntas>\n{guide}\n</guia_de_preguntas>\n\n" if discovery and guide.strip() else "")
            + (f"<objetivo_y_agenda_previstos>\n{agenda}\n</objetivo_y_agenda_previstos>\n"
               + ("" if discovery else "Indicá también qué puntos de la agenda se cubrieron y cuáles quedaron pendientes.\n")
               + "\n" if agenda.strip() else "")
            + f"<transcripcion>\n{transcript}\n</transcripcion>"
            + (f"\n\n<sugerencias_de_la_ia_durante_la_reunion>\n{suggestions}\n</sugerencias_de_la_ia_durante_la_reunion>"
               if suggestions else "")
        )
        async with self.client.beta.messages.stream(
            model=model,
            max_tokens=16000,
            system=DISCOVERY_SUMMARY_SYSTEM if discovery else SUMMARY_SYSTEM,
            output_config={"effort": effort},
            messages=[{"role": "user", "content": content}],
            **self._extra(model),
        ) as stream:
            final = await stream.get_final_message()
        if final.stop_reason == "refusal":
            return ""
        return "".join(b.text for b in final.content if b.type == "text").strip()

    # -------------------------------------------------------------- discovery
    def _docs_block(self, hits: list[Hit]) -> str:
        scope_label = {"reunion": "documento de esta reunión", "cliente": "documento del cliente", "global": "documento general"}
        return "\n\n".join(
            f"[{i}] {h.source_label} ({scope_label.get(h.scope, h.scope)})\n{h.text}"
            for i, h in enumerate(hits, start=1)
        ) or "(No se encontraron documentos relevantes.)"

    async def stream_next_question(
        self,
        *,
        model: str,
        effort: str,
        client: dict,
        meeting: dict | None,
        summaries: list[dict],
        hits: list[Hit],
        transcript: str,
        guide: str,
        focus: str | None,
        language: str,
        known: list[str] | None = None,
    ) -> AsyncIterator[str]:
        user_parts = [
            f"<documentos>\n{self._docs_block(hits)}\n</documentos>",
            "<lo_que_sabemos_hasta_ahora>\n"
            + ("\n".join(f"- {k}" for k in known) if known else "(casi nada todavía)")
            + "\n</lo_que_sabemos_hasta_ahora>",
            f"<guia_de_preguntas_y_estado>\n{guide or '(sin guía: elegí vos los temas típicos de un discovery)'}\n"
            "</guia_de_preguntas_y_estado>",
            f"<transcripcion_reciente>\n{transcript or '(sin transcripción todavía: sugerí una buena pregunta de apertura)'}\n"
            "</transcripcion_reciente>",
        ]
        if focus:
            user_parts.append(f"<pedido_del_usuario>\n{focus}\n</pedido_del_usuario>\n"
                              "El usuario quiere preguntar sobre esto: sugerí cómo formularlo bien.")
        else:
            user_parts.append("Sugerí la mejor próxima pregunta para hacer ahora.")
        if language in ("es", "en"):
            user_parts.append(f"Escribí la pregunta en {'español' if language == 'es' else 'inglés'}.")
        system = [
            {"type": "text", "text": NEXT_QUESTION_SYSTEM},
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
                yield "\n\n_(El modelo no pudo sugerir una pregunta.)_"

    async def track_coverage(self, *, model: str, guide: str, transcript: str) -> dict:
        """Lo aprendido hasta ahora y el estado de cada pregunta. Devuelve {context: [str], items: [{n, status, note}]}."""
        content = (f"<guia_de_preguntas>\n{guide or '(sin guía)'}\n</guia_de_preguntas>\n\n"
                   f"<transcripcion>\n{transcript}\n</transcripcion>")
        async with self.client.beta.messages.stream(
            model=model,
            max_tokens=8000,
            system=COVERAGE_SYSTEM,
            output_config={"effort": "low", "format": {"type": "json_schema", "schema": COVERAGE_SCHEMA}},
            messages=[{"role": "user", "content": content}],
            **self._extra(model),
        ) as stream:
            final = await stream.get_final_message()
        if final.stop_reason in ("refusal", "max_tokens"):
            return {}
        text = "".join(b.text for b in final.content if b.type == "text")
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            log.warning("Cobertura: JSON inválido")
            return {}

    async def generate_guide(self, *, model: str, effort: str, client: dict, meeting: dict, summaries: list[dict],
                             hits: list[Hit]) -> str:
        content = (
            f"<documentos>\n{self._docs_block(hits)}\n</documentos>\n\n"
            + (f"<guia_actual_del_usuario>\n{meeting['questions'].strip()}\n</guia_actual_del_usuario>\n"
               "Mejorá y completá esta guía: conservá las preguntas del usuario (podés reformularlas o moverlas de tema) "
               "y agregá las que falten.\n\n" if meeting.get("questions", "").strip() else "")
            + "Armá la guía de preguntas para esta reunión de discovery."
        )
        system = [
            {"type": "text", "text": GUIDE_SYSTEM},
            {"type": "text", "text": self._client_context(client, summaries, meeting)},
        ]
        async with self.client.beta.messages.stream(
            model=model,
            max_tokens=16000,
            system=system,
            output_config={"effort": effort},
            messages=[{"role": "user", "content": content}],
            **self._extra(model),
        ) as stream:
            final = await stream.get_final_message()
        if final.stop_reason == "refusal":
            return ""
        return "".join(b.text for b in final.content if b.type == "text").strip()
