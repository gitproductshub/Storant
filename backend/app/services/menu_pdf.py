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
import re
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple

from PIL import Image

from app.services import menu_check, menu_ocr

logger = logging.getLogger("tallyko")

MAX_PDF_BYTES = 30 * 1024 * 1024
MAX_PDF_PAGES = 100
# A page with fewer letters than this as real text is treated as scanned (read with OCR)
MIN_TEXT_LETTERS = 12
# Scanned pages are rendered so the longest side is about this many pixels (OCR sweet spot)
RENDER_LONG_SIDE = 1800
# Top and bottom strip of a page where running headers / footers sit ("Hotel X • Page 3 of 10")
EDGE_BAND = 0.12

PageText = Tuple[List[list], float, float, int]  # (text boxes, page width, page height, junk runs)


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


def _unreadable(code: int) -> bool:
    """A character the PDF can't name (font without a Unicode map): shows on the page but reads as junk."""
    return code == 0 or code == 0xFFFD or 0xE000 <= code <= 0xF8FF or (code < 0x20 and code not in (9, 10, 13))


def _text_boxes(page) -> Tuple[List[list], float, int]:
    """Text on a page as OCR-shaped results ``[[4 points], text, 1.0]`` in top-left coordinates, plus how many
    runs could not be read (junk characters).

    Built from single characters rather than PDFium's text rectangles: those split a word at every kerning pair
    ("STA" + "TARTERS", "Paneer T" + "ikka") and overlap. Characters on one line are joined into one run until a
    wide gap, the way OCR groups a line: "Masala Dosa" and its price far to the right become two runs.
    """
    import pypdfium2.raw as pdfium_c

    width, height = page.get_size()
    textpage = page.get_textpage()
    runs: List[Dict[str, Any]] = []
    run: Optional[Dict[str, Any]] = None
    pending_space = False

    def close() -> None:
        nonlocal run
        if run and run["text"].strip():
            runs.append(run)
        run = None

    try:
        for i in range(textpage.count_chars()):
            code = pdfium_c.FPDFText_GetUnicode(textpage.raw, i)
            if code in (10, 13):
                close()  # line break
                continue
            ch = chr(code) if code else "\0"
            if ch.isspace():
                pending_space = True
                continue
            left, bottom, right, top = textpage.get_charbox(i, loose=True)
            h = max(top - bottom, 1.0)
            if run is not None:
                same_line = abs((top + bottom) / 2 - run["cy"]) < 0.5 * max(h, run["h"])
                gap = left - run["x1"]
                if not same_line or gap > 0.9 * max(h, run["h"]) or gap < -2 * max(h, run["h"]):
                    close()
                elif right <= run["x1"] + 0.5 and ch == run["last"] and abs(left - run["last_x0"]) < 0.5:
                    continue  # the same glyph drawn twice (outline/shadow effects)
            if run is None:
                run = {"text": "", "x0": left, "x1": right, "y0": top, "y1": bottom, "cy": (top + bottom) / 2,
                       "h": h, "bad": 0, "last": "", "last_x0": left}
                pending_space = False
            if pending_space and run["text"]:
                run["text"] += " "
            pending_space = False
            run["text"] += ch
            run["bad"] += _unreadable(code)
            run["x0"], run["x1"] = min(run["x0"], left), max(run["x1"], right)
            run["y0"], run["y1"] = max(run["y0"], top), min(run["y1"], bottom)
            run["last"], run["last_x0"] = ch, left
        close()
    finally:
        textpage.close()

    results: List[list] = []
    junk = 0
    for r in runs:
        if r["bad"] and r["bad"] * 3 >= len(r["text"].replace(" ", "")):
            junk += 1  # mostly unreadable: left for OCR
            continue
        text = "".join(c for c in r["text"] if not _unreadable(ord(c))).strip()
        if not text:
            continue
        x0, x1, y0, y1 = r["x0"], r["x1"], height - r["y0"], height - r["y1"]
        results.append([[(x0, y0), (x1, y0), (x1, y1), (x0, y1)], text, 1.0])
    return results, width, junk


def _page_text(pdf, index: int) -> PageText:
    page = pdf[index]
    try:
        boxes, width, junk = _text_boxes(page)
        return boxes, width, page.get_size()[1], junk
    finally:
        page.close()


