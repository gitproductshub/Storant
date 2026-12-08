# Menu from a Photo

## For the business owner

Setting up a menu by hand is slow. Instead, photograph any printed menu — your old one, a supplier list, or the menu of a dhaba whose dishes you also serve — and Tallyko reads the item names, categories and prices (including Half/Full or Small/Medium/Large prices). You review everything in an editable list, fix anything it misread, add more items, and import with one tap.

Tips for best results: flat, well-lit, whole page in frame, one page per photo (up to 5 photos at once). Printed or painted English menus work best; Hindi/other scripts and handwritten chalk boards are not read reliably yet.

**PDF menus:** instead of photos, upload the whole menu as one PDF (up to 100 pages, 30 MB). Pages exported from Word, Canva etc. are read straight from the file in seconds; scanned pages (a photo saved as PDF) are read like photos and take longer. The screen shows "Reading page 3 of 20 · 41 items found" while it works, and Cancel stops it.

It's free and private: the photo or PDF is processed on your own Tallyko server (no paid AI service) and isn't stored.

## For the developer

- **App flow (background job):** `POST /api/v1/ai/menu/jobs` (multipart `files`: 1–5 images, or exactly one PDF) validates the upload and answers `202` at once with a job; the app polls `GET /api/v1/ai/menu/jobs/{id}` every 2 s (`status` queued | running | done | failed | cancelled, `done`/`total` pages, `items_found`, `queue_position`, `result` when done) and `DELETE …/{id}` cancels. No HTTP request waits for OCR, so a slow server (0.1-CPU free tiers take minutes per photo) or a 100-page PDF never hits a time limit. Jobs: `backend/app/services/menu_jobs.py` — one worker thread per API process, state in Redis (6 h) with an in-memory fallback; a job lost to a restart answers 404 `SCAN_NOT_FOUND` and the app asks to upload again. Another business's job also answers 404.
- **PDF:** `backend/app/services/menu_pdf.py` (pypdfium2). Per page: text runs with positions become OCR-shaped boxes for the same parser; pages with fewer than 12 letters of real text are rendered (~1800 px) and OCR'd. A section that continues on the next page keeps its category. Limits: 30 MB, 100 pages; encrypted PDFs are refused.
- Older single-request endpoint (kept for old app builds): `POST /api/v1/ai/menu/extract` (multipart `files`, 1–5 images, JPEG/PNG/WEBP/HEIC, ≤10 MB each, ≤64 MP; JWT required; 5 requests/min per IP). Legacy alias `POST /api/v1/ai/upload-menu` (single `file`).
- Response: `{items: [{name, price|null, category|null, variants: [{name, price}], confidence}], categories, lines, warnings}`.
- Engine: **RapidOCR** (`rapidocr-onnxruntime`, PaddleOCR models on ONNX Runtime, CPU, bundled models — no downloads at runtime), one engine per API worker behind a lock. The text-direction classifier is off (`use_cls=False`): photos are EXIF-rotated, and it saved ~30% per page with the same result. The engine is loaded at API startup in a background thread (`OCR_WARMUP`, default on, ~150 MB per worker). A dense menu page reads in ~4–5 s on 8 cores and several minutes on a 0.1-CPU free server. Preprocessing: EXIF rotation, flatten transparency, cap at 2200 px, upscale small photos.
- Parser (`backend/app/services/menu_ocr.py#parse_menu`, pure function, unit-tested): tilt correction, row grouping, multi-column detection, prices in the same or separate boxes (`₹180`, `Rs. 180/-`, `180.00`, `160 / 280`), Half/Full style section headers, category headings, noise removal (phones, GSTIN/FSSAI, addresses, timings, size-only rows like `20 CM` / `250ML 600ML`), quantity words kept in names (`250ml`, `2 pcs`), OCR digit fixes (`l20` → 120), ALL-CAPS title-casing and joined-word splitting, a heading right above a size header (`Lassi` over `Regular  Patiyala`) and stacked headings, two dishes on one line split at a decimal price (`Aloo 264.00 Onion 279.00`).
- Import: `POST /api/v1/catalog/bulk-import` creates missing categories, products and variants; skips duplicates by name.
- Tests: `backend/tests/unit/test_menu_ocr_parser.py` (synthetic OCR boxes), `backend/tests/unit/test_menu_pdf.py` (builds text PDFs: categories, prices, sections across pages, limits), `backend/tests/integration/test_ai_menu.py` (renders a menu image, runs real OCR, JPEG + HEIC, error cases), `frontend/src/features/catalog/scan/__tests__/pdfScan.test.ts` (PDF checks, progress, polling, expired/failed/cancelled scans).
- Known limits: Latin script only; joined ALL-CAPS words; prices on the line below the name; strong perspective/curved pages.
