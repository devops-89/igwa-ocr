import io
import re
from pathlib import Path

import fitz
from fastapi import HTTPException, UploadFile
from PIL import Image

ALLOWED_TYPES: dict[str, set[str]] = {
    "pdf": {"application/pdf"},
    "png": {"image/png"},
    "jpg": {"image/jpeg", "image/jpg", "image/pjpeg"},
    "jpeg": {"image/jpeg", "image/jpg", "image/pjpeg"},
    "webp": {"image/webp"},
}

CANONICAL_MIME: dict[str, str] = {
    "pdf": "application/pdf",
    "png": "image/png",
    "jpg": "image/jpeg",
    "jpeg": "image/jpeg",
    "webp": "image/webp",
}

_READ_CHUNK = 1024 * 1024

_UPLOAD_VALID = "Please upload a valid document."
# MuPDF warnings that mean a damaged PDF lost content. Only checked when MuPDF had to repair the file:
# many usable PDFs need a repair (e.g. a bad xref table) and must still be accepted.
_PDF_LOST_CONTENT = (
    "premature end of data",
    "cannot load content stream",
    "cannot load object",
    "corrupt object stream",
    "ignoring broken object",
    "object is not a stream",
    "non-page object in page tree",
    "page tree load failed",
)


def _reject(detail: str) -> HTTPException:
    return HTTPException(status_code=400, detail=f"{detail} {_UPLOAD_VALID}")


def sanitize_filename(filename: str | None) -> str:
    """Strip directory components and unsafe characters from a client filename."""
    name = Path((filename or "").replace("\\", "/")).name
    name = re.sub(r"[^A-Za-z0-9._-]", "_", name).lstrip(".")
    return name[:150] or "upload"


def detect_type_from_content(data: bytes) -> str | None:
    """Identify the real file type from magic bytes."""
    if data.startswith(b"%PDF-"):
        return "pdf"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if data.startswith(b"\xff\xd8\xff"):
        return "jpeg"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    return None


def validate_upload_metadata(filename: str, content_type: str | None) -> str:
    """Validate extension and declared MIME type; return the extension."""
    ext = Path(filename).suffix.lower().lstrip(".")
    if ext not in ALLOWED_TYPES:
        raise _reject(f"Unsupported file type: '{filename}'.")
    allowed_mimes = ALLOWED_TYPES[ext] | {"application/octet-stream"}
    if content_type and content_type.lower() not in allowed_mimes:
        raise _reject(f"Unsupported file type: '{filename}'.")
    return ext


def validate_file_combination(extensions: list[str]) -> None:
    """One request is one document: a single PDF, or one or more images."""
    if len(extensions) > 1 and "pdf" in extensions:
        raise HTTPException(
            status_code=400,
            detail="Only one PDF can be uploaded at a time. Upload a single PDF, or one or more images.",
        )


async def read_upload_limited(file: UploadFile, max_bytes: int, filename: str = "upload") -> bytes:
    """Read an upload in chunks, aborting as soon as it exceeds the size limit."""
    chunks: list[bytes] = []
    total = 0
    while chunk := await file.read(_READ_CHUNK):
        total += len(chunk)
        if total > max_bytes:
            raise HTTPException(
                status_code=413, detail="File exceeds maximum allowed size"
            )
        chunks.append(chunk)
    if total == 0:
        raise _reject(f"'{filename}' is empty.")
    return b"".join(chunks)


def validate_content_matches_extension(data: bytes, ext: str, filename: str = "upload") -> str:
    """Ensure magic bytes agree with the extension; return the canonical MIME type."""
    expected = "jpeg" if ext in {"jpg", "jpeg"} else ext
    if detect_type_from_content(data) != expected:
        raise _reject(f"'{filename}' is corrupted or is not a real {ext.upper()} file.")
    return CANONICAL_MIME[ext]


def validate_pdf_integrity(data: bytes, filename: str = "upload") -> None:
    """Reject a PDF that cannot be opened, is password-protected, has no pages or lost content.

    Call it on the event-loop thread: MuPDF is not thread-safe.
    """
    corrupted = f"'{filename}' is corrupted or unreadable."
    try:
        fitz.TOOLS.reset_mupdf_warnings()
        with fitz.open(stream=data, filetype="pdf") as doc:
            locked = bool(doc.needs_pass)
            pages = 0 if locked else doc.page_count
            for number in range(pages):
                page = doc.load_page(number)
                if doc.is_repaired:  # rendering exposes missing content; skipped for healthy files
                    page.get_pixmap(matrix=fitz.Matrix(0.2, 0.2))
            warnings = fitz.TOOLS.mupdf_warnings() if doc.is_repaired else ""
    except Exception as exc:
        raise _reject(corrupted) from exc
    if locked:
        raise _reject(f"'{filename}' is password-protected.")
    if not pages or any(marker in warnings for marker in _PDF_LOST_CONTENT):
        raise _reject(corrupted)


def validate_image_integrity(data: bytes, filename: str = "upload") -> None:
    """Reject an image that cannot be fully decoded (truncated or broken data)."""
    try:
        with Image.open(io.BytesIO(data)) as image:
            image.load()
    except Exception as exc:
        raise _reject(f"'{filename}' is corrupted or unreadable.") from exc
