"""API local (FastAPI) que usa la app de escritorio. Solo escucha en 127.0.0.1."""
from __future__ import annotations

import asyncio
import logging
import os
import threading

try:  # usar el almacén de certificados de Windows (proxies/antivirus que interceptan HTTPS)
    import truststore

    truststore.inject_into_ssl()
except Exception:
    pass

import anthropic
from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

from . import audio
from .config import DATA_DIR, load_settings, save_settings
from .db import Database
from .knowledge import KnowledgeBase
from .meeting import MeetingManager
from .meeting import _api_error as api_error

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
log = logging.getLogger("api")

app = FastAPI(title="Meeting Assistant")
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])


# ----------------------------------------------------------------- broadcast
class Hub:
    def __init__(self):
        self.sockets: set[WebSocket] = set()
        self.loop: asyncio.AbstractEventLoop | None = None

    async def _send_all(self, event: dict):
        dead = []
        for ws in list(self.sockets):
            try:
                await ws.send_json(event)
            except Exception:
                dead.append(ws)
        for ws in dead:
            self.sockets.discard(ws)

    def publish(self, event: dict) -> None:
        """Thread-safe: se puede llamar desde cualquier hilo."""
        if self.loop is None:
            return
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is self.loop:
            self.loop.create_task(self._send_all(event))
        else:
            asyncio.run_coroutine_threadsafe(self._send_all(event), self.loop)


hub = Hub()
db = Database()
kb = KnowledgeBase(db, notify=hub.publish)
meetings = MeetingManager(db, kb, hub.publish)


def _sync_all_folders() -> None:
    settings = load_settings()
    folders = [(None, settings["global_docs_folder"])] + [(c["id"], c["folder"]) for c in db.list_clients()]
    for client_id, folder in folders:
        kb.request_sync(client_id, folder)
        kb.watch(client_id, folder)


@app.on_event("startup")
async def startup():
    hub.loop = asyncio.get_running_loop()
    meetings.loop = hub.loop
    _sync_all_folders()
    settings = load_settings()

    def preload():
        try:
            meetings.transcriber.load(settings["whisper_model"], settings["whisper_device"])
        except Exception as exc:
            hub.publish({"type": "status", "message": f"Error cargando Whisper: {exc}"})
        try:
            kb.embedder.embed(["warmup"])
        except Exception:
            log.exception("Error cargando embeddings")

    threading.Thread(target=preload, daemon=True).start()
    log.info("Datos en %s", DATA_DIR)


@app.on_event("shutdown")
async def shutdown():
    if meetings.meeting_id is not None:
        await meetings.stop(summarize=False)


# -------------------------------------------------------------------- models
class ClientIn(BaseModel):
    name: str
    folder: str = ""
    notes: str = ""
    language: str = "auto"


class ClientPatch(BaseModel):
    name: str | None = None
    folder: str | None = None
    notes: str | None = None
    language: str | None = None


class StartIn(BaseModel):
    client_id: int
    title: str = ""
    meeting_id: int | None = None  # reunión preparada a iniciar
    kind: str = "standard"         # reunión rápida: standard | discovery


class PlanIn(BaseModel):
    title: str = ""
    agenda: str = ""
    instructions: str = ""
    kind: str = "standard"   # standard | discovery
    questions: str = ""      # guía de preguntas (discovery)


class PlanPatch(BaseModel):
    title: str | None = None
    agenda: str | None = None
    instructions: str | None = None
    kind: str | None = None
    questions: str | None = None


class NextQuestionIn(BaseModel):
    focus: str | None = None  # tema sobre el que el usuario quiere preguntar (opcional)


class CoverageIn(BaseModel):
    n: int
    status: str


class FilesIn(BaseModel):
    paths: list[str]


class AnswerIn(BaseModel):
    question: str | None = None
    client_id: int | None = None


class ModeIn(BaseModel):
    mode: str


# ------------------------------------------------------------------- general
@app.get("/api/health")
def health():
    return {"ok": True, "has_api_key": bool(os.environ.get("ANTHROPIC_API_KEY")), "data_dir": str(DATA_DIR)}


@app.get("/api/settings")
def get_settings():
    return load_settings()


@app.put("/api/settings")
def put_settings(patch: dict):
    before = load_settings()
    after = save_settings(patch)
    if after["global_docs_folder"] != before["global_docs_folder"]:
        kb.request_sync(None, after["global_docs_folder"])
        kb.watch(None, after["global_docs_folder"])
    if (after["whisper_model"], after["whisper_device"]) != (before["whisper_model"], before["whisper_device"]):
        threading.Thread(target=lambda: _safe_load(after), daemon=True).start()
    if after["trigger_mode"] != before["trigger_mode"]:
        meetings.set_mode(after["trigger_mode"])
    return after


