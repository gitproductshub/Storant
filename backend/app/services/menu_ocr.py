"""Menu photo -> structured menu items (feature 011 / docs/features/010_AI_Menu_Generator.md).

Pipeline:
    bytes --load_image()--> preprocessed RGB PIL image
          --run_ocr()-----> RapidOCR results: [[box(4 x [x, y]), text, score], ...]
          --parse_menu()--> {"items", "categories", "lines", "warnings"}

``parse_menu`` is a pure function (no I/O, no OCR) so it can be unit-tested with synthetic OCR
results. Everything here is CPU-bound and synchronous; the API layer runs it in a threadpool.

OCR engine: RapidOCR (PaddleOCR models on onnxruntime, Apache-2.0, models bundled, CPU only).
"""
from __future__ import annotations

import io
import logging
import math
import re
import statistics
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Tuple

from PIL import Image, ImageOps

from app.services.menu_categories import is_dish_name, is_section_name

logger = logging.getLogger("tallyko")

try:  # iPhone photos are HEIC; pillow-heif plugs a HEIF decoder into Pillow.
    import pillow_heif

    pillow_heif.register_heif_opener()
    HEIF_SUPPORTED = True
except Exception:  # pragma: no cover - only when the optional wheel is missing
    HEIF_SUPPORTED = False
    logger.warning("[AI] pillow-heif not available; HEIC/HEIF menu photos will be rejected")


# --------------------------------------------------------------------------------------------
# Image loading / preprocessing
# --------------------------------------------------------------------------------------------

MAX_IMAGE_PIXELS = 64_000_000  # ~64 MP: covers 48/50 MP phone photos, rejects decompression bombs
MAX_LONG_SIDE = 2200
MIN_LONG_SIDE = 900
UPSCALE_TARGET = 1400
MAX_UPSCALE = 4.0
ALLOWED_FORMATS = {"JPEG", "MPO", "PNG", "WEBP", "HEIF", "HEIC"}


class MenuImageError(ValueError):
    """Raised for bad user input (not an image, unsupported format, too large). Message is user-facing."""


def load_image(data: bytes) -> Image.Image:
    """Decode and validate an uploaded image, then preprocess it for OCR.

    Validation is done by actually decoding the bytes with Pillow; the declared content type is ignored.
    """
    if not data:
        raise MenuImageError("File is empty.")
    try:
        img = Image.open(io.BytesIO(data))
    except Image.DecompressionBombError:
        raise MenuImageError("Image resolution is too large.")
    except Exception:
        raise MenuImageError("File is not a supported image (JPEG, PNG, WEBP or HEIC).")

    fmt = (img.format or "").upper()
    if fmt not in ALLOWED_FORMATS:
        raise MenuImageError(
            f"Unsupported image format '{fmt or 'unknown'}'. Use JPEG, PNG, WEBP or HEIC."
        )
    width, height = img.size
    if width * height > MAX_IMAGE_PIXELS:
        raise MenuImageError(
            f"Image resolution is too large ({width}x{height}); max {MAX_IMAGE_PIXELS // 1_000_000} megapixels."
        )
    if width < 16 or height < 16:
        raise MenuImageError("Image is too small to contain a readable menu.")

    if fmt in ("JPEG", "MPO"):
        # Let libjpeg decode at a reduced scale when the photo is much bigger than we need.
        img.draft("RGB", (MAX_LONG_SIDE, MAX_LONG_SIDE))
    try:
        img.load()
    except Image.DecompressionBombError:
        raise MenuImageError("Image resolution is too large.")
    except Exception:
        raise MenuImageError("Image file is corrupt or truncated.")
    digital = is_digital_image(img)
    out = preprocess_image(img)
    out.info[DIGITAL_KEY] = digital
    return out


# ``Image.info`` key set by ``load_image``: the picture was made on a screen (screenshot, exported design), not
# taken with a camera. ``menu_check`` is stricter with app-like words on such pictures.
DIGITAL_KEY = "tallyko_digital"


def is_digital_image(img: Image.Image) -> bool:
    """A screenshot or an image made on a computer, rather than a camera photo: no camera in its EXIF and large
    areas of exactly one colour (a camera's sensor noise never gives that)."""
    try:
        exif = img.getexif()
        if exif.get(0x010F) or exif.get(0x0110):  # camera Make / Model
            return False
    except Exception:
        pass
    sample = img.convert("RGB")
    sample.thumbnail((240, 240), Image.NEAREST)  # nearest: keeps the exact pixel colours
    colours = sample.getcolors(maxcolors=sample.width * sample.height) or []
    top = sum(count for count, _ in sorted(colours, reverse=True)[:3])
    return top >= 0.35 * sample.width * sample.height


def preprocess_image(img: Image.Image) -> Image.Image:
    """EXIF-rotate, flatten to RGB on white, and scale so the longest side is in a readable range."""
    img = ImageOps.exif_transpose(img)

    if img.mode in ("RGBA", "LA", "PA") or (img.mode == "P" and "transparency" in img.info):
        rgba = img.convert("RGBA")
        background = Image.new("RGB", rgba.size, (255, 255, 255))
        background.paste(rgba, mask=rgba.getchannel("A"))
        img = background
    elif img.mode != "RGB":
        img = img.convert("RGB")

    width, height = img.size
    longest = max(width, height)
    if longest > MAX_LONG_SIDE:
        scale = MAX_LONG_SIDE / longest
    elif longest < MIN_LONG_SIDE:
        scale = min(UPSCALE_TARGET / longest, MAX_UPSCALE)
    else:
        return img
    new_size = (max(1, round(width * scale)), max(1, round(height * scale)))
    return img.resize(new_size, Image.LANCZOS)


# --------------------------------------------------------------------------------------------
# OCR
# --------------------------------------------------------------------------------------------

_engine = None
_engine_lock = threading.Lock()
# onnxruntime already uses all cores for one image; serialising calls keeps memory predictable and
# avoids relying on RapidOCR's Python wrappers being re-entrant.
_infer_lock = threading.Lock()


def cpu_budget() -> int:
    """CPUs this process may really use: the container's CPU quota (cgroup v2 / v1), else the CPU count.

    onnxruntime starts one busy-waiting thread per core it sees. In a container limited to a fraction of a CPU
    (free hosting tiers) it still sees every core of the host, and those threads spend the whole quota waiting on
    each other: a menu photo then took minutes instead of seconds.
    """
    import os

    count = os.cpu_count() or 1
    try:
        count = min(count, len(os.sched_getaffinity(0)))
    except (AttributeError, OSError):
        pass
    quota: Optional[float] = None
    try:
        with open("/sys/fs/cgroup/cpu.max") as fh:  # cgroup v2: "100000 100000" or "max 100000"
            q, period = fh.read().split()[:2]
            if q != "max":
                quota = int(q) / int(period)
    except (OSError, ValueError):
        try:
            with open("/sys/fs/cgroup/cpu/cpu.cfs_quota_us") as fq, open("/sys/fs/cgroup/cpu/cpu.cfs_period_us") as fp:
                q_us, p_us = int(fq.read()), int(fp.read())
                if q_us > 0 and p_us > 0:
                    quota = q_us / p_us
        except (OSError, ValueError):
            pass
    if quota is not None:
        count = min(count, max(1, math.ceil(quota)))
    return max(1, count)


def _get_engine():
    global _engine
    if _engine is None:
        with _engine_lock:
            if _engine is None:
                import rapidocr_onnxruntime.utils as rapid_utils
                from rapidocr_onnxruntime import RapidOCR

                threads = cpu_budget()
                make_options = rapid_utils.SessionOptions

                def session_options():
                    # RapidOCR 1.2 builds its onnxruntime sessions itself: size their thread pools to the CPUs we
                    # really have, and let idle threads sleep instead of spinning (see cpu_budget)
                    opts = make_options()
                    opts.intra_op_num_threads = threads
                    opts.inter_op_num_threads = 1
                    opts.add_session_config_entry("session.intra_op.allow_spinning", "0" if threads <= 2 else "1")
                    return opts

                rapid_utils.SessionOptions = session_options
                try:
                    logger.info(f"[AI] Loading RapidOCR engine ({threads} thread(s))")
                    # No text-direction classifier: photos are turned upright from their EXIF data and PDF pages are
                    # upright; it cost ~30% of every read. (RapidOCR 1.2 ignores use_cls=False passed per call, so
                    # it is switched off here, when the engine is built.)
                    _engine = RapidOCR(use_angle_cls=False)
                finally:
                    rapid_utils.SessionOptions = make_options
    return _engine


# A line wider than this many times its height is read only in part for the menu check (``PageReader.sample``)
SAMPLE_MAX_RATIO = 12


