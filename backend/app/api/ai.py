"""AI menu upload: photograph a printed/board menu (or upload a PDF menu) and get editable items back.

OCR runs locally (RapidOCR on onnxruntime, CPU) - no paid or external APIs. See app/services/menu_ocr.py,
menu_pdf.py (PDF pages) and menu_jobs.py (background reading with progress).

The app uses ``POST /ai/menu/jobs`` + ``GET /ai/menu/jobs/{id}``: the upload answers at once and the menu is
read in the background, so a slow server or a 100-page PDF never runs into a request time limit.
``POST /ai/menu/extract`` (wait for the result in one request) is kept for older app builds.
"""
import logging
import time
from typing import List

from fastapi import APIRouter, Depends, File, HTTPException, Request, UploadFile, status
from fastapi.concurrency import run_in_threadpool

from app.core.rate_limit import rate_limit
from app.core.security import TokenData, get_current_user
from app.services import menu_jobs, menu_ocr, menu_pdf
from app.services.access import entitlements

logger = logging.getLogger("tallyko")

router = APIRouter(prefix="/ai", tags=["AI"])

MAX_FILES = 5
MAX_FILE_BYTES = 10 * 1024 * 1024
READ_CHUNK = 1024 * 1024
RATE_LIMIT_REQUESTS = 5  # per IP per minute; each request can carry several photos
RATE_LIMIT_WINDOW = 60


def _display_name(file: UploadFile, index: int) -> str:
    name = (file.filename or "").strip()
    return name[:80] if name else f"file {index}"


async def _read_bounded(file: UploadFile, label: str, limit: int = MAX_FILE_BYTES) -> bytes:
    """Read an upload in chunks, refusing anything over ``limit`` bytes without buffering all of it."""
    buf = bytearray()
    while True:
        chunk = await file.read(READ_CHUNK)
        if not chunk:
            break
        buf.extend(chunk)
        if len(buf) > limit:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"'{label}' is larger than {limit // (1024 * 1024)} MB.",
            )
    return bytes(buf)


def _is_pdf(file: UploadFile) -> bool:
    name = (file.filename or "").lower()
    return name.endswith(".pdf") or (file.content_type or "").lower() == "application/pdf"


async def _extract(request: Request, files: List[UploadFile], current_user: TokenData) -> dict:
    trace_id = getattr(request.state, "trace_id", "N/A")
    log_extra = {"trace_id": trace_id, "tenant_id": current_user.tenant_id}

    if not files or len(files) > MAX_FILES:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Upload between 1 and {MAX_FILES} menu images per request.",
        )

    # Validate every file before spending CPU on OCR.
    images = []
    for index, file in enumerate(files, start=1):
        label = _display_name(file, index)
        data = await _read_bounded(file, label)
        try:
            images.append(await run_in_threadpool(menu_ocr.load_image, data))
        except menu_ocr.MenuImageError as exc:
            logger.info(f"[AI] Rejected menu upload '{label}': {exc}", extra=log_extra)
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"'{label}': {exc}")

    started = time.monotonic()
    results = []
    for index, image in enumerate(images, start=1):
        try:
            results.append(await run_in_threadpool(menu_ocr.extract_menu_from_image, image, True, None, index))
        except menu_ocr.NotAMenu as exc:
            logger.info(f"[AI] Menu photo {index} refused: not a menu ({exc.reason})", extra=log_extra)
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail={
                "code": "NOT_A_MENU", "message": str(exc), "details": {"reason": exc.reason, "page": exc.page},
            })
        except Exception:
            logger.exception(f"[AI] OCR failed on image {index}", extra=log_extra)
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Could not read the menu image. Please try again with a clearer photo.",
            )

    merged = menu_ocr.merge_results(results)
    logger.info(
        f"[AI] Menu extracted: {len(images)} image(s), {len(merged['items'])} item(s), "
        f"{len(merged['categories'])} category(ies) in {time.monotonic() - started:.2f}s",
        extra=log_extra,
    )
    return merged


@router.post("/menu/extract")
async def extract_menu(
    request: Request,
    files: List[UploadFile] = File(..., description="1-5 menu photos (JPEG, PNG, WEBP or HEIC, max 10 MB each)"),
    current_user: TokenData = Depends(get_current_user),
):
    """Extract menu items (name, price, category, Half/Full-style variants) from menu photos.

    Response: ``{"items": [{"name", "price", "category", "variants": [{"name", "price"}], "confidence"}],
    "categories": [...], "lines": [...raw OCR lines], "warnings": [...]}``. ``price`` is null when no
    price was read; for multi-price items it is the highest variant price.
    """
    await rate_limit(request, requests=RATE_LIMIT_REQUESTS, window=RATE_LIMIT_WINDOW)
    return await _extract(request, files, current_user)


