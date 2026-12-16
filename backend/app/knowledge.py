"""Indexación de documentos por cliente y búsqueda híbrida (embeddings + BM25)."""
from __future__ import annotations

import logging
import os
import queue
import re
import threading
import time
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

import numpy as np

from .config import MODELS_DIR
from .db import Database
from .parsers import chunk_sections, extract, is_supported

log = logging.getLogger("knowledge")

EMBED_MODEL = "sentence-transformers/paraphrase-multilingual-mpnet-base-v2"
EMBED_DIM = 768
# Preferencia leve por lo más específico: archivos de la reunión > cliente > generales
SCOPE_BOOST = {"reunion": 0.06, "cliente": 0.03, "global": 0.0}

# Palabras vacías es/en para BM25 (los embeddings ya capturan semántica)
_STOP = set(
    """a al algo como con de del el en es esa ese eso esta este esto la las lo los mas me mi mis muy no nos o
    para pero por que se si sin sobre su sus te tu un una uno y ya yo
    the a an and are as at be but by for from has have i in is it its of on or that the this to was we were
    what when where which who will with you your our do does did can could would should""".split()
)


def tokenize(text: str) -> list[str]:
    text = unicodedata.normalize("NFKD", text.lower())
    text = "".join(c for c in text if not unicodedata.combining(c))
    return [t for t in re.findall(r"[a-z0-9]+", text) if len(t) > 1 and t not in _STOP]


class Embedder:
    """Wrapper perezoso de fastembed (ONNX, CPU, multilingüe es/en)."""

    def __init__(self):
        self._model = None
        self._lock = threading.Lock()

    def _get(self):
        with self._lock:
            if self._model is None:
                from fastembed import TextEmbedding

                log.info("Cargando modelo de embeddings %s", EMBED_MODEL)
                self._model = TextEmbedding(EMBED_MODEL, cache_dir=str(MODELS_DIR / "fastembed"))
            return self._model

    def embed(self, texts: list[str]) -> np.ndarray:
        if not texts:
            return np.zeros((0, EMBED_DIM), dtype=np.float32)
        vecs = np.array(list(self._get().embed(texts, batch_size=32)), dtype=np.float32)
        norms = np.linalg.norm(vecs, axis=1, keepdims=True)
        return vecs / np.maximum(norms, 1e-8)


@dataclass
class Hit:
    chunk_id: int
    text: str
    location: str
    path: str
    scope: str  # "reunion" | "cliente" | "global"
    score: float

    @property
    def source_label(self) -> str:
        name = Path(self.path).name
        return f"{name} ({self.location})" if self.location else name


class _ScopeIndex:
    def __init__(self, ids, texts, meta, matrix):
        from rank_bm25 import BM25Okapi

        self.ids = ids
        self.texts = texts
        self.meta = meta  # (path, location)
        self.matrix = matrix
        tokens = [tokenize(t) for t in texts]
        self.bm25 = BM25Okapi(tokens) if any(tokens) else None


