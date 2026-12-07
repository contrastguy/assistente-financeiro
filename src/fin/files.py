"""Leitura dos arquivos que o usuário manda no Telegram. Puro: sem rede e sem banco.

Tudo em memória (nada vai para o disco). As mensagens de `FileError` são mostradas ao usuário e
nunca trazem conteúdo do arquivo nem senha. O texto devolvido aqui ainda NÃO está mascarado:
quem manda à IA (`chat.service`) aplica `mask.mask_document`. Imagens não têm como mascarar.
"""
from __future__ import annotations

import csv
import io
import logging
import warnings
import zipfile
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import PurePath

from fin.chat.claude_cli import Image

MAX_FILE_BYTES = 20 * 1024 * 1024   # limite do getFile do Telegram
MAX_IMAGE_BYTES = 3_750_000         # ~5 MB em base64, o teto por imagem da API
MAX_UNZIPPED = 100 * 1024 * 1024    # xlsx é um zip: evita bomba de descompressão
MAX_RAW_CHARS = 200_000             # teto do texto extraído (o corte final é na conversa)
MAX_PAGES = 30
MAX_SCANNED_IMAGES = 3
MAX_SHEETS, MAX_ROWS, MAX_COLS = 5, 500, 30
MIN_PDF_TEXT = 20                   # menos que isso: PDF escaneado

ACCEPTED = ("Consigo ler: PDF, imagem ou foto (JPG, PNG, WEBP, GIF), OFX, CSV, XLSX e TXT, "
            "até 20 MB.")

_EXTENSIONS = {".ofx": "ofx", ".pdf": "pdf", ".xlsx": "xlsx", ".csv": "csv", ".txt": "txt",
               ".jpg": "image", ".jpeg": "image", ".png": "image", ".webp": "image",
               ".gif": "image"}
_MIMES = {"application/pdf": "pdf", "text/csv": "csv", "text/plain": "txt",
          "application/x-ofx": "ofx",
          "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": "xlsx"}

# o pypdf avisa sobre PDFs tortos a cada objeto; não interessa ao log do bot
logging.getLogger("pypdf").setLevel(logging.CRITICAL)


class FileError(Exception):
    """Mensagem pronta para o usuário."""


@dataclass(frozen=True)
class Content:
    text: str = ""
    images: tuple[Image, ...] = ()
    notes: tuple[str, ...] = ()


def image_type(data: bytes) -> str | None:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def detect(name: str, mime: str, data: bytes) -> str | None:
    """'ofx', 'pdf', 'xlsx', 'csv', 'txt', 'image' ou None (não aceito)."""
    head = data[:1024]
    if head.startswith(b"%PDF"):
        return "pdf"
    if image_type(data):
        return "image"
    if b"OFXHEADER" in head or b"<OFX>" in head:
        return "ofx"
    suffix = PurePath(name or "").suffix.lower()
    kind = _EXTENSIONS.get(suffix) if suffix else _MIMES.get((mime or "").lower())
    return None if kind == "image" else kind  # imagem só vale pelos bytes


def extract(kind: str, data: bytes, passwords: Sequence[str] = ()) -> Content:
    """Texto e/ou imagens de um arquivo ('pdf', 'xlsx', 'csv', 'txt' ou 'image')."""
    if kind == "image":
        return _image(data)
    if kind == "pdf":
        return _pdf(data, passwords)
    if kind == "xlsx":
        return _xlsx(data)
    if kind == "csv":
        return _csv(data)
    return _txt(data)


def _image(data: bytes) -> Content:
    media_type = image_type(data)
    if media_type is None:
        raise FileError("Não reconheci essa imagem. " + ACCEPTED)
    if len(data) > MAX_IMAGE_BYTES:
        raise FileError("Imagem grande demais para eu ler. Mande como foto (não como arquivo), "
                        "que o Telegram reduz o tamanho.")
    return Content(images=(Image(media_type, data),))


def _decode(data: bytes) -> str:
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        return data.decode("utf-16", "replace")
    if b"\x00" in data[:4096]:
        raise FileError("Esse arquivo não parece ser texto. " + ACCEPTED)
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return data.decode("cp1252", "replace")


def _txt(data: bytes) -> Content:
    text = _decode(data)[:MAX_RAW_CHARS].strip()
    if not text:
        raise FileError("O arquivo está vazio.")
    return Content(text)


def _csv(data: bytes) -> Content:
    text = _decode(data)[:MAX_RAW_CHARS]
    first = text.split("\n", 1)[0]
    delimiter = max(";,\t|", key=first.count)
    lines, notes = [], ()
    try:
        for row in csv.reader(io.StringIO(text, newline=""), delimiter=delimiter):
            if not any(cell.strip() for cell in row):
                continue
            if len(lines) >= MAX_ROWS:
                notes = (f"só as primeiras {MAX_ROWS} linhas foram lidas",)
                break
            lines.append(" | ".join(" ".join(c.split()) for c in row[:MAX_COLS]))
    except csv.Error:
        raise FileError("Não consegui ler esse CSV.") from None
    if not lines:
        raise FileError("O arquivo está vazio.")
    return Content("\n".join(lines), notes=notes)


