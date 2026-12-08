"""PDF menu -> structured menu items (docs/features/010_AI_Menu_Generator.md).

A PDF page is read in one of two ways:
  * Text page (exported from Word/Canva/Photoshop etc.): the text and its position come straight out of the
    PDF, no OCR. Each text run becomes a box shaped like an OCR result, so the same parser
    (``menu_ocr.parse_menu``) turns it into items. Fast: a 100-page text menu takes a few seconds.
  * Scanned page (a photo saved as PDF): the page is rendered to an image and read with OCR, like a photo.

Library: pypdfium2 (PDFium, Apache-2.0 / BSD-3-Clause), CPU only, no system packages.
Everything here is blocking; callers run it in a worker thread.
"""
from __future__ import annotations

import logging
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple

from PIL import Image

from app.services import menu_ocr

logger = logging.getLogger("tallyko")

MAX_PDF_BYTES = 30 * 1024 * 1024
MAX_PDF_PAGES = 100
# A page with fewer letters than this as real text is treated as scanned (read with OCR)
MIN_TEXT_LETTERS = 12
# Scanned pages are rendered so the longest side is about this many pixels (OCR sweet spot)
RENDER_LONG_SIDE = 1800


class MenuPdfError(ValueError):
    """Bad user input (not a PDF, encrypted, too many pages). The message is shown to the shopkeeper."""


def _pdfium():
    import pypdfium2 as pdfium  # imported lazily: only PDF scans pay for it

    return pdfium


def open_pdf(data: bytes):
    """Open and validate a PDF. Returns a ``pypdfium2.PdfDocument`` (the caller closes it)."""
    if not data:
        raise MenuPdfError("File is empty.")
    if not data.lstrip()[:5].startswith(b"%PDF"):
        raise MenuPdfError("File is not a PDF.")
    pdfium = _pdfium()
    try:
        pdf = pdfium.PdfDocument(data)
    except pdfium.PdfiumError as exc:
        if "password" in str(exc).lower():
            raise MenuPdfError("This PDF is password protected. Save it without a password and try again.")
        raise MenuPdfError("This PDF could not be opened. It may be damaged.")
    pages = len(pdf)
    if pages == 0:
        pdf.close()
        raise MenuPdfError("This PDF has no pages.")
    if pages > MAX_PDF_PAGES:
        pdf.close()
        raise MenuPdfError(f"This PDF has {pages} pages; the limit is {MAX_PDF_PAGES}. Split it and upload the parts.")
    return pdf


def page_count(data: bytes) -> int:
    pdf = open_pdf(data)
    try:
        return len(pdf)
    finally:
        pdf.close()


def _text_boxes(page) -> Tuple[List[list], float]:
    """Text runs on a page as OCR-shaped results ``[[4 points], text, 1.0]`` in top-left coordinates."""
    width, height = page.get_size()
    textpage = page.get_textpage()
    results: List[list] = []
    try:
        for i in range(textpage.count_rects()):
            left, bottom, right, top = textpage.get_rect(i)
            text = textpage.get_text_bounded(left, bottom, right, top)
            text = " ".join((text or "").split())
            if not text:
                continue
            y0, y1 = height - top, height - bottom
            results.append([[(left, y0), (right, y0), (right, y1), (left, y1)], text, 1.0])
    finally:
        textpage.close()
    return results, width


def _render(page) -> Image.Image:
    width, height = page.get_size()
    scale = max(0.5, min(RENDER_LONG_SIDE / max(width, height, 1), 4.0))
    bitmap = page.render(scale=scale)
    try:
        img = bitmap.to_pil().convert("RGB")
    finally:
        bitmap.close()
    return img


def read_page(pdf, index: int) -> Tuple[Dict[str, Any], str]:
    """Parse one page. Returns ``(parse_menu result, "text" | "ocr")``."""
    page = pdf[index]
    try:
        boxes, width = _text_boxes(page)
        letters = sum(sum(1 for c in b[1] if c.isalpha()) for b in boxes)
        if letters >= MIN_TEXT_LETTERS:
            return menu_ocr.parse_menu(boxes, width), "text"
        img = menu_ocr.preprocess_image(_render(page))
    finally:
        page.close()
    return menu_ocr.extract_menu_from_image(img), "ocr"


def iter_pages(data: bytes, should_stop: Optional[Callable[[], bool]] = None) -> Iterator[Tuple[int, int, Dict[str, Any], str]]:
    """Yield ``(page_number, page_total, result, mode)`` page by page, so callers can report progress."""
    pdf = open_pdf(data)
    try:
        total = len(pdf)
        for index in range(total):
            if should_stop and should_stop():
                return
            try:
                result, mode = read_page(pdf, index)
            except Exception:
                logger.exception(f"[AI] Could not read PDF page {index + 1}")
                result, mode = {"items": [], "categories": [], "lines": [], "warnings": ["This page could not be read."]}, "error"
            yield index + 1, total, result, mode
    finally:
        pdf.close()


def merge_pages(results: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Merge page results like ``menu_ocr.merge_results``, but a section that runs onto the next page keeps
    its category: items at the top of a page before any heading belong to the last heading of the page before."""
    carried: Optional[str] = None
    fixed: List[Dict[str, Any]] = []
    for res in results:
        items = []
        for item in res["items"]:
            if item["category"] is None and carried:
                item = {**item, "category": carried}
            items.append(item)
        for item in reversed(items):
            if item["category"]:
                carried = item["category"]
                break
        fixed.append({**res, "items": items})
    merged = menu_ocr.merge_results(fixed)
    merged["warnings"] = [w.replace("Image ", "Page ", 1) if w.startswith("Image ") else w for w in merged["warnings"]]
    return merged