class PageReader:
    """OCR of one image in two steps: find every line of text (fast), then read the lines.

    The lines can be read a few at a time, so a sample is enough to tell whether the picture is a menu at all
    (``menu_check``) before reading the rest; nothing is read twice.
    """

    def __init__(self, img: Image.Image):
        import numpy as np

        self.engine = _get_engine()
        self.array = np.asarray(img)
        h, w = self.array.shape[:2]
        self.boxes: List[Any] = []
        self._read: Dict[int, Tuple[str, float]] = {}
        self._whole = h <= self.engine.min_height or w / max(h, 1) > self.engine.width_height_ratio
        if self._whole:  # a strip of one line: RapidOCR reads it without the detector
            self.boxes = list(self.engine.get_boxes_img_without_det(self.array, h, w)[0])
            return
        with _infer_lock:
            found, _elapse = self.engine.text_detector(self.array)
        if found is not None and len(found):
            self.boxes = list(self.engine.sorted_boxes(found))

    def read(self, indexes: Sequence[int]) -> None:
        todo = [i for i in indexes if i not in self._read and 0 <= i < len(self.boxes)]
        if not todo:
            return
        if self._whole:
            crops = [self.array]
        else:
            crops = self.engine.get_crop_img_list(self.array, [self.boxes[i] for i in todo])
        with _infer_lock:
            texts, _elapse = self.engine.text_recognizer(crops)
        for i, (text, score) in zip(todo, texts):
            self._read[i] = (text, float(score))

    def sample(self, limit: int) -> List[list]:
        """Read up to ``limit`` lines spread over the whole picture; returns them like ``results``.

        A long line (a paragraph of a letter) is read only up to about 12 characters' width here: enough to
        judge it, and reading time grows with a line's length. Such a line is read again in full by ``results``.
        """
        import numpy as np

        n = len(self.boxes)
        step = max(1.0, n / max(limit, 1))
        picks = sorted({min(n - 1, int(k * step)) for k in range(min(limit, n))})
        if self._whole:
            self.read(picks)
            return self._results(picks)
        short, cut = [], {}
        for i in picks:
            box = np.asarray(self.boxes[i], dtype=np.float32)
            width = float(np.linalg.norm(box[1] - box[0]))
            height = max(float(np.linalg.norm(box[3] - box[0])), 1.0)
            if width <= SAMPLE_MAX_RATIO * height:
                short.append(i)
            else:
                f = SAMPLE_MAX_RATIO * height / width
                cut[i] = np.array([box[0], box[0] + (box[1] - box[0]) * f, box[3] + (box[2] - box[3]) * f, box[3]], dtype=np.float32)
        self.read(short)
        if cut:
            crops = self.engine.get_crop_img_list(self.array, list(cut.values()))
            with _infer_lock:
                texts, _elapse = self.engine.text_recognizer(crops)
            partial = dict(zip(cut, ((t, float(sc)) for t, sc in texts)))
        else:
            partial = {}
        out = []
        for i in picks:
            text, score = self._read.get(i) or partial.get(i) or ("", 0.0)
            if text and score >= self.engine.text_score:
                out.append([self.boxes[i].tolist(), text, score])
        return out

    def results(self) -> List[list]:
        """Every line: RapidOCR's ``[[box, text, score], ...]``, low-confidence reads left out."""
        self.read(range(len(self.boxes)))
        return self._results(range(len(self.boxes)))

    def _results(self, indexes: Sequence[int]) -> List[list]:
        out = []
        for i in indexes:
            text, score = self._read.get(i, ("", 0.0))
            if text and score >= self.engine.text_score:
                out.append([self.boxes[i].tolist(), text, score])
        return out


def run_ocr(img: Image.Image) -> List[list]:
    """Run OCR on an RGB image. Returns RapidOCR's ``[[box, text, score], ...]`` (empty list if no text)."""
    return PageReader(img).results()


def warm_up() -> bool:
    """Load the OCR models and run one small read, so the first real menu scan doesn't pay for it.

    Loading the models and onnxruntime's first inference took ~45 s + ~30 s on a cold server, which pushed the
    first scan after every restart past the app's time limit. Called once per API worker at startup, in a
    background thread (never blocks requests). Returns False if the engine could not be loaded.
    """
    from PIL import ImageDraw

    started = time.monotonic()
    try:
        sample = Image.new("RGB", (640, 160), "white")
        ImageDraw.Draw(sample).text((20, 60), "Paneer Tikka 250", fill="black")
        run_ocr(sample)
    except Exception:
        logger.exception("[AI] OCR warm-up failed (menu scans will load the engine on first use)")
        return False
    logger.info(f"[AI] OCR engine ready in {time.monotonic() - started:.1f}s")
    return True


class NotAMenu(ValueError):
    """The picture isn't a menu (``menu_check``). ``reason``: no_text | screen | document."""

    def __init__(self, reason: str, page: int = 1):
        self.reason = reason
        self.page = page
        super().__init__(not_a_menu_message(reason, page))


def not_a_menu_message(reason: str, page: int = 1, kind: str = "photo") -> str:
    """English text for a refused upload (logs, older app builds; the app shows its own text per ``reason``).
    ``kind``: photo | file (a PDF)."""
    what = "This PDF" if kind == "file" else f"Photo {page}" if page > 1 else "This photo"
    upload = "Upload your menu's PDF or photos of the printed menu." if kind == "file" else "Upload a photo of a printed menu."
    if reason == "no_text":
        return f"{what} has no menu writing on it. {upload}"
    if reason == "screen":
        return f"{what} looks like a screenshot of an app or website, not a menu. {upload}"
    return f"{what} doesn't look like a menu (no dishes with prices). {upload}"


def extract_menu_from_image(
    img: Image.Image, check: bool = True, on_checked: Optional[Any] = None, page: int = 1
) -> Dict[str, Any]:
    """OCR + parse one preprocessed image (blocking; call from a threadpool).

    ``check``: refuse a picture that isn't a menu (raises ``NotAMenu``): first from a sample of its lines, before
    reading the rest (``menu_check``), then from the whole page. ``on_checked()`` is called once the sample says
    it's worth reading, so a progress display can move on from "checking".
    """
    from app.services import menu_check

    reader = PageReader(img)
    digital = bool(img.info.get(DIGITAL_KEY))
    if check:
        quick = menu_check.judge(reader.sample(menu_check.SAMPLE_LINES), total_lines=len(reader.boxes), digital=digital)
        logger.info(f"[AI] Menu check (sample): {quick.describe()}")
        if not quick.is_menu:
            raise NotAMenu(quick.reason, page)
        if on_checked:
            on_checked()
    result = parse_menu(reader.results(), img.width)
    if check:
        full = menu_check.judge_result(result, digital=digital)
        logger.info(f"[AI] Menu check (page): {full.describe()}")
        if not full.is_menu:
            raise NotAMenu(full.reason, page)
    return result


# --------------------------------------------------------------------------------------------
# Parsing (pure)
# --------------------------------------------------------------------------------------------

MIN_PRICE = 1
MAX_PRICE = 99999

VARIANT_LABELS = {
    "half": "Half", "full": "Full", "qtr": "Qtr", "quarter": "Quarter",
    "small": "Small", "medium": "Medium", "med": "Medium", "large": "Large", "lg": "Large",
    "regular": "Regular", "reg": "Regular", "single": "Single", "double": "Double", "triple": "Triple",
    "mini": "Mini", "jumbo": "Jumbo", "family": "Family", "personal": "Personal",
    "glass": "Glass", "jug": "Jug", "bottle": "Bottle", "cup": "Cup", "pitcher": "Pitcher",
    "patiyala": "Patiyala", "patiala": "Patiyala",
}

# A row made only of sizes ("20 CM", "250ML 600ML", "12 inch") describes the section, it is not an item or heading.
_SIZE_ONLY_RE = re.compile(
    r"^\s*(?:\d+(?:\.\d+)?\s*(?:ml|ltr|l|cl|cm|mm|inch|inches|in|\"|gm|g|kg|oz|pc|pcs|piece|pieces)\.?[\s/|,&-]*)+$",
    re.I,
)
# "Aloo 264.00 Onion" (two dishes on one line): a decimal price in the middle of a name splits it
_INNER_PRICE_RE = re.compile(r"\s(\d{1,5}\.\d{1,2})\s")
DEFAULT_LABELS = {2: ["Half", "Full"], 3: ["Small", "Medium", "Large"]}

# Column-header words such as "ITEM  PRICE" / "Particulars  Rate".
HEADER_WORDS = {
    "item", "items", "price", "prices", "rate", "rates", "amount", "particulars", "description",
    "qty", "quantity", "rs", "inr", "sr", "no", "s.no", "sno", "sl", "name", "dish", "dishes", "mrp",
}
# Words that title a price column ("STARTERS ........ PRICE"): dropped from the end of a heading
PRICE_HEADER_WORDS = {"price", "prices", "rate", "rates", "amount", "rs", "inr", "mrp", "cost"}
# Notes printed next to a price ("₹240 per plate")
UNIT_WORDS = {"per", "plate", "plates", "pc", "pcs", "piece", "pieces", "each", "only", "glass", "cup", "bowl", "kg", "gm", "ml"}

