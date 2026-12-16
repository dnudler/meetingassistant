"""Extracción de texto de documentos locales, con ubicación (página, diapositiva, hoja)."""
from __future__ import annotations

import csv
import re
from pathlib import Path

SUPPORTED_EXTENSIONS = {".pdf", ".docx", ".pptx", ".xlsx", ".xlsm", ".csv", ".txt", ".md", ".markdown"}
MAX_FILE_BYTES = 80 * 1024 * 1024


def is_supported(path: Path) -> bool:
    name = path.name
    return (
        path.suffix.lower() in SUPPORTED_EXTENSIONS
        and not name.startswith("~$")   # archivos temporales de Office
        and not name.startswith(".")
    )


# Cada parser devuelve una lista de (ubicación, texto)
Section = tuple[str, str]


def _pdf(path: Path) -> list[Section]:
    import pymupdf as fitz

    out: list[Section] = []
    with fitz.open(str(path)) as doc:
        for i, page in enumerate(doc, start=1):
            text = page.get_text("text")
            if text.strip():
                out.append((f"pág. {i}", text))
    return out


def _docx(path: Path) -> list[Section]:
    import docx

    d = docx.Document(str(path))
    parts: list[str] = []
    for p in d.paragraphs:
        if p.text.strip():
            prefix = "## " if p.style is not None and p.style.name.lower().startswith("heading") else ""
            parts.append(prefix + p.text)
    for t_idx, table in enumerate(d.tables, start=1):
        rows = []
        for row in table.rows:
            cells = [c.text.strip().replace("\n", " ") for c in row.cells]
            rows.append(" | ".join(cells))
        if rows:
            parts.append(f"[Tabla {t_idx}]\n" + "\n".join(rows))
    return [("", "\n".join(parts))] if parts else []


def _pptx(path: Path) -> list[Section]:
    from pptx import Presentation

    prs = Presentation(str(path))
    out: list[Section] = []
    for i, slide in enumerate(prs.slides, start=1):
        texts: list[str] = []
        for shape in slide.shapes:
            if shape.has_text_frame:
                t = "\n".join(p.text for p in shape.text_frame.paragraphs if p.text.strip())
                if t:
                    texts.append(t)
            if getattr(shape, "has_table", False) and shape.has_table:
                for row in shape.table.rows:
                    texts.append(" | ".join(c.text.strip() for c in row.cells))
        if slide.has_notes_slide:
            notes = slide.notes_slide.notes_text_frame.text.strip()
            if notes:
                texts.append(f"Notas: {notes}")
        if texts:
            out.append((f"diapositiva {i}", "\n".join(texts)))
    return out


def _xlsx(path: Path) -> list[Section]:
    import openpyxl

    wb = openpyxl.load_workbook(str(path), read_only=True, data_only=True)
    out: list[Section] = []
    try:
        for ws in wb.worksheets:
            rows: list[str] = []
            header: list[str] | None = None
            for row in ws.iter_rows(values_only=True):
                values = ["" if v is None else str(v).strip() for v in row]
                if not any(values):
                    continue
                if header is None:
                    header = values
                    rows.append(" | ".join(values))
                    continue
                # "Columna: valor" hace que cada fila se entienda sola al recuperarla
                pairs = [f"{h}: {v}" if h else v for h, v in zip(header, values) if v]
                rows.append(" | ".join(pairs))
            if rows:
                out.append((f"hoja '{ws.title}'", "\n".join(rows)))
    finally:
        wb.close()
    return out


def _csv(path: Path) -> list[Section]:
    raw = _read_text(path)
    try:
        dialect = csv.Sniffer().sniff(raw[:4096])
    except csv.Error:
        dialect = csv.excel
    reader = csv.reader(raw.splitlines(), dialect)
    rows = list(reader)
    if not rows:
        return []
    header = rows[0]
    lines = [" | ".join(header)]
    for r in rows[1:]:
        pairs = [f"{h}: {v}" if h else v for h, v in zip(header, r) if v.strip()]
        if pairs:
            lines.append(" | ".join(pairs))
    return [("", "\n".join(lines))]


def _read_text(path: Path) -> str:
    data = path.read_bytes()
    for enc in ("utf-8-sig", "utf-16", "cp1252", "latin-1"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace")


def _text(path: Path) -> list[Section]:
    t = _read_text(path)
    return [("", t)] if t.strip() else []


PARSERS = {
    ".pdf": _pdf,
    ".docx": _docx,
    ".pptx": _pptx,
    ".xlsx": _xlsx,
    ".xlsm": _xlsx,
    ".csv": _csv,
    ".txt": _text,
    ".md": _text,
    ".markdown": _text,
}


def extract(path: Path) -> list[Section]:
    if path.stat().st_size > MAX_FILE_BYTES:
        raise ValueError("archivo demasiado grande (>80 MB)")
    parser = PARSERS.get(path.suffix.lower())
    if parser is None:
        raise ValueError(f"formato no soportado: {path.suffix}")
    return parser(path)


# ------------------------------------------------------------------ chunking
_WS = re.compile(r"[ \t]+")
_NL = re.compile(r"\n{3,}")


def _clean(text: str) -> str:
    text = text.replace("\r", "")
    text = _WS.sub(" ", text)
    return _NL.sub("\n\n", text).strip()


def chunk_sections(sections: list[Section], target: int = 900, overlap: int = 150) -> list[Section]:
    """Corta en fragmentos de ~target caracteres respetando párrafos/líneas."""
    chunks: list[Section] = []
    for location, raw in sections:
        text = _clean(raw)
        if not text:
            continue
        pieces = re.split(r"(?<=\n)", text)  # conserva saltos de línea
        buf = ""
        for piece in pieces:
            # párrafos gigantes sin saltos: cortar por oraciones
            sub = [piece] if len(piece) <= target else re.split(r"(?<=[.!?;])\s+", piece)
            for s in sub:
                if len(buf) + len(s) > target and buf.strip():
                    chunks.append((location, buf.strip()))
                    buf = buf[-overlap:] if overlap else ""
                buf += s if s.endswith("\n") else s + " "
                while len(buf) > target * 1.5:  # línea sin cortes posibles
                    chunks.append((location, buf[:target].strip()))
                    buf = buf[target - overlap:]
        if buf.strip():
            chunks.append((location, buf.strip()))
    return chunks
