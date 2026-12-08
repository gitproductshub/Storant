"""PDF menus (app/services/menu_pdf.py): text read straight from the PDF, sections carried across pages."""
import io

import pytest

pytest.importorskip("pypdfium2")

from app.services import menu_pdf  # noqa: E402


def _text_pdf(pages):
    """A minimal PDF whose pages hold real text. ``pages`` = [[(x, y_from_top, size, text), ...], ...]."""
    objects = {1: "<< /Type /Catalog /Pages 2 0 R >>", 3: "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"}
    kids = []
    next_id = 4
    def show(text):
        if isinstance(text, list):  # kerned text: ["STA", 80, "RTERS"] -> [(STA) 80 (RTERS)] TJ
            return "[" + " ".join(str(t) if isinstance(t, int) else f"({t})" for t in text) + "] TJ"
        return f"({text.replace('(', '[').replace(')', ']')}) Tj"

    for lines in pages:
        content = "".join(f"BT /F1 {size} Tf {x} {842 - y} Td {show(text)} ET\n" for x, y, size, text in lines)
        content_id, page_id = next_id, next_id + 1
        next_id += 2
        objects[content_id] = f"<< /Length {len(content)} >>\nstream\n{content}endstream"
        objects[page_id] = (
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] /Resources << /Font << /F1 3 0 R >> >> "
            f"/Contents {content_id} 0 R >>"
        )
        kids.append(f"{page_id} 0 R")
    objects[2] = f"<< /Type /Pages /Kids [{' '.join(kids)}] /Count {len(kids)} >>"

    out = io.BytesIO()
    out.write(b"%PDF-1.4\n")
    offsets = {}
    for oid in sorted(objects):
        offsets[oid] = out.tell()
        out.write(f"{oid} 0 obj\n{objects[oid]}\nendobj\n".encode("latin-1"))
    xref = out.tell()
    count = max(objects) + 1
    out.write(f"xref\n0 {count}\n0000000000 65535 f \n".encode())
    for oid in range(1, count):
        out.write(f"{offsets[oid]:010d} 00000 n \n".encode())
    out.write(f"trailer\n<< /Size {count} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode())
    return out.getvalue()


def _menu_page(heading, rows, top=80):
    lines = [(60, top, 18, heading)] if heading else []
    y = top + 40
    for name, price in rows:
        lines.append((60, y, 11, name))
        lines.append((420, y, 11, price))
        y += 22
    return lines


def _read(data):
    results, modes = [], []
    for _n, _total, result, mode in menu_pdf.iter_pages(data):
        results.append(result)
        modes.append(mode)
    return menu_pdf.merge_pages(results), modes


def test_text_pdf_reads_items_prices_and_categories_without_ocr():
    data = _text_pdf([
        _menu_page("Snacks", [("Veg Sandwich", "85.00"), ("Cheese Grilled Sandwich", "154.00"), ("Peri Peri Fries", "159.00")])
        + _menu_page("Cold Beverages", [("Mineral Water", "20.00"), ("Butter Milk", "36.00")], top=300),
    ])
    merged, modes = _read(data)
    assert modes == ["text"]
    got = {(i["category"], i["name"], i["price"]) for i in merged["items"]}
    assert ("Snacks", "Veg Sandwich", 85.0) in got
    assert ("Snacks", "Peri Peri Fries", 159.0) in got
    assert ("Cold Beverages", "Butter Milk", 36.0) in got
    assert merged["categories"] == ["Snacks", "Cold Beverages"]


def test_section_continues_on_the_next_page():
    data = _text_pdf([
        _menu_page("Pizza", [("Veg Pizza", "179.00"), ("Mexican Pizza", "194.00"), ("Italian Pizza", "194.00")]),
        _menu_page(None, [("Mushroom Pizza", "199.00"), ("Margherita Pizza", "209.00"), ("Spicy Flame Pizza", "229.00")]),
    ])
    merged, modes = _read(data)
    assert modes == ["text", "text"]
    by_name = {i["name"]: i for i in merged["items"]}
    assert by_name["Margherita Pizza"]["category"] == "Pizza"
    assert by_name["Margherita Pizza"]["price"] == 209.0


def test_page_count_and_bad_files():
    assert menu_pdf.page_count(_text_pdf([_menu_page("A", [("Tea", "10")])] * 3)) == 3
    with pytest.raises(menu_pdf.MenuPdfError):
        menu_pdf.page_count(b"")
    with pytest.raises(menu_pdf.MenuPdfError):
        menu_pdf.page_count(b"\x89PNG not a pdf")
    with pytest.raises(menu_pdf.MenuPdfError):
        menu_pdf.page_count(b"%PDF-1.4 broken")


def test_too_many_pages_is_refused(monkeypatch):
    monkeypatch.setattr(menu_pdf, "MAX_PDF_PAGES", 2)
    with pytest.raises(menu_pdf.MenuPdfError, match="limit is 2"):
        menu_pdf.page_count(_text_pdf([_menu_page("A", [("Tea", "10")])] * 3))


def test_kerned_words_are_not_split():
    """Designed PDFs kern letter pairs ("STA" + "RTERS"); the words must still read whole."""
    data = _text_pdf([[
        (60, 80, 18, ["STA", 80, "RTERS"]),
        (60, 120, 11, ["Paneer T", 60, "ikka"]), (420, 120, 11, "240"),
        (60, 142, 11, "Veg Spring Roll"), (420, 142, 11, "180"),
    ]])
    merged, modes = _read(data)
    assert modes == ["text"]
    assert merged["categories"] == ["Starters"]
    assert {(i["name"], i["price"]) for i in merged["items"]} == {("Paneer Tikka", 240.0), ("Veg Spring Roll", 180.0)}


def test_price_below_the_name_in_a_pdf():
    data = _text_pdf([[
        (60, 80, 18, "Starters"),
        (60, 120, 12, "Paneer Tikka"), (60, 136, 11, "Rs. 240"),
        (60, 170, 12, "Hara Bhara Kabab"), (60, 186, 11, "Rs. 199"),
    ]])
    merged, _ = _read(data)
    assert {(i["category"], i["name"], i["price"]) for i in merged["items"]} == {
        ("Starters", "Paneer Tikka", 240.0), ("Starters", "Hara Bhara Kabab", 199.0)}


def test_uploading_the_same_pdf_again_continues_where_the_scan_stopped(monkeypatch):
    """Pages read before a scan stopped are not read again; another business never gets them."""
    import time
    import uuid

    from app.services import menu_jobs

    def no_redis():
        raise menu_jobs._RedisSkipped()

    monkeypatch.setattr(menu_jobs, "_redis_client", no_redis)
    monkeypatch.setattr(menu_jobs, "_db", lambda fn: None)  # memory copy only (no database in unit tests)
    data = _text_pdf([
        _menu_page("Pizza", [("Veg Pizza", "179")]),
        _menu_page("Pasta", [("Red Pasta", "189")]),
        _menu_page("Drinks", [("Cold Coffee", "90")]),
    ])
    tenant = str(uuid.uuid4())
    key = menu_jobs.file_key(data)
    page_one = {"items": [{"name": "Veg Pizza", "price": 179.0, "category": "Pizza", "variants": [], "confidence": 1.0}],
                "categories": ["Pizza"], "lines": ["Pizza", "Veg Pizza 179"], "warnings": []}
    menu_jobs.save_page(tenant, key, 1, page_one, "text")

    read = []
    real_read_page = menu_pdf.read_page
    monkeypatch.setattr(menu_pdf, "read_page", lambda pdf, i: (read.append(i + 1), real_read_page(pdf, i))[1])

    def run(tenant_id):
        job_id = menu_jobs.start_pdf_job(tenant_id, data, "menu.pdf", 3)["id"]
        for _ in range(200):
            job = menu_jobs.get_job(job_id)
            if job["status"] not in ("queued", "running"):
                return job
            time.sleep(0.05)
        raise AssertionError("scan did not finish")

    job = run(tenant)
    assert job["status"] == "done" and job["resumed"] == 1
    assert read == [2, 3]
    assert {i["name"] for i in job["result"]["items"]} == {"Veg Pizza", "Red Pasta", "Cold Coffee"}

    read.clear()
    assert run(str(uuid.uuid4()))["resumed"] == 0
    assert read == [1, 2, 3]