_PHONE_RE = re.compile(r"(?:\+?91[\s-]*)?(?:\d[\s-]?){9,}\d")
_PHONE_WORD_RE = re.compile(r"\b(ph|phone|mob|mobile|tel|call|contact|whatsapp|cell)\b\.?", re.I)
_GSTIN_RE = re.compile(r"\b\d{2}[A-Z]{5}\d{4}[A-Z][A-Z0-9]Z[A-Z0-9]\b", re.I)
_LICENSE_RE = re.compile(r"\b(gstin|gst\s*no|gst\s*#|fssai|lic(?:ense|ence)?\s*no|cin|pan\s*no)\b", re.I)
_TIME_RE = re.compile(
    r"\b\d{1,2}(?::\d{2})?\s*(?:a\.?m\.?|p\.?m\.?)(?![a-z])|\b\d{1,2}:\d{2}\b|\b(timings?|open|closed|hours)\b",
    re.I,
)
_WEB_RE = re.compile(r"(www\.|https?:|\.com\b|\.in\b|@|instagram|facebook|follow us|zomato|swiggy)", re.I)
_TAX_RE = re.compile(
    r"\b(tax|taxes|gst|vat|service charge|inclusive|exclusive|subject to|terms|conditions|"
    r"thank\s*you|visit again|welcome|home delivery|free delivery|order online|we accept|"
    r"prices? (?:are|may)|all prices|rates? (?:are|may))\b",
    re.I,
)
_TITLE_RE = re.compile(r"\b(menu|menu card|price list|rate list|rate card)\b", re.I)
_YEAR_RE = re.compile(r"\b(since|est|estd|established)\b\.?\s*(?:in\s*)?(19|20)\d{2}\b", re.I)
_ADDRESS_WORD_RE = re.compile(
    r"\b(road|rd|marg|nagar|chowk|highway|nh|sector|street|colony|bazaar|bazar|village|vill|dist|"
    r"district|tehsil|pin|pincode|bypass|lane|gali|mohalla|plot|shop\s*no|near|opp|opposite|address)\b",
    re.I,
)
_ADDRESS_STRONG_RE = re.compile(r"^\s*(near|opp|opposite|address|add)\b|\b\d{6}\b", re.I)
# Page numbers: "Page 2 of 10", "Hotel X • Page 3", "Pg. 4", "- 5 -". Never a dish ("Page 1 of" ₹10).
_PAGE_RE = re.compile(
    r"\bpage\s*(?:no\.?\s*)?\d{1,3}\b|^\s*pg\.?\s*\d{1,3}\s*$|^\s*[-–—]\s*\d{1,3}\s*[-–—]\s*$|\b\d{1,3}\s+of\s+\d{1,3}\s*$",
    re.I,
)

# Veg / non-veg marks printed before (or after) a dish name: "● Paneer Tikka", "▲ Chicken 65". A legend on the
# menu ("Veg ● Non-Veg ▲") says which is which; without one, triangles (FSSAI non-veg) and red/brown dots mean
# non-veg, green dots veg, and plain dots veg only when the same menu also marks non-veg dishes.
_NONVEG_MARKS = set("▲△▴▵▼▽🔺🔻🔴🟥🟤🟫")
_VEG_MARKS = set("🟢🟩")
_DOT_MARKS = set("●○◉◎⬤◦")
_OTHER_MARKS = set("■□▪▫◆◇♦◈★☆✦✧✪❖►▶▷◀◁✱✲✳❋")
_MARKS = _NONVEG_MARKS | _VEG_MARKS | _DOT_MARKS | _OTHER_MARKS
_MARK_CLASS = "".join(sorted(_MARKS))
_LEGEND_TOKEN_RE = re.compile(rf"\bnon[\s-]*veg(?:etarian)?\b|\bveg(?:etarian)?\b|[{re.escape(_MARK_CLASS)}]", re.I)

_THOUSANDS_RE = re.compile(r"(?<![\d,.])(\d),(\d{3})(?![\d,])")
_CURRENCY_PREFIX_RE = re.compile(r"(?:₹|\b(?:rs|inr)(?![a-z]))[\s.:\-]*(?=[\dOoIl])", re.I)
_CURRENCY_SUFFIX_RE = re.compile(r"(?<=\d)\s*(?:/\s*[-=]|(?:rs|inr)\b\.?)", re.I)
# "160/280", "160 | 280", "160, 280" and unspaced "160-280" separate variant prices. A spaced dash
# ("Chicken 65 - 220") is treated as a leader instead, so dish numbers stay in the name.
_PRICE_SEP_RE = re.compile(r"(?<=[\dOo])\s*[/|,]\s*(?=[₹\dOoIl])|(?<=\d)[–—-](?=\d)")
_LEADER_RE = re.compile(r"\.{2,}|…+|·{2,}|_{2,}|-{2,}|~{2,}|={2,}|[:*•·]")
_ORPHAN_SEP_RE = re.compile(r"(?<=\s)[|/](?=\s)")
_ORPHAN_DASH_RE = re.compile(r"(?<=\s)[-–—]+(?=\s)")
_SERIAL_RE = re.compile(r"^\s*\(?\d{1,3}\s*[.)]\s+")
_PRICE_TOKEN_RE = re.compile(r"[0-9OoIl]{1,5}(?:\.[0-9Oo]{1,2})?")
_CUR_MARK = "₹"
_PLUS_PRICE_RE = re.compile(r"\+[1-9]\d{0,3}")


@dataclass
class _Box:
    text: str
    score: float
    x0: float
    y0: float
    x1: float
    y1: float
    idx: int

    @property
    def cx(self) -> float:
        return (self.x0 + self.x1) / 2

    @property
    def cy(self) -> float:
        return (self.y0 + self.y1) / 2

    @property
    def h(self) -> float:
        return max(self.y1 - self.y0, 1.0)


@dataclass
class _Tok:
    kind: str  # "word" | "price" | "sep" | "cur"
    text: str
    x: float
    box: int
    value: Optional[float] = None
    cur: bool = False
    plus: bool = False  # "+20": an add-on over the row's own price (table of options)


@dataclass
class _Row:
    boxes: List[_Box]
    raw: str
    name: str = ""
    prices: List[Tuple[float, float]] = field(default_factory=list)  # (value, x)
    labels: List[Tuple[str, float]] = field(default_factory=list)    # variant header labels
    used: List[_Box] = field(default_factory=list)
    ctx_labels: List[Tuple[str, float]] = field(default_factory=list)  # section labels for variants
    kind: str = "noise"  # "priced" | "text" | "labels" | "prices" (a price alone) | "noise"
    weak: bool = False  # the price is a number inside the name's own text ("Chicken 65")
    full_name: str = ""  # the name with that number, used when a price turns up on the line below
    mark: str = ""  # veg / non-veg symbol printed with the name ("●", "▲")
    variant_names: List[str] = field(default_factory=list)  # from a "Half 340 / Full 620" line below
    name_before: str = ""  # the start of the dish's name, printed on the line above
    name_after: str = ""  # the rest of the dish's name, printed on the line below

    @property
    def cy(self) -> float:
        return sum(b.cy for b in self.boxes) / len(self.boxes)

    @property
    def h(self) -> float:
        return statistics.median(b.h for b in (self.used or self.boxes))


def _parse_price_value(token: str) -> Optional[float]:
    """'180' -> 180.0, '180.00' -> 180.0, 'l20' -> 120.0, '2OO' -> 200.0; None when not a price."""
    t = token.strip(".,;:()[]{}'\"!")
    if not t or not _PRICE_TOKEN_RE.fullmatch(t) or not re.search(r"\d", t):
        return None
    t = t.translate(str.maketrans({"O": "0", "o": "0", "I": "1", "l": "1"}))
    try:
        value = float(t)
    except ValueError:
        return None
    if not (MIN_PRICE <= value <= MAX_PRICE):
        return None
    return round(value, 2)


# The OCR model (trained on Chinese + Latin text) has no "₹": it reads the sign as a CJK character or "#" stuck to
# the price ("Dal Makhani 天210", "#45"), and in a compressed photo as "±240" or "R90". Such a mark right before a
# number is the rupee sign.
_RUPEE_MISREAD_RE = re.compile(r"(?<![A-Za-z0-9])[⺀-鿿豈-﫿＀-￯#±¥$€R](?=\s?\d)")


def _normalize_text(text: str) -> str:
    t = text.replace(" ", " ")
    t = _RUPEE_MISREAD_RE.sub(_CUR_MARK, t)
    t = _THOUSANDS_RE.sub(r"\1\2", t)
    t = _CURRENCY_SUFFIX_RE.sub(" ", t)
    t = _CURRENCY_PREFIX_RE.sub(f" {_CUR_MARK} ", t)
    t = t.replace(_CUR_MARK, f" {_CUR_MARK} ")
    t = _PRICE_SEP_RE.sub(" / ", t)
    t = _LEADER_RE.sub(" ", t)
    t = _ORPHAN_SEP_RE.sub(" / ", f" {t} ")
    t = _ORPHAN_DASH_RE.sub(" ", t)
    return re.sub(r"\s+", " ", t).strip()


