"""End-to-end tests for the menu photo extractor (POST /api/v1/ai/menu/extract and /ai/upload-menu).

The menu image is rendered with Pillow and run through the real RapidOCR engine.
"""
import io
import os
import random

import pytest
from PIL import Image, ImageDraw, ImageFont

from app.core.config import settings

EXTRACT_URL = "/api/v1/ai/menu/extract"
LEGACY_URL = "/api/v1/ai/upload-menu"

FONT_PATHS = {
    "regular": "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "bold": "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
}


def _font(kind: str, size: int):
    path = FONT_PATHS[kind]
    if os.path.exists(path):
        return ImageFont.truetype(path, size)
    return ImageFont.load_default(size=size)  # Pillow >= 10.1 bundles a scalable default font


@pytest.fixture(autouse=True)
def _per_test_client_ip(monkeypatch):
    """The AI endpoints are rate-limited per client IP (5/min). Honour X-Forwarded-For in these tests so
    each call gets its own bucket instead of every test sharing the ASGI client's 127.0.0.1."""
    monkeypatch.setattr(settings, "TRUST_PROXY", True)


def _client_ip() -> dict:
    return {"X-Forwarded-For": f"10.{random.randint(0, 255)}.{random.randint(0, 255)}.{random.randint(1, 254)}"}


def _headers(tenant: dict) -> dict:
    return {**tenant["headers"], **_client_ip()}


def render_menu(fmt: str = "PNG") -> bytes:
    """A dhaba-style menu: two categories, a Half/Full section, prices in the same box and in separate boxes."""
    img = Image.new("RGB", (1100, 1000), "white")
    d = ImageDraw.Draw(img)
    regular, bold, title = _font("regular", 32), _font("bold", 36), _font("bold", 44)
    ink = (20, 20, 20)
    y = 40
    d.text((330, y), "HIGHWAY DHABA", font=title, fill=ink)
    y += 100
    d.text((60, y), "STARTERS", font=bold, fill=ink)
    y += 70
    d.text((60, y), "Paneer Tikka", font=regular, fill=ink)
    d.text((760, y), "240", font=regular, fill=ink)  # separate box
    y += 60
    d.text((60, y), "Veg Spring Roll Rs. 150/-", font=regular, fill=ink)  # same box
    y += 60
    d.text((60, y), "Hara Bhara Kabab ..... 180", font=regular, fill=ink)  # same box, dot leaders
    y += 100
    d.text((60, y), "MAIN COURSE", font=bold, fill=ink)
    d.text((620, y), "Half", font=bold, fill=ink)
    d.text((780, y), "Full", font=bold, fill=ink)
    y += 70
    d.text((60, y), "Dal Makhani", font=regular, fill=ink)
    d.text((620, y), "110", font=regular, fill=ink)
    d.text((780, y), "180", font=regular, fill=ink)
    y += 60
    d.text((60, y), "Kadai Paneer", font=regular, fill=ink)
    d.text((620, y), "160", font=regular, fill=ink)
    d.text((780, y), "280", font=regular, fill=ink)
    y += 60
    d.text((60, y), "Butter Naan", font=regular, fill=ink)
    d.text((780, y), "40", font=regular, fill=ink)
    d.text((250, 900), "Ph: +91 98765 43210", font=regular, fill=ink)

    buf = io.BytesIO()
    img.save(buf, format=fmt)
    return buf.getvalue()


def _norm(text: str) -> str:
    return "".join(text.split()).lower()


def _by_name(items: list) -> dict:
    return {_norm(item["name"]): item for item in items}


def _png(size=(64, 64)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, "white").save(buf, format="PNG")
    return buf.getvalue()