class KnowledgeBase:
    def __init__(self, db: Database, notify: Callable[[dict], None] | None = None):
        self.db = db
        self.embedder = Embedder()
        self.notify = notify or (lambda e: None)
        self._cache: dict[int | None, _ScopeIndex] = {}
        self._cache_lock = threading.Lock()
        self._jobs: "queue.Queue[tuple[int | None, str]]" = queue.Queue()
        self._pending: set[int | None] = set()
        self._pending_lock = threading.Lock()
        self._worker = threading.Thread(target=self._run, daemon=True, name="indexer")
        self._worker.start()
        self._observer = None
        self._watches: dict[int | None, tuple[str, object]] = {}
        self._check_embedding_model()

    def _check_embedding_model(self) -> None:
        """Si cambió el modelo de embeddings, los vectores viejos no sirven: re-indexar todo."""
        self.db.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT)")
        row = self.db.one("SELECT value FROM meta WHERE key = 'embed_model'")
        if row and row["value"] != EMBED_MODEL:
            log.info("Modelo de embeddings cambió (%s -> %s): se re-indexa todo", row["value"], EMBED_MODEL)
            self.db.execute("DELETE FROM chunks")
            self.db.execute("UPDATE documents SET status = 'pending', mtime = 0")
        self.db.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('embed_model', ?)", (EMBED_MODEL,))

    # --------------------------------------------------------------- indexing
    # Ámbitos de índice: client_id (int) = carpeta del cliente, None = generales, ("m", id) = archivos de una reunión
    def request_sync(self, client_id: int | None, folder: str) -> None:
        self._enqueue(("folder", client_id), folder)

    def request_meeting_sync(self, meeting_id: int) -> None:
        self._enqueue(("meeting", meeting_id), None)

    def _enqueue(self, key: tuple, arg) -> None:
        with self._pending_lock:
            if key in self._pending:
                return
            self._pending.add(key)
        self._jobs.put((key, arg))

    def _run(self):
        while True:
            key, arg = self._jobs.get()
            with self._pending_lock:
                self._pending.discard(key)
            kind, ident = key
            try:
                if kind == "folder":
                    self._sync(ident, arg)
                else:
                    self._sync_meeting(ident)
            except Exception as exc:  # no matar al worker
                log.exception("Error indexando %s", key)
                self.notify({"type": "index_status", **self._status_ids(kind, ident), "state": "error", "message": str(exc)})

    @staticmethod
    def _status_ids(kind: str, ident) -> dict:
        return {"client_id": ident, "meeting_id": None} if kind == "folder" else {"client_id": None, "meeting_id": ident}

    def _sync(self, client_id: int | None, folder: str) -> None:
        root = Path(folder) if folder else None
        known = {d["path"]: d for d in self.db.list_documents(client_id)}
        files: dict[str, Path] = {}
        if root and root.is_dir():
            for dirpath, dirnames, filenames in os.walk(root):
                dirnames[:] = [d for d in dirnames if not d.startswith(".")]
                for fn in filenames:
                    p = Path(dirpath) / fn
                    if is_supported(p):
                        files[str(p)] = p

        changed = False
        # Documentos que ya no existen
        for path, doc in known.items():
            if path not in files:
                self.db.delete_document(doc["id"])
                changed = True

        todo = []
        for path, p in files.items():
            try:
                st = p.stat()
            except OSError:
                continue
            doc = known.get(path)
            if doc and doc["status"] in ("indexed", "skipped") and doc["mtime"] == st.st_mtime and doc["size"] == st.st_size:
                continue
            todo.append((path, p, st))

        total = len(todo)
        for i, (path, p, st) in enumerate(todo, start=1):
            self.notify({"type": "index_status", "client_id": client_id, "meeting_id": None, "state": "indexing",
                         "message": f"Indexando {p.name} ({i}/{total})"})
            self._index_file(self.db.upsert_document(client_id, path), client_id, None, p, st)
            changed = True

        if changed:
            with self._cache_lock:
                self._cache.pop(client_id, None)
        docs = self.db.list_documents(client_id)
        self.notify({"type": "index_status", "client_id": client_id, "meeting_id": None, "state": "idle",
                     "message": f"{sum(d['status'] == 'indexed' for d in docs)} documentos indexados"})

    def _sync_meeting(self, meeting_id: int) -> None:
        """Indexa (o re-indexa si cambiaron) los archivos sueltos de una reunión preparada."""
        changed = False
        docs = self.db.list_meeting_documents(meeting_id)
        for i, doc in enumerate(docs, start=1):
            p = Path(doc["path"])
            try:
                st = p.stat()
            except OSError:
                if doc["status"] != "error":
                    self.db.execute("DELETE FROM chunks WHERE document_id = ?", (doc["id"],))
                    self.db.execute("UPDATE documents SET status='error', error='archivo no encontrado', chunk_count=0 WHERE id=?",
                                    (doc["id"],))
                    changed = True
                continue
            if doc["status"] in ("indexed", "skipped") and doc["mtime"] == st.st_mtime and doc["size"] == st.st_size:
                continue
            self.notify({"type": "index_status", "client_id": None, "meeting_id": meeting_id, "state": "indexing",
                         "message": f"Indexando {p.name} ({i}/{len(docs)})"})
            self._index_file(doc["id"], None, meeting_id, p, st)
            changed = True
        if changed:
            with self._cache_lock:
                self._cache.pop(("m", meeting_id), None)
        docs = self.db.list_meeting_documents(meeting_id)
        self.notify({"type": "index_status", "client_id": None, "meeting_id": meeting_id, "state": "idle",
                     "message": f"{sum(d['status'] == 'indexed' for d in docs)} de {len(docs)} archivos indexados"})

    def forget_meeting(self, meeting_id: int) -> None:
        with self._cache_lock:
            self._cache.pop(("m", meeting_id), None)

    def _index_file(self, doc_id: int, client_id: int | None, meeting_id: int | None, p: Path, st: os.stat_result) -> None:
        self.db.execute("DELETE FROM chunks WHERE document_id = ?", (doc_id,))
        try:
            if not is_supported(p):
                raise ValueError(f"formato no soportado: {p.suffix or 'sin extensión'}")
            sections = extract(p)
            chunks = chunk_sections(sections)
            if not chunks:
                self.db.execute(
                    "UPDATE documents SET status='skipped', error=?, mtime=?, size=?, chunk_count=0, indexed_at=? WHERE id=?",
                    ("sin texto extraíble (¿PDF escaneado?)", st.st_mtime, st.st_size, time.time(), doc_id),
                )
                return
            # El nombre del archivo ayuda a la recuperación ("según la propuesta...")
            header = p.stem.replace("_", " ").replace("-", " ")
            vecs = self.embedder.embed([f"{header}\n{text}" for _, text in chunks])
            rows = [
                (doc_id, client_id, meeting_id, i, loc, text, vecs[i].astype(np.float32).tobytes())
                for i, (loc, text) in enumerate(chunks)
            ]
            self.db.executemany(
                "INSERT INTO chunks(document_id, client_id, meeting_id, ordinal, location, text, embedding) VALUES (?,?,?,?,?,?,?)",
                rows,
            )
            self.db.execute(
                "UPDATE documents SET status='indexed', error='', mtime=?, size=?, chunk_count=?, indexed_at=? WHERE id=?",
                (st.st_mtime, st.st_size, len(chunks), time.time(), doc_id),
            )
        except Exception as exc:
            log.warning("No se pudo indexar %s: %s", p, exc)
            self.db.execute(
                "UPDATE documents SET status='error', error=?, mtime=?, size=?, chunk_count=0 WHERE id=?",
                (str(exc)[:500], st.st_mtime, st.st_size, doc_id),
            )

    # ------------------------------------------------------------- watching
    def watch(self, client_id: int | None, folder: str) -> None:
        """Vigila la carpeta y re-sincroniza ante cambios (con debounce)."""
        from watchdog.events import FileSystemEventHandler
        from watchdog.observers import Observer

        self.unwatch(client_id)
        if not folder or not Path(folder).is_dir():
            return
        if self._observer is None:
            self._observer = Observer()
            self._observer.daemon = True
            self._observer.start()

        kb = self
        timer_holder: dict[str, threading.Timer | None] = {"t": None}

        class Handler(FileSystemEventHandler):
            def on_any_event(self, event):
                if event.is_directory:
                    return
                src = Path(getattr(event, "dest_path", "") or event.src_path)
                if not is_supported(src) and not is_supported(Path(event.src_path)):
                    return
                if timer_holder["t"]:
                    timer_holder["t"].cancel()
                timer_holder["t"] = threading.Timer(2.0, lambda: kb.request_sync(client_id, folder))
                timer_holder["t"].daemon = True
                timer_holder["t"].start()

        watch = self._observer.schedule(Handler(), folder, recursive=True)
        self._watches[client_id] = (folder, watch)

    def unwatch(self, client_id: int | None) -> None:
        entry = self._watches.pop(client_id, None)
        if entry and self._observer is not None:
            try:
                self._observer.unschedule(entry[1])
            except Exception:
                pass

    def forget_scope(self, client_id: int | None) -> None:
        self.unwatch(client_id)
        with self._cache_lock:
            self._cache.pop(client_id, None)

    # --------------------------------------------------------------- search
    def _scope(self, key) -> _ScopeIndex | None:
        with self._cache_lock:
            if key in self._cache:
                return self._cache[key]
        if key is None:
            where, params = "c.client_id IS NULL AND c.meeting_id IS NULL", ()
        elif isinstance(key, tuple):
            where, params = "c.meeting_id = ?", (key[1],)
        else:
            where, params = "c.client_id = ?", (key,)
        rows = self.db.query(
            f"""SELECT c.id, c.text, c.location, c.embedding, d.path FROM chunks c
                JOIN documents d ON d.id = c.document_id WHERE {where} AND c.embedding IS NOT NULL""",
            params,
        )
        if not rows:
            idx = None
        else:
            matrix = np.vstack([np.frombuffer(r["embedding"], dtype=np.float32) for r in rows])
            idx = _ScopeIndex(
                [r["id"] for r in rows], [r["text"] for r in rows],
                [(r["path"], r["location"]) for r in rows], matrix,
            )
        with self._cache_lock:
            self._cache[key] = idx
        return idx

    def search(self, client_id: int, query: str, k: int = 6, meeting_id: int | None = None) -> list[Hit]:
        query = query.strip()
        if not query:
            return []
        qvec = self.embedder.embed([query])[0]
        qtok = tokenize(query)
        # Fusión de puntajes sobre cliente + global juntos:
        #   coseno (semántico, cruza idiomas) + BM25 normalizado (términos exactos: nombres, códigos, cifras)
        candidates: list[dict] = []
        scopes = [(client_id, "cliente"), (None, "global")]
        if meeting_id is not None:
            scopes.insert(0, (("m", meeting_id), "reunion"))
        for scope_id, scope_name in scopes:
            idx = self._scope(scope_id)
            if idx is None:
                continue
            dense = idx.matrix @ qvec
            sparse = idx.bm25.get_scores(qtok) if idx.bm25 is not None and qtok else np.zeros(len(dense))
            top = set(np.argsort(-dense)[:40].tolist()) | set(np.argsort(-sparse)[:40].tolist())
            for i in top:
                candidates.append({"idx": idx, "i": int(i), "scope": scope_name,
                                   "dense": float(dense[i]), "sparse": max(0.0, float(sparse[i]))})
        if not candidates:
            return []
        max_sparse = max(c["sparse"] for c in candidates) or 1.0
        for c in candidates:
            c["score"] = c["dense"] + 0.35 * (c["sparse"] / max_sparse) + SCOPE_BOOST.get(c["scope"], 0.0)

        best = sorted(candidates, key=lambda e: -e["score"])[:k]
        hits = []
        for e in best:
            idx, i = e["idx"], e["i"]
            path, loc = idx.meta[i]
            hits.append(Hit(idx.ids[i], idx.texts[i], loc, path, e["scope"], e["score"]))
        return hits