def _tokenize_box(box: _Box) -> List[_Tok]:
    norm = _normalize_text(box.text)
    if not norm:
        return []
    width = box.x1 - box.x0
    toks: List[_Tok] = []
    for m in re.finditer(r"\S+", norm):
        piece = m.group(0)
        x = box.x0 + width * ((m.start() + m.end()) / 2) / max(len(norm), 1)
        if piece == _CUR_MARK:
            toks.append(_Tok("cur", piece, x, box.idx))
        elif piece == "/":
            toks.append(_Tok("sep", piece, x, box.idx))
        elif _PLUS_PRICE_RE.fullmatch(piece):
            toks.append(_Tok("price", piece, x, box.idx, value=float(piece[1:]), plus=True))
        else:
            value = _parse_price_value(piece)
            if value is not None:
                toks.append(_Tok("price", piece, x, box.idx, value=value))
            else:
                toks.append(_Tok("word", piece, x, box.idx))
    # A currency mark applies to the price right after it.
    for i, tok in enumerate(toks[:-1]):
        if tok.kind == "cur" and toks[i + 1].kind == "price":
            toks[i + 1].cur = True
    return toks


def _letters(text: str) -> int:
    return sum(1 for c in text if c.isalpha())


def _is_noise_text(text: str) -> bool:
    """Box-level noise: contact details, licences, timings, footers, titles, garbage."""
    t = text.strip()
    if sum(1 for c in t if c.isalnum()) <= 1:
        return True
    if _SIZE_ONLY_RE.match(t):
        return True
    if _PHONE_RE.search(t) or _GSTIN_RE.search(t) or _LICENSE_RE.search(t) or _WEB_RE.search(t):
        return True
    if _PHONE_WORD_RE.search(t) and re.search(r"\d{4,}", t.replace(" ", "")):
        return True
    if _PAGE_RE.search(t):
        return True
    if _TIME_RE.search(t) or _YEAR_RE.search(t) or _TAX_RE.search(t):
        return True
    if _ADDRESS_WORD_RE.search(t) and ("," in t or _ADDRESS_STRONG_RE.search(t)):
        return True
    if _TITLE_RE.search(t) and not any(tok.kind == "price" for tok in _tokenize_box(_Box(t, 0, 0, 0, 1, 1, -1))):
        return True
    return False


def _smart_case(text: str) -> str:
    """Title-case ALL-CAPS text ('PANEER TIKKA (VEG) 250ML' -> 'Paneer Tikka (Veg) 250ml')."""
    letters = [c for c in text if c.isalpha()]
    if len(letters) < 2 or any(c.islower() for c in letters):
        return text

    def fix(m: "re.Match[str]") -> str:
        word = m.group(0)
        if m.start() > 0 and text[m.start() - 1].isdigit():
            return word.lower()
        return word.capitalize()

    return re.sub(r"[A-Za-z]+", fix, text)


def _clean_name(text: str) -> str:
    t = text.replace(_CUR_MARK, " ")
    t = re.sub(r"\s*/\s*$", "", t)
    t = _SERIAL_RE.sub("", t)
    # OCR sometimes drops the space between words: "PaneerTikka" -> "Paneer Tikka".
    t = re.sub(r"(?<=[a-z]{2})(?=[A-Z][a-z])", " ", t)
    t = re.sub(r"(?<=[A-Za-z]{3})(?=\d)", " ", t)  # "Lassi250ml" -> "Lassi 250ml"
    t = re.sub(r"(?<=[A-Za-z])\(", " (", t)  # "Sambhar(2 pcs)" -> "Sambhar (2 pcs)"
    t = "".join(c for c in t if c not in _MARKS)  # "● Paneer Tikka": the veg mark isn't part of the name
    t = re.sub(r"\s+", " ", t).strip()
    t = t.strip(" .,:;-_*|•·~=>/\\'\"")
    if t.endswith("(") or (t.count("(") > t.count(")") and t.rstrip().endswith("(")):
        t = t.rstrip("( ")
    if t.count("(") > t.count(")"):
        t = t + ")"
    if t.startswith(")"):
        t = t.lstrip(") ")
    return _smart_case(re.sub(r"\s+", " ", t).strip())


def _deskew(boxes: List[_Box], raw_points: List[List[Tuple[float, float]]]) -> List[_Box]:
    """Rotate box coordinates so text lines are horizontal (handles slightly tilted phone photos)."""
    angles = []
    for b, pts in zip(boxes, raw_points):
        (x0, y0), (x1, y1) = pts[0], pts[1]
        width = math.hypot(x1 - x0, y1 - y0)
        if width > 3 * b.h:
            angles.append(math.atan2(y1 - y0, x1 - x0))
    if len(angles) < 3:
        return boxes
    angle = statistics.median(angles)
    if abs(math.degrees(angle)) < 0.3 or abs(math.degrees(angle)) > 15:
        return boxes
    cos_a, sin_a = math.cos(-angle), math.sin(-angle)
    out = []
    for b, pts in zip(boxes, raw_points):
        rot = [(x * cos_a - y * sin_a, x * sin_a + y * cos_a) for x, y in pts]
        xs, ys = [p[0] for p in rot], [p[1] for p in rot]
        out.append(_Box(b.text, b.score, min(xs), min(ys), max(xs), max(ys), b.idx))
    return out


def _box_has_price(box: _Box) -> bool:
    return any(t.kind == "price" for t in _tokenize_box(box))


def _is_price_only(box: _Box) -> bool:
    toks = _tokenize_box(box)
    return any(t.kind == "price" for t in toks) and all(t.kind != "word" for t in toks)


def _is_name_like(box: _Box) -> bool:
    words = [w for w in re.findall(r"[A-Za-z]+", box.text)]
    if _letters(box.text) < 3 or not words:
        return False
    toks = _tokenize_box(box)
    if toks and toks[0].kind in ("price", "cur"):
        return False  # "₹240 (per plate)": a price with a note, not a dish
    if sum(1 for w in words if w.lower() in UNIT_WORDS) == len(words):
        return False
    return not all(w.lower() in VARIANT_LABELS or w.lower() in HEADER_WORDS for w in words)


def _split_columns(boxes: List[_Box], image_width: Optional[float], strict: bool = False) -> List[List[_Box]]:
    """Split side-by-side menu columns at vertical gutters.

    A gutter is a wide vertical strip covered by (almost) no boxes. To avoid splitting a single menu
    between its name column and its price column, a split is accepted only when the left part
    (up to the next gutter) contains prices and the strip right of it starts with item names.
    """
    if len(boxes) < 6:
        return [boxes]
    med_h = statistics.median(b.h for b in boxes)
    x_min = int(math.floor(min(b.x0 for b in boxes)))
    x_max = int(math.ceil(max(b.x1 for b in boxes)))
    span = x_max - x_min + 1
    diff = [0] * (span + 1)
    for b in boxes:
        if _is_noise_text(b.text):
            continue  # footers (phone, address) often span the whole width
        s, e = int(b.x0) - x_min, int(math.ceil(b.x1)) - x_min
        diff[max(s, 0)] += 1
        diff[min(e, span)] -= 1
    coverage, running = [], 0
    for i in range(span):
        running += diff[i]
        coverage.append(running)

    allowed = max(2, int(0.08 * len(boxes)))  # titles/full-width headings may straddle the gutter
    # Two columns of dishes can sit close: "... ₹90   Tandoori Roti" with a gap of ~2.5% of the page. Splitting a
    # dish from its price is still prevented below (the right part must start with names, not prices).
    min_gap = max(1.5 * med_h, 0.02 * (image_width or span))
    gutters: List[float] = []
    i = 0
    while i < span:
        if coverage[i] <= allowed:
            j = i
            while j < span and coverage[j] <= allowed:
                j += 1
            if i > 0 and j < span and (j - i) >= min_gap:
                gutters.append(x_min + (i + j) / 2)
            i = j
        else:
            i += 1

    splits: List[float] = []
    left_edge = -math.inf
    for k, g in enumerate(gutters):
        next_g = gutters[k + 1] if k + 1 < len(gutters) else math.inf
        left = [b for b in boxes if left_edge <= b.cx < g]
        # Only look up to the next candidate gutter: the strip right of a name|price gap holds just
        # prices, while the strip right of a real column gap starts with item names.
        right = [b for b in boxes if g <= b.cx < next_g and not _is_noise_text(b.text)]
        names_right = sum(1 for b in right if _is_name_like(b))
        if (
            len(left) >= 3
            and len(right) >= 2
            # several prices on the left ("Chicken 65" alone doesn't make a priced column)
            and sum(1 for b in left if _box_has_price(b)) >= 2
            and names_right >= 2
            # a price column with the page title straddling it isn't a column of dishes
            and names_right >= 0.3 * len(right)
            # strict (part of a page): a column of a price table ("BUTTER" over "+20 +20 +20") is mostly prices
            and (not strict or names_right >= sum(1 for b in right if _is_price_only(b)))
        ):
            splits.append(g)
            left_edge = g
    if not splits:
        return [boxes]
    edges = [-math.inf] + splits + [math.inf]
    columns = [[b for b in boxes if edges[k] <= b.cx < edges[k + 1]] for k in range(len(edges) - 1)]
    return [c for c in columns if c]