@pytest.mark.asyncio
async def test_extract_menu_from_rendered_photo(client, tenant_a):
    resp = await client.post(
        EXTRACT_URL,
        headers=_headers(tenant_a),
        files=[("files", ("menu.png", render_menu(), "image/png"))],
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert set(body) >= {"items", "categories", "lines", "warnings"}
    items = _by_name(body["items"])

    expected = {
        "paneertikka": 240.0,
        "vegspringroll": 150.0,
        "harabharakabab": 180.0,
        "dalmakhani": 180.0,
        "kadaipaneer": 280.0,
        "butternaan": 40.0,
    }
    for name, price in expected.items():
        assert name in items, f"{name} missing from {list(items)}; lines={body['lines']}"
        assert items[name]["price"] == price, items[name]

    dal = items["dalmakhani"]
    assert [(_norm(v["name"]), v["price"]) for v in dal["variants"]] == [("half", 110.0), ("full", 180.0)]
    assert [v["price"] for v in items["kadaipaneer"]["variants"]] == [160.0, 280.0]
    assert items["paneertikka"]["variants"] == []

    assert _norm(items["paneertikka"]["category"]) == "starters"
    assert _norm(items["dalmakhani"]["category"]) == "maincourse"
    assert [_norm(c) for c in body["categories"]] == ["starters", "maincourse"]

    # Title and phone number are not items; raw lines still carry them.
    assert not any("dhaba" in n or "98765" in n for n in items)
    assert any("98765" in line for line in body["lines"])
    for item in body["items"]:
        assert 0.0 < item["confidence"] <= 1.0


@pytest.mark.asyncio
async def test_extract_accepts_multiple_images_including_heic(client, tenant_a):
    resp = await client.post(
        EXTRACT_URL,
        headers=_headers(tenant_a),
        files=[
            ("files", ("menu.jpg", render_menu("JPEG"), "image/jpeg")),
            # Phones often send HEIC with a generic content type; the bytes are what count.
            ("files", ("IMG_0001.HEIC", render_menu("HEIF"), "application/octet-stream")),
        ],
    )
    assert resp.status_code == 200, resp.text
    items = _by_name(resp.json()["items"])
    # The two photos show the same menu, so items are de-duplicated.
    assert items["paneertikka"]["price"] == 240.0
    assert sum(1 for item in resp.json()["items"] if _norm(item["name"]) == "paneertikka") == 1


@pytest.mark.asyncio
async def test_legacy_upload_menu_alias(client, tenant_a):
    resp = await client.post(
        LEGACY_URL,
        headers=_headers(tenant_a),
        files={"file": ("menu.png", render_menu(), "image/png")},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert set(body) >= {"items", "categories", "lines", "warnings", "extracted_items"}
    assert "paneertikka" in _by_name(body["items"])


@pytest.mark.asyncio
async def test_extract_requires_auth(client):
    resp = await client.post(
        EXTRACT_URL,
        headers=_client_ip(),
        files=[("files", ("menu.png", _png(), "image/png"))],
    )
    assert resp.status_code == 401


@pytest.mark.asyncio
async def test_non_image_file_is_rejected(client, tenant_a):
    # Declared as PNG, but the bytes are text: validation must not trust content_type.
    resp = await client.post(
        EXTRACT_URL,
        headers=_headers(tenant_a),
        files=[("files", ("menu.png", b"Paneer Tikka 240\nDal Makhani 180\n", "image/png"))],
    )
    assert resp.status_code == 400, resp.text
    assert "not a supported image" in resp.json()["error"]["message"]


@pytest.mark.asyncio
async def test_unsupported_image_format_is_rejected(client, tenant_a):
    buf = io.BytesIO()
    Image.new("RGB", (64, 64), "white").save(buf, format="GIF")
    resp = await client.post(
        EXTRACT_URL,
        headers=_headers(tenant_a),
        files=[("files", ("menu.gif", buf.getvalue(), "image/gif"))],
    )
    assert resp.status_code == 400, resp.text


@pytest.mark.asyncio
async def test_too_many_files_is_rejected(client, tenant_a):
    files = [("files", (f"menu{i}.png", _png(), "image/png")) for i in range(6)]
    resp = await client.post(EXTRACT_URL, headers=_headers(tenant_a), files=files)
    assert resp.status_code == 400, resp.text
    assert "between 1 and 5" in resp.json()["error"]["message"]


@pytest.mark.asyncio
async def test_oversized_file_is_rejected(client, tenant_a):
    resp = await client.post(
        EXTRACT_URL,
        headers=_headers(tenant_a),
        files=[("files", ("huge.jpg", b"\xff" * (10 * 1024 * 1024 + 1), "image/jpeg"))],
    )
    assert resp.status_code == 400, resp.text
    assert "larger than 10 MB" in resp.json()["error"]["message"]


@pytest.mark.asyncio
async def test_decompression_bomb_is_rejected(client, tenant_a):
    buf = io.BytesIO()
    Image.new("1", (9000, 8000)).save(buf, format="PNG")  # ~9 KB file, 72 megapixels
    resp = await client.post(
        EXTRACT_URL,
        headers=_headers(tenant_a),
        files=[("files", ("bomb.png", buf.getvalue(), "image/png"))],
    )
    assert resp.status_code == 400, resp.text
    assert "too large" in resp.json()["error"]["message"]


@pytest.mark.asyncio
async def test_missing_files_field_is_a_validation_error(client, tenant_a):
    resp = await client.post(EXTRACT_URL, headers=_headers(tenant_a))
    assert resp.status_code == 422


@pytest.mark.asyncio
async def test_extract_is_rate_limited_per_ip(client, tenant_a):
    same_ip = {**tenant_a["headers"], **_client_ip()}
    statuses = []
    for _ in range(6):
        resp = await client.post(
            EXTRACT_URL, headers=same_ip, files=[("files", ("menu.png", b"not an image", "image/png"))]
        )
        statuses.append(resp.status_code)
    assert statuses[:5] == [400] * 5
    assert statuses[5] == 429


def test_ocr_warm_up_loads_the_engine_before_the_first_scan():
    """The API loads the OCR models at startup (settings.OCR_WARMUP) so the first scan after a restart is fast."""
    from app.services import menu_ocr

    assert settings.OCR_WARMUP is True
    assert menu_ocr.warm_up() is True
    assert menu_ocr._engine is not None


# ---- Background scans (POST /ai/menu/jobs): a picture that isn't a menu is refused at once ----------------------

JOBS_URL = "/api/v1/ai/menu/jobs"


def render_app_screenshot() -> bytes:
    """A dark app screen like the one owners tried: sidebar, buttons, a progress card. PNG, no camera."""
    img = Image.new("RGB", (1600, 900), (20, 18, 28))
    d = ImageDraw.Draw(img)
    d.rectangle((0, 0, 300, 900), fill=(29, 26, 40))
    small, big = _font("regular", 24), _font("bold", 40)
    side = ["Online orders", "Kitchen", "Menu & items", "Inventory", "Customers", "Offers & rewards", "Reports",
            "Owner's watch", "Settings", "Development access", "Rajesh Sharma", "Online"]
    for k, label in enumerate(side):
        d.text((30, 40 + 62 * k), label, font=small, fill=(235, 235, 235))
    d.text((380, 40), "Scan menu photo", font=big, fill=(240, 240, 240))
    d.text((380, 100), "Large menus and scanned pages can take a few minutes", font=small, fill=(200, 200, 200))
    for k, label in enumerate(["Photos", "Reading", "Review", "Done"]):
        d.text((380 + 200 * k, 160), label, font=small, fill=(200, 200, 200))
    d.rectangle((600, 240, 1300, 760), fill=(29, 26, 40))
    for k, label in enumerate(["Reading your menu...", "Reading names and prices...", "0 photos / 1 - 0 items found - 0:59",
                               "You can leave this screen and use the app.", "Keep using the app", "Cancel"]):
        d.text((640, 280 + 70 * k), label, font=small, fill=(235, 235, 235))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def render_picture_without_text() -> bytes:
    img = Image.new("RGB", (1200, 900), (120, 160, 90))
    d = ImageDraw.Draw(img)
    d.ellipse((300, 200, 900, 700), fill=(220, 140, 40))
    d.ellipse((450, 350, 750, 550), fill=(250, 230, 160))
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=90)
    return buf.getvalue()


@pytest.fixture
def _jobs_without_db(monkeypatch):
    """The scan worker keeps pages in memory only in these tests (its own DB connection isn't the test DB)."""
    from app.services import menu_jobs

    monkeypatch.setattr(menu_jobs, "_db", lambda fn: None)


async def _wait_for_job(client, headers, job_id, timeout=240):
    import asyncio
    import time

    started = time.monotonic()
    while time.monotonic() - started < timeout:
        resp = await client.get(f"{JOBS_URL}/{job_id}", headers=headers)
        assert resp.status_code == 200, resp.text
        job = resp.json()
        if job["status"] not in ("queued", "running"):
            return job, time.monotonic() - started
        await asyncio.sleep(0.2)
    raise AssertionError("menu scan did not finish")


@pytest.mark.asyncio
async def test_app_screenshot_is_refused_as_not_a_menu(client, tenant_a, _jobs_without_db):
    from app.services import menu_ocr

    menu_ocr.warm_up()
    headers = _headers(tenant_a)
    resp = await client.post(JOBS_URL, headers=headers, files=[("files", ("screen.png", render_app_screenshot(), "image/png"))])
    assert resp.status_code == 202, resp.text
    job, seconds = await _wait_for_job(client, headers, resp.json()["id"])
    assert job["status"] == "failed", job
    assert (job["error_code"], job["error_reason"], job["error_page"]) == ("NOT_A_MENU", "screen", 1)
    assert "screenshot" in job["error"]
    assert job["result"] is None and job["items_found"] == 0
    # Refused from a sample of the text, before the whole picture is read (about a second on a normal server;
    # the bound is loose for busy test machines)
    assert seconds < 60, seconds


@pytest.mark.asyncio
async def test_photo_without_writing_is_refused(client, tenant_a, _jobs_without_db):
    headers = _headers(tenant_a)
    resp = await client.post(JOBS_URL, headers=headers, files=[("files", ("food.jpg", render_picture_without_text(), "image/jpeg"))])
    assert resp.status_code == 202, resp.text
    job, _ = await _wait_for_job(client, headers, resp.json()["id"])
    assert (job["status"], job["error_code"], job["error_reason"]) == ("failed", "NOT_A_MENU", "no_text")


@pytest.mark.asyncio
async def test_second_photo_that_is_not_a_menu_is_named(client, tenant_a, _jobs_without_db):
    headers = _headers(tenant_a)
    resp = await client.post(JOBS_URL, headers=headers, files=[
        ("files", ("menu.png", render_menu(), "image/png")),
        ("files", ("screen.png", render_app_screenshot(), "image/png")),
    ])
    assert resp.status_code == 202, resp.text
    job, _ = await _wait_for_job(client, headers, resp.json()["id"])
    assert (job["status"], job["error_code"], job["error_page"]) == ("failed", "NOT_A_MENU", 2)
    assert job["error"].startswith("Photo 2 ")


@pytest.mark.asyncio
async def test_menu_photo_scan_groups_items_by_category(client, tenant_a, _jobs_without_db):
    headers = _headers(tenant_a)
    resp = await client.post(JOBS_URL, headers=headers, files=[("files", ("menu.png", render_menu(), "image/png"))])
    assert resp.status_code == 202, resp.text
    job, _ = await _wait_for_job(client, headers, resp.json()["id"])
    assert job["status"] == "done", job
    assert job["error_code"] is None
    items = job["result"]["items"]
    assert [_norm(c) for c in job["result"]["categories"]] == ["starters", "maincourse"]
    # Section by section, each dish under its section
    cats = [_norm(i["category"]) for i in items]
    assert cats == sorted(cats, key=["starters", "maincourse"].index)
    assert _norm(_by_name(items)["butternaan"]["category"]) == "maincourse"  # the menu's own section wins


@pytest.mark.asyncio
async def test_legacy_extract_refuses_a_screenshot_with_a_code(client, tenant_a):
    resp = await client.post(EXTRACT_URL, headers=_headers(tenant_a), files=[("files", ("screen.png", render_app_screenshot(), "image/png"))])
    assert resp.status_code == 422, resp.text
    error = resp.json()["error"]
    assert error["code"] == "NOT_A_MENU"
    assert error["details"] == {"reason": "screen", "page": 1}