def _edge_key(box: list, height: float) -> Optional[str]:
    """For text in the top / bottom strip of a page: the text with numbers blanked ("bot:hotelxpage#of#")."""
    y = (box[0][0][1] + box[0][2][1]) / 2
    if EDGE_BAND * height < y < (1 - EDGE_BAND) * height:
        return None
    key = re.sub(r"[^a-z#]+", "", re.sub(r"\d+", "#", box[1].lower()))
    if sum(c.isalpha() for c in key) < 3:
        return None  # a bare price ("209.00") near the bottom of a page is a dish's price, not a footer
    if menu_ocr._PAGE_RE.search(box[1]) is None and re.fullmatch(r"[a-z]*#[a-z#]*", key) and len(key) <= 6:
        return None  # "Rs 209", "209/-": still a price
    return ("top:" if y <= EDGE_BAND * height else "bot:") + key


def running_lines(texts: Dict[int, PageText]) -> set:
    """Headers and footers repeated across pages (hotel name, "Page 3 of 10", "Prices in ₹, GST extra"): they frame
    the menu and must not turn into dishes or categories. Returns their ``_edge_key``s."""
    total = len(texts)
    if total < 2:
        return set()
    pages: Dict[str, set] = {}
    sample: Dict[str, str] = {}
    for index, (boxes, _width, height, _junk) in texts.items():
        for box in boxes:
            key = _edge_key(box, height)
            if key:
                pages.setdefault(key, set()).add(index)
                sample.setdefault(key, box[1])
    out = set()
    for key, found in pages.items():
        n = len(found)
        if n < 2 or n < 0.4 * total:
            continue
        words = re.findall(r"[a-z]+", sample[key].lower())
        if words and all(w in menu_ocr.VARIANT_LABELS or w in menu_ocr.HEADER_WORDS for w in words):
            continue  # a "Half  Full" / "Item  Price" header at the top of every page is still needed
        # A heading at the top of two pages may be a section that continues; numbers, the footer or 3+ pages say
        # it's a running header.
        if "#" in key or key.startswith("bot:") or n >= 3:
            out.add(key)
    return out


def _render(page) -> Image.Image:
    width, height = page.get_size()
    scale = max(0.5, min(RENDER_LONG_SIDE / max(width, height, 1), 4.0))
    bitmap = page.render(scale=scale)
    try:
        img = bitmap.to_pil().convert("RGB")
    finally:
        bitmap.close()
    return img


def _priced(result: Dict[str, Any]) -> int:
    return sum(1 for item in result["items"] if item["price"] is not None)


def _needs_ocr(result: Dict[str, Any], junk: int) -> bool:
    """Should a text page also be looked at as a picture? Yes when part of it couldn't be read as text (junk
    characters) or when its prices are missing: designers often turn prices or the ₹ sign into drawings, or
    put the menu inside a picture, so the text layer holds the names but not the prices."""
    items = result["items"]
    if junk:
        return True
    if not items or not _priced(result):
        return True
    missing = len(items) - _priced(result)
    return missing / len(items) >= 0.2


def _overlap(a: Tuple[float, float, float, float], b: Tuple[float, float, float, float]) -> float:
    w = min(a[2], b[2]) - max(a[0], b[0])
    h = min(a[3], b[3]) - max(a[1], b[1])
    return w * h if w > 0 and h > 0 else 0.0


def _with_ocr(text_boxes: List[list], img: Image.Image, page_width: float) -> List[list]:
    """Text boxes + OCR boxes for whatever the text layer doesn't cover (drawn prices, pictures of text)."""
    scale = img.width / max(page_width, 1.0)
    rects = [(b[0][0][0], b[0][0][1], b[0][2][0], b[0][2][1], b[1]) for b in text_boxes]
    extra: List[list] = []
    for pts, text, score in menu_ocr.run_ocr(img):
        xs, ys = [p[0] / scale for p in pts], [p[1] / scale for p in pts]
        box = (min(xs), min(ys), max(xs), max(ys))
        area = max((box[2] - box[0]) * (box[3] - box[1]), 1.0)
        covering = [r for r in rects if _overlap(box, r[:4]) > 0]
        if sum(_overlap(box, r[:4]) for r in covering) < 0.3 * area:
            extra.append([[(box[0], box[1]), (box[2], box[1]), (box[2], box[3]), (box[0], box[3])], text, score])
            continue
        # Mostly already read as text. If OCR sees a price at the end that the text doesn't have (the price is
        # a drawing), keep just that price, placed right of the text.
        price = re.search(r"(?:₹|rs\.?|inr)?\s*[\d.,/ ]*\d[\d.,]*\s*(?:/-)?\s*$", text, re.I)
        if not price or not price.group(0).strip() or any(re.search(r"\d", r[4]) for r in covering):
            continue
        x0 = max(box[0], max(r[2] for r in covering))
        if box[2] - x0 < 2:
            continue
        extra.append([[(x0, box[1]), (box[2], box[1]), (box[2], box[3]), (x0, box[3])], price.group(0).strip(), score])
    return text_boxes + extra