def _split_bands(boxes: List[_Box], image_width: Optional[float]) -> List[List[_Box]]:
    """Designed menus put blocks side by side in only part of the page ("Raita & Papad" beside "Terms &
    Conditions", under a section that spans the width), so no gutter runs down the whole page. Cut the page
    at wide empty bands and look for columns in each part; used only when some part has columns."""
    med_h = statistics.median(b.h for b in boxes)
    bands: List[List[_Box]] = []
    bottom = -math.inf
    for b in sorted(boxes, key=lambda b: b.y0):
        if not bands or b.y0 - bottom > 2.0 * med_h:
            bands.append([])
        bands[-1].append(b)
        bottom = max(bottom, b.y1)
    if len(bands) < 2:
        return [boxes]
    out: List[List[_Box]] = []
    split = False
    for band in bands:
        cols = _split_columns(band, image_width, strict=True)
        split = split or len(cols) > 1
        out.extend(cols)
    return out if split else [boxes]


def _group_rows(boxes: List[_Box]) -> List[List[_Box]]:
    """Group boxes into visual text rows by vertical overlap, then sort each row left to right."""
    rows: List[Dict[str, Any]] = []
    for b in sorted(boxes, key=lambda b: b.cy):
        best, best_overlap = None, 0.0
        for row in rows[-4:]:
            half = row["h"] / 2
            overlap = min(row["cy"] + half, b.y1) - max(row["cy"] - half, b.y0)
            if overlap < 0.5 * min(row["h"], b.h) or abs(row["cy"] - b.cy) > 0.7 * max(row["h"], b.h):
                continue
            # Two boxes stacked in the same x-range are different lines, not one row.
            if any(min(o.x1, b.x1) - max(o.x0, b.x0) > 0.3 * min(o.x1 - o.x0, b.x1 - b.x0) for o in row["boxes"]):
                continue
            if overlap > best_overlap:
                best, best_overlap = row, overlap
        if best is None:
            rows.append({"boxes": [b], "cy": b.cy, "h": b.h})
        else:
            best["boxes"].append(b)
            n = len(best["boxes"])
            best["cy"] = (best["cy"] * (n - 1) + b.cy) / n
            best["h"] = statistics.median(o.h for o in best["boxes"])
    rows.sort(key=lambda r: r["cy"])
    return [sorted(r["boxes"], key=lambda b: b.x0) for r in rows]


def _label_tolerance(labels: List[Tuple[str, float]], row_h: float) -> float:
    xs = sorted(x for _, x in labels)
    gaps = [b - a for a, b in zip(xs, xs[1:]) if b - a > 0]
    return max(0.5 * min(gaps), row_h) if gaps else 3 * row_h


def _parse_row(boxes: List[_Box], labels: List[Tuple[str, float]]) -> _Row:
    """Turn one visual row into a name + trailing prices (or a variant-label header / plain text)."""
    raw = " ".join(b.text.strip() for b in boxes)
    row = _Row(boxes=boxes, raw=raw, mark=_row_mark(boxes))
    kept = [b for b in boxes if not _is_noise_text(b.text)]
    if not kept:
        return row
    row_h = statistics.median(b.h for b in kept)
    box_toks = {b.idx: _tokenize_box(b) for b in kept}
    pure_price_box = {
        idx: bool(toks) and all(t.kind != "word" for t in toks) and any(t.kind == "price" for t in toks)
        for idx, toks in box_toks.items()
    }
    toks = [t for b in kept for t in box_toks[b.idx]]
    if not toks:
        return row

    # Variant header ("Half Full", "MAIN COURSE  Half  Full", "Qtr Half Full").
    if not any(t.kind == "price" for t in toks):
        k = len(toks)
        while k > 0 and toks[k - 1].kind == "word" and toks[k - 1].text.strip(".,:;()").lower() in VARIANT_LABELS:
            k -= 1
        if len(toks) - k >= 2:
            row.labels = [(VARIANT_LABELS[t.text.strip(".,:;()").lower()], t.x) for t in toks[k:]]
            row.name = _clean_name(" ".join(t.text for t in toks[:k]))
            row.used = kept
            row.kind = "labels"
            return row

    # Walk from the right collecting price tokens.
    tolerance = _label_tolerance(labels, row_h) if labels else 0.0
    accepted: List[_Tok] = []
    saw_sep = False
    i = len(toks) - 1
    while i >= 0:
        t = toks[i]
        if t.kind in ("sep", "cur"):
            saw_sep = saw_sep or t.kind == "sep"
            i -= 1
            continue
        if t.kind != "price":
            break
        if accepted:
            prev = accepted[-1]
            explicit = (
                saw_sep
                or (t.box != prev.box and pure_price_box.get(t.box, False))
                or (t.cur and prev.cur)
            )
            aligned = (
                bool(labels)
                and len(accepted) < len(labels)
                and any(abs(t.x - lx) <= tolerance for _, lx in labels)
            )
            if not (explicit or aligned):
                break
        accepted.append(t)
        saw_sep = False
        i -= 1

    def strong(t: _Tok) -> bool:
        """A number that is surely a price: has a ₹/Rs mark or stands alone (its own box / column)."""
        return t.kind == "price" and (t.cur or pure_price_box.get(t.box, False))

    name_toks = toks[: i + 1]
    loose = [
        t for t in name_toks
        if strong(t) and not re.fullmatch(r"\(?\d{1,3}[.)]", t.text)  # "12." / "3)" are serial numbers
    ]
    if loose and not any(strong(t) for t in accepted):
        # The price isn't at the end of the line: "240  Paneer Tikka", "₹240 (per plate)", "Dosa ₹120 Bestseller".
        # Any lone number on the row is taken as its price; a number inside the name stays ("Chicken 65").
        price_boxes = {t.box for t in loose}
        first_x = {b: min(t.x for t in loose if t.box == b) for b in price_boxes}
        loose_ids = {id(t) for t in loose}
        name_toks = [t for t in toks if id(t) not in loose_ids]
        # Words after the price in the price's own box are a note ("(per plate)"), not part of the name.
        name_toks = [t for t in name_toks if not (t.box in price_boxes and t.x > first_x[t.box])]
        accepted = list(reversed(loose[-4:]))

    while name_toks and name_toks[-1].kind in ("sep", "cur"):
        name_toks.pop()
    # "STARTERS ........ PRICE": the column title printed apart at the end of a heading isn't part of it.
    if not accepted:
        while (
            len(name_toks) >= 2
            and name_toks[-1].kind == "word"
            and name_toks[-1].text.strip(".:()").lower() in PRICE_HEADER_WORDS
            and name_toks[-2].box != name_toks[-1].box
        ):
            name_toks.pop()
    name = _clean_name(" ".join(t.text for t in name_toks if t.kind != "cur"))
    used_idx = {t.box for t in name_toks} | {t.box for t in accepted}
    row.used = [b for b in kept if b.idx in used_idx] or kept
    row.prices = []
    base: Optional[float] = None
    for t in reversed(accepted):  # left to right; "124 +20 +30": Butter Dosa is 124 + 20
        if t.plus and base is not None:
            row.prices.append((round(base + t.value, 2), t.x))
        else:
            base = t.value if not t.plus else base
            row.prices.append((t.value, t.x))
    # "Chicken 65": the only number is part of the name's own text. Kept as the price, but a price printed
    # just below (card-style menus) wins and the number goes back into the name.
    row.weak = bool(accepted) and not any(strong(t) for t in accepted)
    if row.weak:
        row.full_name = _clean_name(" ".join(t.text for t in toks if t.kind != "cur"))

    words = re.findall(r"[A-Za-z]+", name)
    if words and all(w.lower() in HEADER_WORDS for w in words):  # "ITEM  PRICE" column headers
        return row
    if _letters(name) < 2:
        if row.prices and not words:
            row.kind = "prices"  # only a price: belongs to the dish on the line above (card-style menus)
        return row
    row.name = name
    row.kind = "priced" if row.prices else "text"
    if row.kind == "text" and name[0] in "([":
        row.kind = "note"  # "( ADD MULTIPLE OPTIONS)", "(Served with chutney)": a note, never a dish or a heading
    return row


def _row_mark(boxes: List[_Box]) -> str:
    """The veg / non-veg symbol at the start or end of a row's text ("● Paneer Tikka", "Chicken 65 ▲")."""
    for b in boxes:
        t = b.text.strip()
        if t and t[0] in _MARKS:
            return t[0]
        if t and t[-1] in _MARKS:
            return t[-1]
    return ""


