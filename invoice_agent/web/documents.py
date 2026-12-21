"""Files received by the web page: check what they really are, and turn PDF pages into images.

The browser only ever receives images we made, or the original file under the type we detected.
"""

from __future__ import annotations

import io
import re
import threading
from pathlib import Path

from .. import config

MAX_FILE_MB = 10
MAX_PAGES = 20      # each page is billed by the model
PAGE_WIDTH = 1300   # pixels
_pdfium = threading.Lock()  # the library is not thread-safe


class BadDocument(ValueError):
    pass


def file_type(content: bytes) -> str | None:
    """From the content: the name sent by the browser proves nothing."""
    if b"%PDF-" in content[:1024]:
        return "application/pdf"
    if content.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if content.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if content[:4] == b"RIFF" and content[8:12] == b"WEBP":
        return "image/webp"
    return None


def clean_name(name: str | None, mime: str) -> str:
    """A plain file name whose extension matches the content."""
    name = re.sub(r"[\x00-\x1f\x7f]", "", (name or "").replace("\\", "/")).split("/")[-1].strip()
    path = Path(name)
    known = [ext for ext, m in config.DOC_TYPES.items() if m == mime]
    suffix = path.suffix.lower() if path.suffix.lower() in known else known[0]
    stem = path.stem if path.suffix.lower() in config.DOC_TYPES else name
    return f"{stem.strip('. ')[:100] or 'document'}{suffix}"


def check(content: bytes) -> str:
    """Type of an acceptable document. Refuses before any call to the model is paid."""
    if len(content) > MAX_FILE_MB * 1024 * 1024:
        raise BadDocument(f"larger than {MAX_FILE_MB} MB")
    mime = file_type(content)
    if mime is None:
        raise BadDocument("not a PDF, PNG, JPEG or WebP file")
    pages = page_count(content)
    if pages > MAX_PAGES:
        raise BadDocument(f"{pages} pages, the limit is {MAX_PAGES}")
    return mime


def page_count(content: bytes) -> int:
    if file_type(content) == "application/pdf":
        import pypdfium2

        with _pdfium:
            try:
                pdf = pypdfium2.PdfDocument(content)
            except pypdfium2.PdfiumError:
                raise BadDocument("this PDF is damaged or protected by a password") from None
            try:
                return len(pdf)
            finally:
                pdf.close()
    from PIL import Image

    try:
        with Image.open(io.BytesIO(content)) as image:
            image.verify()
    except Exception:  # noqa: BLE001: Pillow raises many kinds of errors on damaged files
        raise BadDocument("this image is damaged") from None
    return 1


def page_image(content: bytes, number: int) -> bytes:
    """One page of a PDF (from 1) as a PNG image."""
    import pypdfium2

    with _pdfium:
        try:
            pdf = pypdfium2.PdfDocument(content)
        except pypdfium2.PdfiumError:
            raise BadDocument("this PDF is damaged or protected by a password") from None
        try:
            if not 1 <= number <= min(len(pdf), MAX_PAGES):
                raise BadDocument("no such page")
            page = pdf[number - 1]
            width, height = page.get_size()
            scale = min(PAGE_WIDTH / max(width, 1), 4 * PAGE_WIDTH / max(height, 1))  # very long pages stay reasonable
            image = page.render(scale=scale).to_pil()
        finally:
            pdf.close()
    out = io.BytesIO()
    image.save(out, "PNG")
    return out.getvalue()