def _cell(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, datetime):
        return value.date().isoformat() if value.time().isoformat() == "00:00:00" else str(value)
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, float):
        return str(int(value)) if value.is_integer() else f"{value:.2f}".replace(".", ",")
    return " ".join(str(value).split())


def _xlsx(data: bytes) -> Content:
    from openpyxl import load_workbook

    broken = "Não consegui ler essa planilha (arquivo danificado ou com senha?)."
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            size = sum(i.file_size for i in z.infolist())
    except Exception:  # noqa: BLE001
        raise FileError(broken) from None
    if size > MAX_UNZIPPED:
        raise FileError("Planilha grande demais para eu ler. Exporte só o período que importa.")
    lines: list[str] = []
    notes: list[str] = []
    chars = 0
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")  # avisos de estilo/extensão do openpyxl
            # read_only: não carrega macros nem o arquivo inteiro; data_only: valor, não fórmula
            wb = load_workbook(io.BytesIO(data), read_only=True, data_only=True, keep_links=False)
            try:
                if len(wb.worksheets) > MAX_SHEETS:
                    notes.append(f"só as primeiras {MAX_SHEETS} abas foram lidas")
                for ws in wb.worksheets[:MAX_SHEETS]:
                    ws.reset_dimensions()  # dimensão declarada errada esconderia linhas
                    lines.append(f"## Aba: {ws.title}")
                    count = 0
                    for row in ws.iter_rows(values_only=True):
                        cells = [_cell(v) for v in row[:MAX_COLS]]
                        if not any(cells):
                            continue
                        if count >= MAX_ROWS or chars > MAX_RAW_CHARS:
                            notes.append(f"a aba {ws.title} foi cortada")
                            break
                        lines.append(" | ".join(cells).rstrip(" |"))
                        chars += len(lines[-1])
                        count += 1
            finally:
                wb.close()
    except Exception:  # noqa: BLE001 - openpyxl levanta tipos variados; não vazar conteúdo
        raise FileError(broken) from None
    return Content("\n".join(lines)[:MAX_RAW_CHARS], notes=tuple(notes))


def _pdf(data: bytes, passwords: Sequence[str]) -> Content:
    from pypdf import PdfReader

    broken = "Não consegui ler esse PDF (arquivo danificado?)."
    try:
        reader = PdfReader(io.BytesIO(data))
        if reader.is_encrypted and not any(reader.decrypt(p) for p in ("", *passwords)):
            raise FileError(
                "Esse PDF tem senha e nenhuma das senhas guardadas no PC abriu. Não mande a senha "
                "no chat: coloque em FIN_PDF_SENHAS no arquivo .env, reinicie o bot e mande o PDF "
                "de novo.")
        total = len(reader.pages)
        pages, chars = [], 0
        for i in range(min(total, MAX_PAGES)):
            pages.append((reader.pages[i].extract_text() or "").strip())
            chars += len(pages[-1])
            if chars > MAX_RAW_CHARS:
                break
        notes = ((f"o PDF tem {total} páginas; só li as primeiras {len(pages)}",)
                 if len(pages) < total else ())
        text = "\n\n".join(p for p in pages if p)[:MAX_RAW_CHARS]
        if len(text) >= MIN_PDF_TEXT:
            return Content(text, notes=notes)
        images = _scanned_images(reader)
    except FileError:
        raise
    except Exception:  # noqa: BLE001 - pypdf levanta tipos variados; não vazar conteúdo
        raise FileError(broken) from None
    if not images:
        raise FileError("Esse PDF não tem texto que eu consiga ler (parece escaneado). "
                        "Mande um print ou uma foto da página.")
    if total > len(images):
        notes = (f"PDF escaneado de {total} páginas; só vi {len(images)}",)
    return Content(images=images, notes=notes)


def _scanned_images(reader) -> tuple[Image, ...]:
    """O caso simples de PDF escaneado: cada página é um JPEG embutido. Sem renderizar nada."""
    found: list[Image] = []
    for i in range(min(len(reader.pages), MAX_SCANNED_IMAGES)):
        resources = reader.pages[i].get("/Resources")
        xobjects = resources.get_object().get("/XObject") if resources is not None else None
        if xobjects is None:
            continue
        best = b""
        for ref in xobjects.get_object().values():
            obj = ref.get_object()
            filters = obj.get("/Filter")
            filters = filters if isinstance(filters, list) else [filters]
            if obj.get("/Subtype") != "/Image" or "/DCTDecode" not in filters:
                continue
            raw = obj.get_data()
            if raw.startswith(b"\xff\xd8\xff") and len(best) < len(raw) <= MAX_IMAGE_BYTES:
                best = raw
        if best:
            found.append(Image("image/jpeg", best))
    return tuple(found)