def _variant_labels(prices: List[Tuple[float, float]], labels: List[Tuple[str, float]]) -> List[str]:
    n = len(prices)
    if labels:
        if n == len(labels):
            return [lab for lab, _ in labels]
        chosen = [min(labels, key=lambda lab: abs(lab[1] - x))[0] for _, x in prices]
        if len(set(chosen)) == n:
            return chosen
    if n in DEFAULT_LABELS:
        return list(DEFAULT_LABELS[n])
    return [f"Option {k + 1}" for k in range(n)]


def _looks_like_heading(name: str) -> bool:
    words = name.split()
    return (
        1 <= len(words) <= 5 and len(name) <= 40 and not name[0].islower() and not name.endswith(".")
        and name[0] not in "([" and name.count(")") <= name.count("(")  # "Onion, Pickles)": the end of a description
    )


def _looks_like_item_name(name: str) -> bool:
    words = name.split()
    return 1 <= len(words) <= 8 and len(name) <= 60 and not name[0].islower() and name[0] not in "(["


def _is_all_caps(text: str) -> bool:
    letters = [c for c in text if c.isalpha()]
    return len(letters) >= 2 and all(c.isupper() for c in letters)


def parse_menu(
    ocr_results: Optional[Sequence[Sequence[Any]]], image_width: Optional[float] = None, exact: bool = False
) -> Dict[str, Any]:
    """Parse RapidOCR output (``[[box, text, score], ...]``) into menu items.

    ``exact``: the boxes come from a PDF's text, so font sizes are exact (a heading only slightly bigger than the
    dishes is still a heading); OCR boxes vary a little in height.

    Returns ``{"items": [...], "categories": [...], "lines": [...], "warnings": [...]}`` where each item is
    ``{"name", "price", "category", "variants": [{"name", "price"}], "confidence", "is_veg", "mark"}``
    (``is_veg``: from a veg / non-veg symbol printed with the name, else None; ``mark``: that symbol).
    """
    boxes: List[_Box] = []
    raw_points: List[List[Tuple[float, float]]] = []
    for idx, entry in enumerate(ocr_results or []):
        try:
            pts, text, score = entry[0], str(entry[1] or ""), float(entry[2])
            pts = [(float(p[0]), float(p[1])) for p in pts]
        except (TypeError, ValueError, IndexError):
            continue
        if not text.strip() or len(pts) < 4:
            continue
        xs, ys = [p[0] for p in pts], [p[1] for p in pts]
        boxes.append(_Box(text.strip(), score, min(xs), min(ys), max(xs), max(ys), idx))
        raw_points.append(pts)

    if not boxes:
        return {"items": [], "categories": [], "lines": [], "warnings": ["No text was detected in the image."]}

    boxes = _deskew(boxes, raw_points)
    columns = _split_columns(boxes, image_width)
    banded = False
    if len(columns) == 1:
        columns = _split_bands(boxes, image_width)
        banded = len(columns) > 1

    lines: List[str] = []
    items: List[Dict[str, Any]] = []
    category: Optional[str] = None
    labels: List[Tuple[str, float]] = []
    section_active = False
    skip: set = set()

    for column in columns:  # left to right; category/labels carry over (newspaper-style flow)
        if banded:
            section_active = False  # a block beside the dishes ("Terms & Conditions") isn't more dishes
        rows = [_parse_row(row_boxes, []) for row_boxes in _group_rows(column)]
        lines.extend(r.raw for r in rows)
        rows = _attach_loose_prices(rows)
        rows = _attach_variant_lines(rows)
        rows = _table_headers(rows)
        rows = _attach_option_rows(rows)
        rows = _join_wrapped(rows)

        significant = [r for r in rows if r.kind not in ("noise", "prices", "note")]
        stats = _column_stats(significant)
        stats["exact"] = exact
        for pos, row in enumerate(significant):
            prev = significant[pos - 1] if pos > 0 else None
            nxt = significant[pos + 1] if pos + 1 < len(significant) else None
            if id(row) in skip:
                continue
            if row.kind == "labels":
                # "Half Full" header (optionally after a heading on the same row): applies to the rows
                # below until the next heading or header.
                labels = row.labels
                if row.name and _looks_like_heading(row.name):
                    category = row.name
                section_active = True
            elif row.kind == "priced" and _is_price_note(row, prev, stats):
                continue  # "Pineapple raita — from ₹90" under a dish: a note in small print, not a dish
            elif row.kind == "priced":
                if labels and not row.variant_names:
                    # Re-parse knowing the label columns, so prices aligned under them become variants.
                    joined = (row.name_before, row.name_after)
                    row = _parse_row(row.boxes, labels)
                    row.ctx_labels = labels
                    row.name_before, row.name_after = joined
                items.extend(_split_inline_items(_make_item(row, category)))
                section_active = True
            elif (
                nxt is not None
                and nxt.kind in ("priced", "labels")
                and _looks_like_heading(row.name)
                # A size header ("Regular  Patiyala") comes right under a section heading, never under a dish
                and (nxt.kind == "labels" or _has_heading_signal(row, prev, stats) or is_section_name(row.name))
                and not (nxt.kind == "priced" and _missed_price(row, stats, exact, section_active))
            ):
                category = row.name  # heading: a text row followed by priced rows
                labels = []
                section_active = True
            elif (
                nxt is not None
                and nxt.kind == "text"
                and pos + 2 < len(significant)
                and significant[pos + 2].kind in ("priced", "labels")
                and _looks_like_heading(row.name)
                and _looks_like_heading(nxt.name)
                and _has_heading_signal(row, prev, stats)
                and _has_heading_signal(nxt, row, stats)
            ):
                # Two headings stacked ("Soup Se Swagat" over "Regular Soup"): the lower one names the section
                category = row.name
                labels = []
                section_active = True
            elif nxt is not None and nxt.kind == "text" and _is_all_caps(row.raw) and _is_all_caps(nxt.raw):
                continue  # restaurant name / super-heading stacked above a heading
            elif (
                nxt is not None
                and nxt.kind == "text"
                and pos + 2 < len(significant)
                and significant[pos + 2].kind in ("priced", "labels")
                and _looks_like_heading(row.name)
                and row.h >= 1.3 * stats["item_h"]
                and len(nxt.name.split()) >= 4
                and nxt.h < row.h
            ):
                # A big heading over a tagline ("Burger" / "Kick Your Good Time With Burger"): the tagline isn't a dish
                category = row.name
                labels = []
                section_active = True
                skip.add(id(nxt))
            elif exact and nxt is not None and nxt.kind == "priced" and prev is not None:
                continue  # in a PDF every price is read: a line without one right above dishes is a sub-heading
            elif section_active and _looks_like_item_name(row.name) and not _is_description(row, prev, stats):
                items.append(_make_item(row, category))  # item whose price was not read
            # else: title/preamble or a description line -> skipped (still present in "lines")

    items = _apply_veg_marks(_dedupe(items), lines, keep_mark=True)
    categories: List[str] = []
    for item in items:
        if item["category"] and item["category"] not in categories:
            categories.append(item["category"])

    warnings: List[str] = []
    if not items:
        warnings.append("No menu items with prices were recognised. Try a sharper, well-lit photo taken straight on.")
    missing = sum(1 for it in items if it["price"] is None)
    if missing:
        warnings.append(f"{missing} item(s) have no price; please fill them in.")
    low = sum(1 for it in items if it["confidence"] < 0.6)
    if low:
        warnings.append(f"{low} item(s) were read with low confidence; please double-check them.")
    return {"items": items, "categories": categories, "lines": lines, "warnings": warnings}


def _attach_loose_prices(rows: List[_Row]) -> List[_Row]:
    """A price alone on its line belongs to the dish just above it: card-style menus print the name, maybe a
    description, then the price below; others centre the price beside a name + description block."""
    out: List[_Row] = []
    for row in rows:
        if row.kind == "prices":
            near = [r for r in reversed(out) if r.kind not in ("noise", "note")][:2]
            target = near[0] if near else None
            # Skip a smaller-font description line between the dish and its price.
            if (
                len(near) == 2
                and near[0].kind == "text"
                and near[1].kind in ("text", "priced")
                and near[0].h <= 0.85 * near[1].h
                and near[1].h <= 1.25 * row.h  # ...but not a big heading above the dish
            ):
                target = near[1]
            if (
                target is not None
                and (target.kind == "text" or (target.kind == "priced" and target.weak))
                and row.cy - target.cy <= 3.0 * max(target.h, row.h)
                and _looks_like_item_name(target.full_name or target.name)
            ):
                if target.kind == "priced":
                    target.name = target.full_name  # "Chicken 65" + "₹ 260" below
                target.prices = row.prices
                target.kind = "priced"
                target.weak = False
                target.used = (target.used or target.boxes) + (row.used or row.boxes)
                continue
        out.append(row)
    return out


_VARIANT_PART_RE = re.compile(
    r"^\s*([A-Za-z][A-Za-z .&'()+-]{0,30}?)\s*[:=\-–]?\s*(?:₹|rs\.?|inr)?\s*(\d{1,5}(?:\.\d{1,2})?)\s*(?:/-)?\s*$", re.I
)