def _safe_load(settings):
    try:
        meetings.transcriber.load(settings["whisper_model"], settings["whisper_device"])
    except Exception as exc:
        hub.publish({"type": "status", "message": f"Error cargando Whisper: {exc}"})


@app.get("/api/devices")
def devices():
    try:
        return audio.list_devices()
    except Exception as exc:
        raise HTTPException(500, f"No se pudieron listar dispositivos: {exc}")


# ------------------------------------------------------------------- clients
@app.get("/api/clients")
def list_clients():
    return db.list_clients()


@app.post("/api/clients")
def create_client(body: ClientIn):
    if not body.name.strip():
        raise HTTPException(400, "El nombre es obligatorio")
    cid = db.create_client(body.name.strip(), body.folder.strip(), body.notes, body.language)
    if body.folder.strip():
        kb.request_sync(cid, body.folder.strip())
        kb.watch(cid, body.folder.strip())
    return db.get_client(cid)


@app.put("/api/clients/{client_id}")
def update_client(client_id: int, body: ClientPatch):
    before = db.get_client(client_id)
    if not before:
        raise HTTPException(404, "Cliente inexistente")
    db.update_client(client_id, **body.model_dump())
    after = db.get_client(client_id)
    if after["folder"] != before["folder"]:
        kb.forget_scope(client_id)
        kb.request_sync(client_id, after["folder"])
        kb.watch(client_id, after["folder"])
    return after


@app.delete("/api/clients/{client_id}")
def delete_client(client_id: int):
    kb.forget_scope(client_id)
    db.delete_client(client_id)
    return {"ok": True}


@app.get("/api/clients/{client_id}/documents")
def client_documents(client_id: int):
    return db.list_documents(client_id)


@app.post("/api/clients/{client_id}/reindex")
def reindex_client(client_id: int):
    client = db.get_client(client_id)
    if not client:
        raise HTTPException(404, "Cliente inexistente")
    kb.request_sync(client_id, client["folder"])
    return {"ok": True}


@app.get("/api/global/documents")
def global_documents():
    return db.list_documents(None)


@app.post("/api/global/reindex")
def reindex_global():
    kb.request_sync(None, load_settings()["global_docs_folder"])
    return {"ok": True}


@app.get("/api/clients/{client_id}/search")
def search(client_id: int, q: str):
    return [
        {"label": h.source_label, "scope": h.scope, "score": round(h.score, 4), "text": h.text}
        for h in kb.search(client_id, q, 8)
    ]


# ------------------------------------------------------------------ meetings
@app.get("/api/clients/{client_id}/meetings")
def client_meetings(client_id: int):
    return db.list_meetings(client_id)


@app.get("/api/meetings/{meeting_id}")
def get_meeting(meeting_id: int):
    m = db.get_meeting(meeting_id)
    if not m:
        raise HTTPException(404, "Reunión inexistente")
    return {**m, "segments": db.get_segments(meeting_id), "suggestions": db.get_suggestions(meeting_id),
            "documents": db.list_meeting_documents(meeting_id)}


@app.delete("/api/meetings/{meeting_id}")
def delete_meeting(meeting_id: int):
    if meetings.meeting_id == meeting_id:
        raise HTTPException(409, "La reunión está en curso")
    db.delete_meeting(meeting_id)  # sus documentos y fragmentos se borran en cascada
    kb.forget_meeting(meeting_id)
    return {"ok": True}


# --------------------------------------------------------- reuniones preparadas
@app.post("/api/clients/{client_id}/meetings")
def plan_meeting(client_id: int, body: PlanIn):
    if not db.get_client(client_id):
        raise HTTPException(404, "Cliente inexistente")
    mid = db.create_meeting(client_id, body.title.strip(), status="planned", agenda=body.agenda,
                            instructions=body.instructions, kind=_kind(body.kind), questions=body.questions)
    return db.get_meeting(mid)


@app.put("/api/meetings/{meeting_id}")
def update_meeting(meeting_id: int, body: PlanPatch):
    if not db.get_meeting(meeting_id):
        raise HTTPException(404, "Reunión inexistente")
    db.update_meeting(meeting_id, title=body.title.strip() if body.title is not None else None,
                      agenda=body.agenda, instructions=body.instructions,
                      kind=_kind(body.kind) if body.kind is not None else None, questions=body.questions)
    if meetings.meeting_id == meeting_id and body.questions is not None:
        meetings.set_questions(body.questions)
    return db.get_meeting(meeting_id)