def read_page(
    pdf, index: int, text: Optional[PageText] = None, running: Optional[set] = None
) -> Tuple[Dict[str, Any], str]:
    """Parse one page. Returns ``(parse_menu result, "text" | "ocr")``.

    Text pages are read from the file. When prices are missing or some text can't be read, the page is also
    read with OCR and the two are combined; the combined result is used if it finds more prices.
    ``text``: the page's text if already read; ``running``: repeated headers / footers to leave out.
    """
    if text is None:
        text = _page_text(pdf, index)
    boxes, width, height, junk = text
    if running:
        boxes = [b for b in boxes if _edge_key(b, height) not in running]
    page = pdf[index]
    try:
        letters = sum(sum(1 for c in b[1] if c.isalpha()) for b in boxes)
        if letters >= MIN_TEXT_LETTERS:
            result = menu_ocr.parse_menu(boxes, width, exact=True)
            if not _needs_ocr(result, junk):
                return _judged(result), "text"
            verdict = menu_check.judge_result(result)
            if not junk and verdict.reason in (menu_check.DOCUMENT, menu_check.SCREEN):
                # Plainly a letter / an app page (no dishes, running text): not worth reading again as a picture
                return _judged(result), "text"
            img = menu_ocr.preprocess_image(_render(page))
            mixed = menu_ocr.parse_menu(_with_ocr(boxes, img, width), width, exact=True)
            if _priced(mixed) > _priced(result):
                return _judged(mixed), "ocr"
            return _judged(result), "text"
        img = menu_ocr.preprocess_image(_render(page))
    finally:
        page.close()
    try:
        # A scanned page is checked from a sample of its lines first: a page that isn't a menu isn't read fully
        return _judged(menu_ocr.extract_menu_from_image(img, page=index + 1)), "ocr"
    except menu_ocr.NotAMenu as exc:
        return {**_EMPTY, "menu_check": {"kind": menu_check.NOT_MENU, "reason": exc.reason}}, "ocr"


_EMPTY: Dict[str, Any] = {"items": [], "categories": [], "lines": [], "warnings": []}


def _judged(result: Dict[str, Any]) -> Dict[str, Any]:
    """The page's result with ``menu_check``: is this page a menu (cover pages and "about us" pages aren't)."""
    verdict = menu_check.judge_result(result)
    return {**result, "menu_check": {"kind": verdict.kind, "reason": verdict.reason}}


def page_is_menu(result: Dict[str, Any]) -> bool:
    check = result.get("menu_check") or {}
    return check.get("kind") != menu_check.NOT_MENU


def iter_pages(
    data: bytes,
    should_stop: Optional[Callable[[], bool]] = None,
    earlier: Optional[Dict[int, Tuple[Dict[str, Any], str]]] = None,
) -> Iterator[Tuple[int, int, Dict[str, Any], str]]:
    """Yield ``(page_number, page_total, result, mode)`` page by page, so callers can report progress.

    ``earlier``: pages already read in a scan of the same file that stopped (``{page: (result, mode)}``); they
    are yielded as they were with mode ``"earlier"`` and not read again."""
    pdf = open_pdf(data)
    try:
        total = len(pdf)
        # The text of every page first (fast): headers / footers repeated across pages are found and left out.
        texts: Dict[int, PageText] = {}
        for index in range(total):
            try:
                texts[index] = _page_text(pdf, index)
            except Exception:
                logger.exception(f"[AI] Could not read the text of PDF page {index + 1}")
        running = running_lines(texts)
        for index in range(total):
            if should_stop and should_stop():
                return
            if earlier and (index + 1) in earlier:
                yield index + 1, total, earlier[index + 1][0], "earlier"
                continue
            try:
                result, mode = read_page(pdf, index, texts.get(index), running)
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
    # Pages that aren't menu pages (a letter, a photo with a caption) add no dishes
    results = [res if page_is_menu(res) else {**res, "items": [], "warnings": []} for res in results]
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
    if any(res["items"] for res in fixed):
        # A cover page, an "about us" or a photo page has no dishes: nothing to warn about when other pages do
        fixed = [res if res["items"] else {**res, "warnings": []} for res in fixed]
    merged = menu_ocr.merge_results(fixed)
    merged["warnings"] = [w.replace("Image ", "Page ", 1) if w.startswith("Image ") else w for w in merged["warnings"]]
    return merged
