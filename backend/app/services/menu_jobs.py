"""Background menu scans (photos or PDF) with progress (docs/features/010_AI_Menu_Generator.md).

Reading a menu can take minutes on a small server (OCR is CPU heavy) and a PDF can have 100 pages, which no
HTTP request should wait for. So the API only validates the upload, queues a job and answers at once; the
app then asks for the job's progress every few seconds until it is done.

* One worker thread per API process reads jobs one at a time (OCR already uses every core; one at a time
  keeps memory predictable on a 512 MB server). Others wait in the queue and see their place in it.
* Job state lives in Redis (any API worker can answer the progress question) and in this process's memory
  (used when Redis is down). Results expire after JOB_TTL.
* If the server restarts mid-job the job is gone; the app sees "not found" and asks the user to try again.
"""
from __future__ import annotations

import json
import logging
import queue
import threading
import time
import uuid
from typing import Any, Callable, Dict, List, Optional

from app.core.config import settings
from app.services import menu_ocr, menu_pdf

logger = logging.getLogger("tallyko")

JOB_TTL = 6 * 3600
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
        "text_pages": 0,
        "ocr_pages": 0,
        "result": None,
        "error": None,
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
    _update(job_id, status="done", result=merged, items_found=len(merged["items"]), finished_at=time.time())
    logger.info(
        f"[AI] Menu scan {job_id} ({job.get('kind')}): {job.get('total')} page(s), {len(merged['items'])} item(s), "
        f"{len(merged['categories'])} category(ies) in {time.monotonic() - started:.1f}s",
        extra={"tenant_id": job.get("tenant_id")},
    )


def start_photo_job(tenant_id: str, images: List[Any]) -> Dict[str, Any]:
    """Queue preprocessed photos (``menu_ocr.load_image`` output) for reading."""
    job = _new_job(tenant_id, "photos", len(images), f"{len(images)} photo(s)")

    def work(job_id: str) -> None:
        started = time.monotonic()
        results = []
        for index, image in enumerate(images, start=1):
            if _cancelled(job_id):
                _update(job_id, status="cancelled")
                return
            results.append(menu_ocr.extract_menu_from_image(image))
            found = sum(len(r["items"]) for r in results)
            _update(job_id, done=index, items_found=found, ocr_pages=index)
        _finish(job_id, menu_ocr.merge_results(results), started)

    _queue.put((job["id"], work))
    _ensure_worker()
    return job


def start_pdf_job(tenant_id: str, data: bytes, filename: str, pages: int) -> Dict[str, Any]:
    """Queue a validated PDF (``menu_pdf.page_count`` already checked it) for reading page by page."""
    job = _new_job(tenant_id, "pdf", pages, filename)

    def work(job_id: str) -> None:
        started = time.monotonic()
        results = []
        text_pages = ocr_pages = 0
        for number, _total, result, mode in menu_pdf.iter_pages(data, should_stop=lambda: _cancelled(job_id)):
            results.append(result)
            text_pages += mode == "text"
            ocr_pages += mode == "ocr"
            found = sum(len(r["items"]) for r in results)
            _update(job_id, done=number, items_found=found, text_pages=text_pages, ocr_pages=ocr_pages)
        if _cancelled(job_id):
            _update(job_id, status="cancelled")
            return
        _finish(job_id, menu_pdf.merge_pages(results), started)

    _queue.put((job["id"], work))
    _ensure_worker()
    return job


def public_view(job: Dict[str, Any]) -> Dict[str, Any]:
    """What the app sees (no tenant id)."""
    view = {k: job.get(k) for k in ("id", "kind", "label", "status", "done", "total", "items_found", "text_pages", "ocr_pages", "result", "error")}
    view["queue_position"] = queue_position(job["id"]) if job.get("status") == "queued" else 0
    return view
