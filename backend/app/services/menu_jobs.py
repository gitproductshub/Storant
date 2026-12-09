"""Background menu scans (photos or PDF) with progress (docs/features/010_AI_Menu_Generator.md).

Reading a menu can take minutes on a small server (OCR is CPU heavy) and a PDF can have 100 pages, which no
HTTP request should wait for. So the API only validates the upload, queues a job and answers at once; the
app then asks for the job's progress every few seconds until it is done.

* One worker thread per API process reads jobs one at a time (OCR already uses every core; one at a time
  keeps memory predictable on a 512 MB server). Others wait in the queue and see their place in it.
* Job state lives in Redis (any API worker can answer the progress question) and in this process's memory
  (used when Redis is down). Results expire after JOB_TTL.
* Every page (or photo) read is also saved in the database (``menu_scan_pages``, kept 7 days) under the file's
  fingerprint. If a scan stops part way (server restart, network gone, failure) and the same file is uploaded
  again, the pages already read are taken from there and reading continues from the next page. The app uploads
  again by itself when the server has forgotten a job and it still has the file.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import queue
import threading
import time
import uuid
from typing import Any, Callable, Dict, List, Optional, Tuple

from app.core.config import settings
from app.services import menu_ocr, menu_pdf

logger = logging.getLogger("tallyko")

JOB_TTL = 6 * 3600
# Bump when the parser changes, so a re-upload is read again instead of reusing pages read by the old parser
PARSER_VERSION = 6
PAGE_KEEP_DAYS = 7
# A PDF whose first pages up to this many are none of them a menu is refused without reading the rest
PDF_CHECK_PAGES = 3
MAX_LINES = 3000  # raw OCR lines kept in a result (shown in the review screen); a 100-page PDF has many
_KEY = "menuscan:{}"

_memory: Dict[str, Dict[str, Any]] = {}
_memory_lock = threading.Lock()
_queue: "queue.Queue[tuple[str, Callable[[str], None]]]" = queue.Queue()
_worker: Optional[threading.Thread] = None
_worker_lock = threading.Lock()
_redis = None


_redis_down_until = 0.0
REDIS_RETRY_AFTER = 30  # seconds to skip Redis after it failed, so a dead Redis doesn't add a 2 s wait per update


class _RedisSkipped(Exception):
    pass


def _redis_failed() -> None:
    global _redis_down_until
    _redis_down_until = time.time() + REDIS_RETRY_AFTER


def file_key(data: bytes) -> str:
    """Fingerprint of an uploaded file: the same file uploaded again continues its scan."""
    return f"v{PARSER_VERSION}:{hashlib.sha256(data).hexdigest()}"


# ---- Pages already read (resume) -------------------------------------------------------------------------
# The database copy survives restarts; the memory copy covers a database that is down. Only the worker thread
# touches the database, through its own event loop and connection (the API's pool belongs to another loop).

_pages_memory: Dict[Tuple[str, str, int], Tuple[Dict[str, Any], str, float]] = {}
_PAGES_MEMORY_MAX = 2000
_db_loop: Optional[asyncio.AbstractEventLoop] = None
_db_engine = None
_db_down_until = 0.0


def _db(fn: Callable[[Any], Any]) -> Any:
    """Run ``await fn(connection)`` on the worker's own loop. Returns None when the database can't be used."""
    global _db_loop, _db_engine, _db_down_until
    if time.time() < _db_down_until:
        return None

    async def run() -> Any:
        global _db_engine
        if _db_engine is None:
            from sqlalchemy.ext.asyncio import create_async_engine
            from sqlalchemy.pool import NullPool

            _db_engine = create_async_engine(settings.DATABASE_URL, poolclass=NullPool)
        async with _db_engine.begin() as conn:
            return await fn(conn)

    try:
        if _db_loop is None:
            _db_loop = asyncio.new_event_loop()
        return _db_loop.run_until_complete(asyncio.wait_for(run(), timeout=15))
    except Exception as exc:
        _db_down_until = time.time() + 60
        logger.warning(f"[AI] Menu scan pages not saved/loaded from the database: {exc}")
        return None


def _tenant_uuid(tenant_id: str) -> Optional[uuid.UUID]:
    try:
        return uuid.UUID(str(tenant_id))
    except ValueError:
        return None


def load_pages(tenant_id: str, key: str) -> Dict[int, Tuple[Dict[str, Any], str]]:
    """Pages of this file already read for this business: ``{page: (result, mode)}``."""
    found = {p: (r, m) for (t, k, p), (r, m, _ts) in list(_pages_memory.items()) if t == str(tenant_id) and k == key}
    tid = _tenant_uuid(tenant_id)
    if tid is None:
        return found

    async def select(conn):
        from sqlalchemy import text

        rows = await conn.execute(
            text("SELECT page, mode, result FROM menu_scan_pages WHERE tenant_id = :t AND file_key = :k"),
            {"t": tid, "k": key},
        )
        return rows.all()

    for page, mode, result in _db(select) or []:
        found.setdefault(int(page), (json.loads(result) if isinstance(result, str) else result, mode))
    return found


def save_page(tenant_id: str, key: str, page: int, result: Dict[str, Any], mode: str) -> None:
    _pages_memory[(str(tenant_id), key, page)] = (result, mode, time.time())
    if len(_pages_memory) > _PAGES_MEMORY_MAX:
        for old in sorted(_pages_memory, key=lambda k: _pages_memory[k][2])[: len(_pages_memory) - _PAGES_MEMORY_MAX]:
            _pages_memory.pop(old, None)
    tid = _tenant_uuid(tenant_id)
    if tid is None:
        return

    async def upsert(conn):
        from sqlalchemy import text

        await conn.execute(
            text(
                "INSERT INTO menu_scan_pages (id, tenant_id, file_key, page, mode, result, created_at) "
                "VALUES (:id, :t, :k, :p, :m, CAST(:r AS JSON), now()) "
                "ON CONFLICT (tenant_id, file_key, page) DO UPDATE SET mode = EXCLUDED.mode, "
                "result = EXCLUDED.result, created_at = now()"
            ),
            {"id": uuid.uuid4(), "t": tid, "k": key, "p": page, "m": mode, "r": json.dumps(result)},
        )

    _db(upsert)


def prune_pages() -> None:
    """Forget pages read more than PAGE_KEEP_DAYS ago."""
    cutoff = time.time() - PAGE_KEEP_DAYS * 86400
    for k in [k for k, v in list(_pages_memory.items()) if v[2] < cutoff]:
        _pages_memory.pop(k, None)

    async def delete(conn):
        from sqlalchemy import text

        await conn.execute(text(f"DELETE FROM menu_scan_pages WHERE created_at < now() - interval '{PAGE_KEEP_DAYS} days'"))

    _db(delete)


def _redis_client():
    global _redis
    if time.time() < _redis_down_until:
        raise _RedisSkipped()
    if _redis is None:
        import redis

        _redis = redis.Redis.from_url(settings.REDIS_URL, decode_responses=True, socket_timeout=2, socket_connect_timeout=2)
    return _redis


def _save(job: Dict[str, Any]) -> None:
    job["updated_at"] = time.time()
    with _memory_lock:
        _memory[job["id"]] = job
        # Drop finished jobs older than the TTL so memory doesn't grow
        cutoff = time.time() - JOB_TTL
        for key in [k for k, v in _memory.items() if v.get("updated_at", 0) < cutoff]:
            _memory.pop(key, None)
    try:
        _redis_client().set(_KEY.format(job["id"]), json.dumps(job), ex=JOB_TTL)
    except _RedisSkipped:
        pass
    except Exception as exc:  # Redis down: this process still knows the job
        _redis_failed()
        logger.warning(f"[AI] Menu scan job not saved to Redis: {exc}")


def get_job(job_id: str) -> Optional[Dict[str, Any]]:
    with _memory_lock:
        job = _memory.get(job_id)
    if job is not None:
        return dict(job)
    try:
        raw = _redis_client().get(_KEY.format(job_id))
    except _RedisSkipped:
        return None
    except Exception:
        _redis_failed()
        return None
    return json.loads(raw) if raw else None


def _update(job_id: str, **changes: Any) -> Dict[str, Any]:
    job = get_job(job_id) or {"id": job_id}
    job.update(changes)
    _save(job)
    return job


def _cancelled(job_id: str) -> bool:
    job = get_job(job_id)
    return bool(job and job.get("cancelled"))


def cancel_job(job_id: str) -> None:
    _update(job_id, cancelled=True)


def queue_position(job_id: str) -> int:
    """How many jobs this process reads before this one (0 = being read or next)."""
    with _queue.mutex:
        waiting = [jid for jid, _ in list(_queue.queue)]
    return waiting.index(job_id) + 1 if job_id in waiting else 0


def _ensure_worker() -> None:
    global _worker
    with _worker_lock:
        if _worker is None or not _worker.is_alive():
            _worker = threading.Thread(target=_run_worker, name="menu-scan", daemon=True)
            _worker.start()


def _run_worker() -> None:
    while True:
        job_id, work = _queue.get()
        try:
            if _cancelled(job_id):
                _update(job_id, status="cancelled")
                continue
            _update(job_id, status="running", started_at=time.time())
            work(job_id)
        except Exception:
            logger.exception(f"[AI] Menu scan job {job_id} failed")
            _update(job_id, status="failed", error="Could not read the menu. Please try again with a clearer photo or PDF.")
        finally:
            _queue.task_done()


def _new_job(tenant_id: str, kind: str, total: int, label: str) -> Dict[str, Any]:
    job = {
        "id": uuid.uuid4().hex,
        "tenant_id": str(tenant_id),
        "kind": kind,  # "photos" | "pdf"
        "label": label,
        "status": "queued",  # queued | running | done | failed | cancelled
        "done": 0,
        "total": total,
        "items_found": 0,
        "resumed": 0,  # pages taken from an earlier scan of the same file
        "text_pages": 0,
        "ocr_pages": 0,
        "result": None,
        "error": None,
        # NOT_A_MENU when a photo / the PDF isn't a menu; error_reason: no_text | screen | document; error_page
        "error_code": None,
        "error_reason": None,
        "error_page": None,
        "stage": "checking",  # checking (is it a menu?) | reading
        "cancelled": False,
        "created_at": time.time(),
    }
    _save(job)
    return job


def _finish(job_id: str, merged: Dict[str, Any], started: float) -> None:
    merged["lines"] = merged["lines"][:MAX_LINES]
    job = get_job(job_id) or {}
    if job.get("cancelled"):
        _update(job_id, status="cancelled")
        return
    prune_pages()
    _update(job_id, status="done", result=merged, items_found=len(merged["items"]), finished_at=time.time())
    logger.info(
        f"[AI] Menu scan {job_id} ({job.get('kind')}): {job.get('total')} page(s), {len(merged['items'])} item(s), "
        f"{len(merged['categories'])} category(ies) in {time.monotonic() - started:.1f}s",
        extra={"tenant_id": job.get("tenant_id")},
    )


def _not_a_menu(job_id: str, reason: str, page: int, kind: str, started: float) -> None:
    """Stop the scan: a photo (or the PDF) isn't a menu. The app says so in the owner's language."""
    job = get_job(job_id) or {}
    _update(
        job_id, status="failed", error=menu_ocr.not_a_menu_message(reason, page, kind), error_code="NOT_A_MENU",
        error_reason=reason, error_page=page, finished_at=time.time(),
    )
    logger.info(
        f"[AI] Menu scan {job_id}: {kind} {page} is not a menu ({reason}), refused after {time.monotonic() - started:.1f}s",
        extra={"tenant_id": job.get("tenant_id")},
    )


def start_photo_job(tenant_id: str, images: List[Tuple[str, Any]]) -> Dict[str, Any]:
    """Queue photos for reading: ``[(file_key(raw bytes), menu_ocr.load_image output), ...]``.

    Each photo is first checked from a sample of its lines (about a second); a photo that isn't a menu stops the
    scan with ``error_code`` NOT_A_MENU before anything else is read."""
    job = _new_job(tenant_id, "photos", len(images), f"{len(images)} photo(s)")

    def work(job_id: str) -> None:
        started = time.monotonic()
        results = []
        resumed = 0
        for index, (key, image) in enumerate(images, start=1):
            if _cancelled(job_id):
                _update(job_id, status="cancelled")
                return
            earlier = load_pages(tenant_id, key).get(1)
            if earlier:
                results.append(earlier[0])
                resumed += 1
            else:
                _update(job_id, stage="checking")
                try:
                    result = menu_ocr.extract_menu_from_image(
                        image, page=index, on_checked=lambda: _update(job_id, stage="reading")
                    )
                except menu_ocr.NotAMenu as exc:
                    _not_a_menu(job_id, exc.reason, index, "photo", started)
                    return
                save_page(tenant_id, key, 1, result, "ocr")  # only menus are kept for a re-upload
                results.append(result)
            found = sum(len(r["items"]) for r in results)
            _update(job_id, done=index, items_found=found, ocr_pages=index - resumed, resumed=resumed)
        _finish(job_id, menu_ocr.merge_results(results), started)

    _queue.put((job["id"], work))
    _ensure_worker()
    return job


def start_pdf_job(tenant_id: str, data: bytes, filename: str, pages: int) -> Dict[str, Any]:
    """Queue a validated PDF (``menu_pdf.page_count`` already checked it) for reading page by page."""
    job = _new_job(tenant_id, "pdf", pages, filename)

    key = file_key(data)

    def work(job_id: str) -> None:
        started = time.monotonic()
        earlier = load_pages(tenant_id, key)
        results = []
        text_pages = ocr_pages = resumed = 0
        menu_pages = 0
        refused: Optional[Tuple[str, int]] = None  # the first page that isn't a menu: (reason, page)
        for number, total, result, mode in menu_pdf.iter_pages(
            data, should_stop=lambda: _cancelled(job_id), earlier=earlier
        ):
            if menu_pdf.page_is_menu(result):
                menu_pages += 1
            elif refused is None:
                refused = ((result.get("menu_check") or {}).get("reason") or "document", number)
            # A PDF whose first pages (a cover, "about us" may come first) hold no menu isn't a menu: stop early
            if not menu_pages and refused and number >= min(total, PDF_CHECK_PAGES):
                _not_a_menu(job_id, refused[0], 1, "file", started)
                return
            results.append(result)
            if mode == "earlier":
                resumed += 1
            elif mode in ("text", "ocr"):
                save_page(tenant_id, key, number, result, mode)
            text_pages += mode == "text"
            ocr_pages += mode == "ocr"
            found = sum(len(r["items"]) for r in results)
            _update(job_id, stage="reading" if menu_pages else "checking", done=number, items_found=found, text_pages=text_pages, ocr_pages=ocr_pages, resumed=resumed)
        if _cancelled(job_id):
            _update(job_id, status="cancelled")
            return
        if not menu_pages:
            _not_a_menu(job_id, refused[0] if refused else "document", 1, "file", started)
            return
        _finish(job_id, menu_pdf.merge_pages(results), started)

    _queue.put((job["id"], work))
    _ensure_worker()
    return job


def public_view(job: Dict[str, Any]) -> Dict[str, Any]:
    """What the app sees (no tenant id)."""
    view = {k: job.get(k) for k in (
        "id", "kind", "label", "status", "stage", "done", "total", "items_found", "resumed", "text_pages", "ocr_pages",
        "result", "error", "error_code", "error_reason", "error_page",
    )}
    view["queue_position"] = queue_position(job["id"]) if job.get("status") == "queued" else 0
    return view