def _kind(kind: str) -> str:
    return "discovery" if kind == "discovery" else "standard"


@app.post("/api/meetings/{meeting_id}/question-guide")
async def question_guide(meeting_id: int):
    """Discovery: propone (o completa) la guía de preguntas a partir del objetivo, el cliente y los documentos."""
    m = db.get_meeting(meeting_id)
    if not m:
        raise HTTPException(404, "Reunión inexistente")
    client = db.get_client(m["client_id"])
    settings = load_settings()
    query = " ".join(x for x in (m["title"], m["agenda"]) if x.strip()) or client["name"]
    hits = await asyncio.to_thread(kb.search, client["id"], query, 8, meeting_id)
    try:
        guide = await meetings.assistant.generate_guide(
            model=settings["claude_model"], effort=settings["summary_effort"], client=client, meeting=m,
            summaries=db.recent_summaries(client["id"], meeting_id, limit=5), hits=hits,
        )
    except anthropic.APIError as exc:
        raise HTTPException(502, api_error(exc))
    if not guide:
        raise HTTPException(502, "El modelo no pudo generar la guía.")
    return {"questions": guide}


@app.post("/api/meetings/{meeting_id}/documents")
def add_meeting_documents(meeting_id: int, body: FilesIn):
    if not db.get_meeting(meeting_id):
        raise HTTPException(404, "Reunión inexistente")
    for path in body.paths:
        db.add_meeting_document(meeting_id, path)
    kb.request_meeting_sync(meeting_id)
    return db.list_meeting_documents(meeting_id)


@app.delete("/api/meetings/{meeting_id}/documents/{doc_id}")
def remove_meeting_document(meeting_id: int, doc_id: int):
    doc = db.one("SELECT * FROM documents WHERE id = ? AND meeting_id = ?", (doc_id, meeting_id))
    if not doc:
        raise HTTPException(404, "Documento inexistente")
    db.delete_document(doc_id)
    kb.forget_meeting(meeting_id)
    return db.list_meeting_documents(meeting_id)


@app.post("/api/meetings/{meeting_id}/summarize")
async def resummarize(meeting_id: int):
    summary = await meetings.summarize(meeting_id)
    return {"summary": summary}


@app.get("/api/meeting/state")
def meeting_state():
    return meetings.state()


@app.post("/api/meeting/start")
async def start_meeting(body: StartIn):
    try:
        return await meetings.start(body.client_id, body.title, body.meeting_id, _kind(body.kind))
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    except RuntimeError as exc:
        raise HTTPException(500, str(exc))


@app.post("/api/meeting/stop")
async def stop_meeting():
    return await meetings.stop(summarize=True) or {"ok": True}


@app.post("/api/answer")
async def answer(body: AnswerIn):
    await meetings.answer(question=(body.question or "").strip() or None, client_id=body.client_id)
    return {"ok": True}


@app.post("/api/next-question")
async def next_question(body: NextQuestionIn | None = None):
    if meetings.meeting_id is None:
        raise HTTPException(409, "No hay una reunión en curso")
    await meetings.next_question(focus=((body.focus if body else None) or "").strip() or None)
    return {"ok": True}


@app.get("/api/meeting/coverage")
def get_coverage():
    return {"meeting_id": meetings.meeting_id, "items": meetings.coverage_items(), "context": meetings._context}


@app.post("/api/meeting/coverage")
def set_coverage(body: CoverageIn):
    meetings.set_coverage(body.n, body.status)
    return {"items": meetings.coverage_items()}


@app.post("/api/meeting/coverage/refresh")
def refresh_coverage():
    meetings.refresh_coverage()
    return {"ok": True}


@app.post("/api/mode")
def set_mode(body: ModeIn):
    meetings.set_mode(body.mode)
    save_settings({"trigger_mode": meetings.mode})
    return {"mode": meetings.mode}


@app.post("/api/mode/toggle")
def toggle_mode():
    return set_mode(ModeIn(mode="manual" if meetings.mode == "auto" else "auto"))


# ----------------------------------------------------------------- websocket
@app.websocket("/ws")
async def ws_endpoint(ws: WebSocket):
    await ws.accept()
    hub.sockets.add(ws)
    await ws.send_json({"type": "hello", "state": meetings.state()})
    try:
        while True:
            await ws.receive_text()  # keepalive
    except WebSocketDisconnect:
        pass
    finally:
        hub.sockets.discard(ws)