@router.post("/menu/jobs", status_code=status.HTTP_202_ACCEPTED)
async def start_menu_scan(
    request: Request,
    files: List[UploadFile] = File(..., description="1-5 menu photos (JPEG, PNG, WEBP or HEIC, max 10 MB each) or one PDF (max 30 MB, 100 pages)"),
    current_user: TokenData = Depends(get_current_user),
):
    """Start reading a menu in the background. Answers at once with the job; poll ``GET /ai/menu/jobs/{id}``.

    Photos are validated (decoded) and a PDF is opened and its pages counted before the job is queued, so a
    bad file is refused here with a 400 instead of failing later.
    """
    await rate_limit(request, requests=RATE_LIMIT_REQUESTS, window=RATE_LIMIT_WINDOW)
    log_extra = {"trace_id": getattr(request.state, "trace_id", "N/A"), "tenant_id": current_user.tenant_id}
    if not files:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Choose menu photos or a PDF.")

    if any(_is_pdf(f) for f in files):
        if "menu_pdf" not in (await entitlements(current_user.tenant_id))["features"]:
            logger.info("[AI] Menu PDF refused: PDF upload is off for this business", extra=log_extra)
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail={
                "code": "MENU_PDF_OFF",
                "message": "Reading a menu from a PDF isn't turned on for your business. Upload photos of the menu instead.",
            })
        if len(files) != 1:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Upload one PDF at a time, without photos.")
        file = files[0]
        label = _display_name(file, 1)
        data = await _read_bounded(file, label, menu_pdf.MAX_PDF_BYTES)
        try:
            pages = await run_in_threadpool(menu_pdf.page_count, data)
        except menu_pdf.MenuPdfError as exc:
            logger.info(f"[AI] Rejected menu PDF '{label}': {exc}", extra=log_extra)
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"'{label}': {exc}")
        job = menu_jobs.start_pdf_job(current_user.tenant_id, data, label, pages)
        logger.info(f"[AI] Menu PDF queued: {pages} page(s), job {job['id']}", extra=log_extra)
        return menu_jobs.public_view(job)

    if len(files) > MAX_FILES:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"Upload between 1 and {MAX_FILES} menu photos at a time.")
    images = []
    for index, file in enumerate(files, start=1):
        label = _display_name(file, index)
        data = await _read_bounded(file, label)
        try:
            images.append((menu_jobs.file_key(data), await run_in_threadpool(menu_ocr.load_image, data)))
        except menu_ocr.MenuImageError as exc:
            logger.info(f"[AI] Rejected menu upload '{label}': {exc}", extra=log_extra)
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"'{label}': {exc}")
    job = menu_jobs.start_photo_job(current_user.tenant_id, images)
    logger.info(f"[AI] Menu photos queued: {len(images)} photo(s), job {job['id']}", extra=log_extra)
    return menu_jobs.public_view(job)


def _own_job(job_id: str, current_user: TokenData) -> dict:
    job = menu_jobs.get_job(job_id) if len(job_id) <= 64 else None
    # Another business's job looks exactly like a missing one
    if not job or job.get("tenant_id") != str(current_user.tenant_id):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "SCAN_NOT_FOUND", "message": "This menu scan has expired or the server restarted. Please upload the menu again."},
        )
    return job


@router.get("/menu/jobs/{job_id}")
async def menu_scan_status(job_id: str, current_user: TokenData = Depends(get_current_user)):
    """Progress of a menu scan: ``status`` queued | running | done | failed | cancelled, ``done`` / ``total``
    pages, ``items_found``, ``queue_position``; ``result`` (same shape as ``/ai/menu/extract``) once done."""
    job = await run_in_threadpool(_own_job, job_id, current_user)
    return menu_jobs.public_view(job)


@router.delete("/menu/jobs/{job_id}")
async def cancel_menu_scan(job_id: str, current_user: TokenData = Depends(get_current_user)):
    """Stop a scan (the page being read finishes first)."""
    await run_in_threadpool(_own_job, job_id, current_user)
    await run_in_threadpool(menu_jobs.cancel_job, job_id)
    return {"ok": True}


@router.post("/upload-menu")
async def upload_menu(
    request: Request,
    file: UploadFile = File(...),
    current_user: TokenData = Depends(get_current_user),
):
    """Single-image alias of ``POST /ai/menu/extract`` (kept for older app builds).

    Returns the same shape plus the legacy ``message`` / ``raw_ocr_text`` / ``extracted_items`` keys.
    """
    await rate_limit(request, requests=RATE_LIMIT_REQUESTS, window=RATE_LIMIT_WINDOW)
    result = await _extract(request, [file], current_user)
    result["message"] = "Menu processed successfully."
    result["raw_ocr_text"] = "\n".join(result["lines"])[:500]
    result["extracted_items"] = [
        {"category": item["category"] or "Scanned", "name": item["name"], "price": item["price"], "description": ""}
        for item in result["items"]
    ]
    return result