def _variant_line(raw: str) -> Optional[List[Tuple[str, float]]]:
    """"... charcoal grilled — Half 340 / Full 620" -> [("Half", 340), ("Full", 620)]; None for any other line."""
    text = _THOUSANDS_RE.sub(r"\1\2", raw)
    tail = re.split(r"\s[—–-]\s|:\s", text)[-1]
    parts = [p for p in re.split(r"\s*[/|,]\s*", tail) if p.strip()]
    if len(parts) < 2 or len(parts) > 6:
        return None
    out: List[Tuple[str, float]] = []
    for part in parts:
        m = _VARIANT_PART_RE.match(part)
        if not m:
            return None
        label = re.sub(r"\s+", " ", m.group(1)).strip(" -:=")
        value = _parse_price_value(m.group(2))
        if value is None or _letters(label) < 2 or len(label.split()) > 3:
            return None
        out.append((_smart_case(label[0].upper() + label[1:]), value))
    if len({label.lower() for label, _ in out}) != len(out):
        return None
    return out


def _attach_variant_lines(rows: List[_Row]) -> List[_Row]:
    """A line of prices with names under a dish ("Whole chicken, charcoal grilled — Half 340 / Full 620",
    "Veg 130 / Chicken 160") gives that dish its options instead of becoming a dish itself."""
    out: List[_Row] = []
    for row in rows:
        pairs = _variant_line(row.raw) if row.kind in ("priced", "text") and out else None
        if pairs:
            near = [r for r in reversed(out) if r.kind not in ("noise", "note")][:2]
            target = near[0] if near else None
            if (  # skip a description line between the dish and its prices
                len(near) == 2 and near[0].kind == "text" and near[1].kind in ("text", "priced")
                and near[0].h <= 0.85 * near[1].h
            ):
                target = near[1]
            labels = [label for label, _ in pairs]
            if (
                target is not None
                and target.kind in ("priced", "text")
                and not target.variant_names
                and row.cy - target.cy <= 4.0 * max(target.h, row.h)
                and _looks_like_item_name(target.name)
                and (
                    row.h <= 0.9 * target.h  # small print under the dish
                    or all(label.lower() in VARIANT_LABELS for label in labels)
                    or all(label.split()[0].lower() in target.name.lower() for label in labels)
                )
            ):
                x = target.prices[-1][1] if target.prices else max(b.x1 for b in row.boxes)
                target.prices = [(value, x) for _, value in pairs]
                target.variant_names = labels
                target.kind = "priced"
                target.weak = False
                target.used = (target.used or target.boxes) + (row.used or row.boxes)
                continue
        out.append(row)
    return out


