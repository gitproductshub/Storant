"""Is this picture (or PDF page) a menu at all? (docs/features/010_AI_Menu_Generator.md)

A screenshot of an app, a selfie, a bill or a letter must not turn into "menu items". The scan checks each photo
before reading it fully:

1. ``menu_ocr.PageReader`` finds every line of text in the photo (the fast part of OCR).
2. Only a sample of those lines (``SAMPLE_LINES``) is read, and ``judge`` looks at what they say.
3. A clear "not a menu" stops the scan right there (about a second on a normal server); otherwise the rest of
   the lines are read and the whole page is judged once more (``judge_result``).

The verdict leans towards "menu": only clear signs of something else refuse a photo; anything doubtful is read
fully and judged with everything on the page. Pure functions apart from the OCR in ``PageReader``.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Sequence

from app.services.menu_categories import is_food_word_line

SAMPLE_LINES = 36
# Fewer lines of text than this in a whole photo: a picture with a word or two on it, not a menu page
MIN_LINES = 3

MENU = "menu"
NOT_MENU = "not_menu"
UNSURE = "unsure"

# Why a photo was refused (the app shows its own text for each, in the owner's language)
NO_TEXT = "no_text"  # nothing written in the picture (food photo, selfie, scenery)
SCREEN = "screen"  # an app or website screenshot
DOCUMENT = "document"  # writing, but no dishes and prices (letter, bill, notice, chat)

# Words of app screens and websites ("Settings", "Sign in", "Dashboard"). One or two can be on a menu
# ("Order online", "Follow us"), so it takes several of them, outnumbering the dishes, to call a picture a screen.
_SCREEN_RE = re.compile(
    r"\b(settings?|dashboard|log\s*in|login|log\s*out|logout|sign\s*in|sign\s*up|sign\s*out|signup|password|"
    r"username|e-?mail|search|notifications?|inbox|messages?|chats?|profile|my\s*account|accounts?|"
    r"cart|checkout|wishlist|download|upload|share|subscribe|followers|following|likes?|comments?|"
    r"cancel|submit|continue|next|previous|back|close|edit|delete|remove|save|update|install|"
    r"filters?|sort|select|view\s*all|see\s*all|show\s*more|load\s*more|help|support|privacy|"
    r"reports?|analytics|inventory|customers?|staff|manage|admin|owner|offers\s*&\s*rewards|"
    r"orders?|kitchen|billing|invoice|receipt|payments?|paid|unpaid|due|balance|transactions?|"
    r"online|offline|connected|sync|loading|refresh|today|yesterday|tomorrow|notes?|tasks?|calendar|"
    r"home|explore|feed|stories|reels|status|calls?|contacts?|gallery|camera|photos?|videos?|"
    r"wi-?fi|bluetooth|battery|airplane|volume|brightness|desktop|tab|tabs|window|browser|"
    r"click|tap|swipe|scroll|enter|type|keyboard|ask|new\s*chat|reply|forward|send|sent|delivered|seen|"
    r"development|access|version|beta|loading|error|warning|success|retry|try\s*again|dark\s*mode|light\s*mode|"
    r"stock|qty|units?|total|subtotal|sub\s*total|grand\s*total|amount|tax\s*invoice|bill\s*no|"
    r"page|pages|chapter|dear|regards|sincerely|subject|date)\b",
    re.I,
)
# A clock ("12:12 PM"), date ("09-12-2026"), percentage ("45%") or web address: screens are full of them
_SCREEN_BITS_RE = re.compile(
    r"\b\d{1,2}:\d{2}\s*(?:am|pm)?\b|\b\d{1,2}[-/.]\d{1,2}[-/.]\d{2,4}\b|\b\d{1,3}\s*%|"
    r"https?://|www\.|\.(?:com|in|app|org|net|io)\b|@\w",
    re.I,
)
# A line that is only a button ("Add", "+ Add", "Pay"): a food app or till lists one under every dish
_BUTTON_RE = re.compile(r"[+\s]*(?:add|pay|buy|book)[+\s]*", re.I)
_PRICE_RE = re.compile(r"(?:₹|\brs\.?|\binr)\s*\d{1,5}|\b\d{2,5}(?:\.\d{2})?\s*(?:/-)?\s*$|^\s*\d{2,5}(?:\.\d{2})?\b", re.I)
_WORD_RE = re.compile(r"[A-Za-z]{2,}")


@dataclass
class Verdict:
    kind: str  # MENU | NOT_MENU | UNSURE
    reason: str = ""  # for NOT_MENU: NO_TEXT | SCREEN | DOCUMENT
    lines: int = 0
    food: int = 0
    screen: int = 0
    prices: int = 0

    @property
    def is_menu(self) -> bool:
        return self.kind != NOT_MENU

    def describe(self) -> str:
        return f"{self.kind}{'/' + self.reason if self.reason else ''} (lines {self.lines}, food {self.food}, screen {self.screen}, prices {self.prices})"


def _texts(entries: Sequence[Any]) -> List[str]:
    out = []
    for e in entries:
        text = e[1] if isinstance(e, (list, tuple)) and len(e) > 1 else e
        text = str(text or "").strip()
        if text:
            out.append(text)
    return out


def judge(
    entries: Sequence[Any], total_lines: Optional[int] = None, priced_items: Optional[int] = None, digital: bool = False
) -> Verdict:
    """Judge a picture from lines of its text (OCR results ``[[box, text, score], ...]`` or plain strings).

    ``total_lines``: how many lines of text the whole picture has (when ``entries`` is only a sample of them);
    ``priced_items``: dishes with a price the parser found (when the whole page was read);
    ``digital``: a screenshot / computer-made image, not a camera photo (``menu_ocr.is_digital_image``).
    """
    texts = _texts(entries)
    lines = total_lines if total_lines is not None else len(texts)
    wordy = [t for t in texts if _WORD_RE.search(t)]
    food = sum(1 for t in wordy if is_food_word_line(t))
    screen = sum(1 for t in texts if _SCREEN_RE.search(t) or _SCREEN_BITS_RE.search(t) or _BUTTON_RE.fullmatch(t))
    prices = sum(1 for t in texts if _PRICE_RE.search(t))
    v = Verdict(UNSURE, lines=lines, food=food, screen=screen, prices=prices)

    if not wordy or (lines < MIN_LINES and not priced_items):
        v.kind, v.reason = NOT_MENU, NO_TEXT
        return v
    # An app or web page: its buttons and menus outnumber the dishes. A screenshot of a food app (cart, prices,
    # dish names) counts too: that's not the restaurant's printed menu.
    # Running text (a letter, an article): mostly long lines, no dishes, no prices
    long_lines = sum(1 for t in wordy if len(t.split()) >= 7)
    if len(wordy) >= 8 and long_lines >= 0.4 * len(wordy) and food <= 0.2 * len(wordy) and prices <= 1:
        v.kind, v.reason = NOT_MENU, DOCUMENT
        return v
    # On a screenshot the dishes of a food app (cart, prices) can outnumber its buttons, so there a smaller share
    # of app words is enough; a camera photo needs them to outnumber the dishes clearly.
    # (A till / billing screen lists dishes with prices too; its buttons and totals still make up a sixth of it.)
    share, part = (0.6, 0.15) if digital else (1.5, 0.2)
    if screen >= 4 and screen >= share * max(food, 1) and screen >= part * len(texts):
        v.kind, v.reason = NOT_MENU, SCREEN
        return v
    enough = len(texts) >= 12
    if priced_items is not None:
        # The whole page was read: a menu has dishes with prices, or at least many dish names
        if priced_items >= 1 and food >= 1 or priced_items >= 3 and screen < max(4, priced_items):
            v.kind = MENU  # dishes with prices (a page of a PDF may hold just one); a shop's price list
        elif food >= 4 and food >= screen:
            v.kind = MENU  # a menu whose prices weren't read (the review asks for them)
        else:
            v.kind, v.reason = NOT_MENU, SCREEN if screen > food and screen >= 3 else DOCUMENT
        return v
    if food >= 3 or (food >= 1 and prices >= 3):
        v.kind = MENU
    elif enough and food == 0 and prices <= 1:
        v.kind, v.reason = NOT_MENU, SCREEN if screen >= 4 else DOCUMENT
    return v


def judge_result(result: Dict[str, Any], digital: bool = False) -> Verdict:
    """Judge a fully read page (``menu_ocr.parse_menu`` output) from its lines and the dishes found."""
    priced = sum(1 for item in result.get("items", []) if item.get("price") is not None)
    return judge(result.get("lines", []), priced_items=priced, digital=digital)
