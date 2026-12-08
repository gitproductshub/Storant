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
    for lines in pages:
        content = "".join(
            f"BT /F1 {size} Tf {x} {842 - y} Td ({text.replace('(', '[').replace(')', ']')}) Tj ET\n" for x, y, size, text in lines
        )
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