def _table_headers(rows: List[_Row]) -> List[_Row]:
    """A row of short column titles over a table of prices ("REGULAR  BUTTER  CHEESE  AMUL GHEE  PODI" over
    "Plain Dosa  124  +20  +30  +30  +40") names the price columns, like a "Half  Full" header does. A title
    printed on two lines ("AMUL" over "GHEE") is one title."""
    for k, row in enumerate(rows):
        if row.kind != "text":
            continue
        cells = [b for b in row.boxes if not _is_noise_text(b.text)]
        if len(cells) < 3 or any(_box_has_price(b) or len(b.text.split()) > 3 or _letters(b.text) < 2 for b in cells):
            continue
        cells.sort(key=lambda b: b.cx)
        titles = {b.idx: b.text.strip() for b in cells}

        def under(r: _Row) -> bool:  # a line holding only the rest of titles above
            return r.kind == "text" and r.cy - row.cy <= 2.0 * row.h and all(
                any(min(o.x1, b.x1) - max(o.x0, b.x0) > 0 for o in cells) for b in r.boxes
            )

        j = k + 1
        rest: List[_Row] = []
        while j < len(rows) and (rows[j].kind in ("noise", "note") or under(rows[j])):
            if rows[j].kind == "text":
                rest.append(rows[j])
            j += 1
        table = []
        while j < len(rows) and rows[j].kind in ("priced", "noise") and len(table) < 6:
            if rows[j].kind == "priced":
                table.append(rows[j])
            j += 1
        if not table:
            continue
        xs = [b.cx for b in cells]
        tol = max(0.5 * min(b - a for a, b in zip(xs, xs[1:])), row.h)
        hit = set()
        aligned_rows = 0
        for r in table:
            near = [min(range(len(xs)), key=lambda c: abs(xs[c] - x)) for _, x in r.prices if min(abs(c - x) for c in xs) <= tol]
            hit.update(near)
            aligned_rows += len(near) >= 2 and len(near) == len(r.prices)
        if len(hit) < 3 or aligned_rows < max(1, len(table) // 2):
            continue
        for r in rest:
            for b in r.boxes:
                owner = max(cells, key=lambda o: min(o.x1, b.x1) - max(o.x0, b.x0))
                titles[owner.idx] = f"{titles[owner.idx]} {b.text.strip()}"
            r.kind = "noise"
        row.labels = [
            (VARIANT_LABELS.get(titles[b.idx].strip(".:()").lower()) or _clean_name(titles[b.idx]), b.cx) for b in cells
        ]
        row.name = ""
        row.kind = "labels"
    return rows


_CONNECTOR_RE = re.compile(r"(?:\b(?:with|and|of|add|in|or|on)|[&+,])$", re.I)


def _wrapped_next_to(a: _Row, b: _Row) -> bool:
    """``b`` is the next printed line of ``a``: right below, same font, starting at the same left edge."""
    h = max(a.h, b.h)
    return (
        0 < b.cy - a.cy <= 1.8 * h
        and abs(min(x.x0 for x in a.boxes) - min(x.x0 for x in b.boxes)) <= 1.5 * h
        and min(a.h, b.h) >= 0.85 * h
    )


def _join_wrapped(rows: List[_Row]) -> List[_Row]:
    """A dish name printed over two lines is one dish: "Make Any Burger Combo Add" + "(Fries + ColdDrink)  99",
    "Classic Walnut Brownie With  144" + "Vanilla Ice Cream", "All Matka Biryani Parcel  50" + "(Extra)"."""
    real = [r for r in rows if r.kind != "noise"]
    for a, b in zip(real, real[1:]):
        if a.kind == "noise" or not _wrapped_next_to(a, b):
            continue
        if (
            a.kind == "text" and b.kind == "priced" and not b.name_before
            and (b.name[:1] in "([" or b.name[:1].islower()) and not a.name.endswith(".")
        ):
            b.name_before = a.name
            b.used = (a.used or a.boxes) + (b.used or b.boxes)
            a.kind = "noise"
        elif a.kind == "priced" and not a.variant_names and not a.name_after and (
            (b.kind == "text" and _CONNECTOR_RE.search(a.name) and _looks_like_item_name(b.name))
            or (b.kind == "note" and len(b.name.split()) <= 2 and len(b.name) <= 16 and not a.name.endswith(")"))
        ):
            a.name_after = b.name
            a.used = (a.used or a.boxes) + (b.used or b.boxes)
            b.kind = "noise"
    return rows


_OPTION_PAIR_RE = re.compile(r"([A-Za-z][A-Za-z .&'-]{0,24}?)\s*(?:₹|\brs\.?)?\s*(\d{1,5}(?:\.\d{1,2})?)(?:\s*/-)?(?:\s+|$)", re.I)


def _option_pairs(raw: str) -> Optional[List[Tuple[str, float]]]:
    """"Aloo 264.00 Onion 279.00" -> [("Aloo", 264), ("Onion", 279)]; None unless the whole line is such pairs."""
    text, pos, out = raw.strip(), 0, []
    while pos < len(text):
        m = _OPTION_PAIR_RE.match(text, pos)
        if not m:
            return None
        label, value = m.group(1).strip(" .-"), _parse_price_value(m.group(2))
        if value is None or _letters(label) < 2 or len(label.split()) > 3:
            return None
        out.append((_smart_case(label), value))
        pos = m.end()
    return out if len(out) >= 2 else None


def _attach_option_rows(rows: List[_Row]) -> List[_Row]:
    """Choices printed under a dish whose own line has no price: "CHUR-CHUR NAAN THALI", its contents, then
    "Aloo 264.00  Onion 279.00" / "Paneer 289.00  Cheese 329.00" are that thali's options, not four dishes.
    Only when a description sits between (a thali, a combo) or the choices are sizes ("Half 120  Full 220"),
    so a heading over a grid of dishes stays a heading."""
    target: Optional[_Row] = None
    last: Optional[_Row] = None
    for k, row in enumerate(rows):
        if row.kind == "noise":
            continue
        pairs = _option_pairs(row.raw) if row.kind == "priced" else None
        if pairs is None:
            target = last = None
            continue
        if target is None or last is None or row.cy - last.cy > 2.0 * max(row.h, last.h):  # else: more of the same choices
            target, described = None, False
            back = [r for r in reversed(rows[:k]) if r.kind != "noise"][:4]
            for r in back:
                if r.kind == "note" or (r.kind == "text" and (r.name.count(")") > r.name.count("(") or r.name.count(",") >= 2)):
                    described = True
                    continue
                if r.kind == "text" and _looks_like_item_name(r.name) and not r.variant_names:
                    target = r
                break
            sizes = all(label.lower() in VARIANT_LABELS for label, _ in pairs)
            if target is None or not (described or sizes) or row.cy - target.cy > 6.0 * max(target.h, row.h):
                target = last = None
                continue
            target.prices, target.variant_names = [], []
        x = max(b.x1 for b in row.boxes)
        target.prices += [(value, x) for _, value in pairs]
        target.variant_names += [label for label, _ in pairs]
        target.kind = "priced"
        target.used = (target.used or target.boxes) + (row.used or row.boxes)
        row.kind = "noise"
        last = row
    return rows


def _missed_price(row: "_Row", stats: Dict[str, Any], exact: bool, section_active: bool) -> bool:
    """A dish whose price the OCR didn't read ("Masala Chai" over the other drinks, after a gap): same size as the
    dishes, not in capitals, named like a dish. Not a heading, so the dishes below keep their own section."""
    return (
        not exact
        and section_active
        and row.h < 1.15 * stats["item_h"]
        and not _is_all_caps(row.raw)
        and is_dish_name(row.name)
    )


def _is_price_note(row: _Row, prev: Optional[_Row], stats: Dict[str, Any]) -> bool:
    """A priced line in small print under a dish, its price away from the price column: a note
    ("Boondi / Mix veg / Pineapple raita — from ₹90"), not a dish. In a PDF every price is read, so a number
    inside a line's own text far from the price column ("Sizzler Serves 4*") is never a dish's price."""
    if stats.get("price_x") is None or not row.prices:
        return False
    far = all(abs(x - stats["price_x"]) > 4 * stats["item_h"] for _, x in row.prices)
    if stats.get("exact") and row.weak and far:
        return True
    if prev is None or prev.kind not in ("priced", "text"):
        return False
    return row.h <= 0.85 * stats["item_h"] and far


def _legend(lines: List[str]) -> Dict[str, bool]:
    """The menu's own key for its symbols: "Veg ● Non-Veg ▲" / "● Veg  ▲ Non-veg" -> {"●": True, "▲": False}."""
    for line in lines:
        toks = _LEGEND_TOKEN_RE.findall(line)
        if len(toks) < 4:
            continue
        is_mark = [t[0] in _MARKS for t in toks]
        word_first = not is_mark[0]
        found: Dict[str, bool] = {}
        for i in range(len(toks) - 1):
            word, mark = (toks[i], toks[i + 1]) if word_first else (toks[i + 1], toks[i])
            if (word_first and not is_mark[i] and is_mark[i + 1]) or (not word_first and is_mark[i] and not is_mark[i + 1]):
                found.setdefault(mark, not word.lower().startswith("non"))
        if True in found.values() and False in found.values():
            return found
    return {}


def _apply_veg_marks(items: List[Dict[str, Any]], lines: List[str], keep_mark: bool = False) -> List[Dict[str, Any]]:
    """Set ``is_veg`` from the symbol printed with each dish (see ``_NONVEG_MARKS``)."""
    legend = _legend(lines)
    marks = {item.get("mark") for item in items if item.get("mark")}
    marks_nonveg = any(legend.get(m) is False or (m not in legend and m in _NONVEG_MARKS) for m in marks)
    out = []
    for item in items:
        item = dict(item)
        mark = item.get("mark") or ""
        veg = item.get("is_veg")
        if mark in legend:
            veg = legend[mark]
        elif mark in _NONVEG_MARKS:
            veg = False
        elif mark in _VEG_MARKS or (mark in _DOT_MARKS and marks_nonveg):
            veg = True
        item["is_veg"] = veg
        if not keep_mark:
            item.pop("mark", None)
        out.append(item)
    return out


def _is_description(row: _Row, prev: Optional[_Row], stats: Dict[str, float]) -> bool:
    """A line describing the dish above ("Served hot with chutney"), not a dish of its own."""
    if prev is None or prev.kind not in ("priced", "text"):
        return False
    if row.h <= 0.85 * stats["item_h"]:
        return True  # smaller font than the dishes
    if row.name.count(")") > row.name.count("("):
        return True  # the end of a bracket opened on the line above: "Plain Rice, Papad, Butter Milk)"
    words = [w for w in re.split(r"[\s,]+", row.name) if w]
    return len(words) >= 4 and ("," in row.name or sum(1 for w in words if w[0].islower()) >= 2)


def _column_stats(rows: List[_Row]) -> Dict[str, float]:
    priced = [r for r in rows if r.kind == "priced"]
    sample = priced or rows
    item_h = statistics.median(r.h for r in sample) if sample else 1.0
    gaps = [b.cy - a.cy for a, b in zip(rows, rows[1:]) if b.cy > a.cy]
    pitch = statistics.median(gaps) if gaps else 1.6 * item_h
    caps = (sum(1 for r in priced if _is_all_caps(r.name)) / len(priced)) if priced else 0.0
    price_xs = [r.prices[-1][1] for r in priced if r.prices]
    price_x = statistics.median(price_xs) if len(price_xs) >= 3 else None
    return {"item_h": item_h, "pitch": pitch, "caps_items": caps, "price_x": price_x}


def _has_heading_signal(row: _Row, prev: Optional[_Row], stats: Dict[str, float]) -> bool:
    """Tell a section heading from an item whose price was not read (both are text rows before a priced row)."""
    if prev is None or prev.kind not in ("priced", "text"):
        return True  # first row of the column, or right after a label header / heading
    if _is_all_caps(row.raw) and stats["caps_items"] < 0.5:
        return True  # "BEVERAGES" among mixed-case items
    if row.h >= (1.08 if stats.get("exact") else 1.15) * stats["item_h"]:
        return True  # bigger font
    return (row.cy - prev.cy) >= 1.25 * stats["pitch"]  # extra space above


def _make_item(row: _Row, category: Optional[str]) -> Dict[str, Any]:
    prices = row.prices
    name = " ".join(p for p in (row.name_before, row.name, row.name_after) if p)
    variants: List[Dict[str, Any]] = []
    if len(prices) >= 2:
        names = row.variant_names if len(row.variant_names) == len(prices) else _variant_labels(prices, row.ctx_labels)
        variants = [{"name": n, "price": p} for n, (p, _) in zip(names, prices)]
        # "Tandoori Chicken (Half / Full)" with Half and Full prices: the options say it, the name needn't
        options = re.search(r"\s*[(\[]([^()\[\]]*/[^()\[\]]*)[)\]]\s*$", name)
        if options and {w.strip().lower() for w in options.group(1).split("/")} == {n.lower() for n in names}:
            name = name[: options.start()].strip() or name
    price = max(p for p, _ in prices) if prices else None
    used = row.used or row.boxes
    confidence = round(sum(b.score for b in used) / len(used), 2) if used else 0.0
    return {
        "name": name, "price": price, "category": category, "variants": variants, "confidence": confidence,
        "is_veg": None, "mark": row.mark,
    }


def _split_inline_items(item: Dict[str, Any]) -> List[Dict[str, Any]]:
    """'Aloo 264.00 Onion' priced 279 -> Aloo 264 and Onion 279 (several dishes printed on one line).

    Only a decimal price ("264.00") splits a name: plain numbers stay ("Chicken 65", "7 Up").
    """
    if item["variants"] or item["price"] is None:
        return [item]
    parts = _INNER_PRICE_RE.split(f" {item['name']} ")
    if len(parts) < 3:
        return [item]
    names = [_clean_name(p) for p in parts[0::2]]
    prices = [_parse_price_value(p) for p in parts[1::2]] + [item["price"]]
    if len(names) != len(prices) or any(_letters(n) < 2 for n in names) or any(p is None for p in prices):
        return [item]
    return [{**item, "name": n, "price": p} for n, p in zip(names, prices)]


def _dedupe(items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    seen = set()
    out = []
    for item in items:
        # Ignore spacing/punctuation so "PaneerTikka" and "Paneer Tikka" from two photos collapse.
        key = (re.sub(r"[^0-9a-z]", "", item["name"].lower()), item["price"])
        if key in seen:
            continue
        seen.add(key)
        out.append(item)
    return out


def merge_results(results: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Combine per-image parse results (multi-photo upload) into one response."""
    items: List[Dict[str, Any]] = []
    lines: List[str] = []
    warnings: List[str] = []
    multi = len(results) > 1
    for n, res in enumerate(results, start=1):
        items.extend(res["items"])
        lines.extend(res["lines"])
        warnings.extend(f"Image {n}: {w}" if multi else w for w in res["warnings"])
    from app.services.menu_categories import assign_categories

    # Every dish in a sensible section (from the menu's headings and the dish names), listed section by section
    items = assign_categories(_apply_veg_marks(_dedupe(items), lines))
    categories: List[str] = []
    for item in items:
        if item["category"] and item["category"] not in categories:
            categories.append(item["category"])
    return {"items": items, "categories": categories, "lines": lines, "warnings": warnings}
