"""Sensible categories for scanned menu items (docs/features/010_AI_Menu_Generator.md).

The parser takes a dish's category from the heading printed above it on the menu ("STARTERS", "Roti Ki
Tokri"). That fails when a menu has no headings, when OCR misses a heading (the dishes after it stay under the
heading before), or when the restaurant's name or a tagline is taken as the only heading. Here each dish name is
also matched against common Indian menu words, so:

* dishes without a heading get a category from their name ("Tomato Soup" -> Soups, "Butter Naan" -> Breads,
  "Dal Makhani" / "Kadai Paneer" / "Mix Veg" -> Main Course);
* a "heading" whose dishes belong to many different kinds (a restaurant name over the whole page) is replaced
  by each dish's own category;
* dishes at the end of a section that plainly belong to another section (desserts after the breads, because the
  "DESSERTS" heading wasn't read) move to that section.

A heading that names a kind of food the menu's own way ("Soup Se Swagat", "Main Course", "Tandoor Se") is kept:
the owner's words win over ours. Pure functions, no I/O.
"""
from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Sequence, Tuple

SOUPS = "Soups"
STARTERS = "Starters"
MAIN_COURSE = "Main Course"
BREADS = "Breads"
RICE = "Rice & Biryani"
SOUTH_INDIAN = "South Indian"
CHINESE = "Chinese"
FAST_FOOD = "Pizza, Burgers & Sandwiches"
SNACKS = "Snacks & Chaat"
THALI = "Thali & Combos"
SIDES = "Salads & Raita"
DESSERTS = "Desserts"
BEVERAGES = "Beverages"


def _words(*patterns: str) -> "re.Pattern[str]":
    return re.compile(r"\b(?:" + "|".join(patterns) + r")\b", re.I)


# Checked in this order; the first match wins. The order settles names that hold words of two kinds:
# "Sweet Corn Soup" is a soup (not a sweet), "Masala Chai" a drink, "Chole Bhature" a snack (not bread),
# "Paneer Paratha" a bread, "Veg Fried Rice" Chinese (not rice), "Dal Fry" a curry (not a fried starter),
# "Paneer Tikka Masala" a curry while "Paneer Tikka" is a starter.
_RULES: List[Tuple[str, "re.Pattern[str]"]] = [
    (SOUPS, _words(r"soups?", r"shorba", r"shorb[ae]", r"manchow", r"rasam", r"broth", r"talumein")),
    (BEVERAGES, _words(
        r"tea", r"chai", r"coffee", r"lassi", r"chaas", r"chhach", r"chach", r"butter\s*milk", r"juices?", r"shakes?",
        r"milk\s*shakes?", r"smoothies?", r"mojitos?", r"lemonade", r"nimbu\s*pani", r"shikanji", r"soda", r"water",
        r"cold\s*drinks?", r"soft\s*drinks?", r"colas?", r"coke", r"pepsi", r"sprite", r"fanta", r"7\s*up",
        r"thums\s*up", r"limca", r"mazaa?", r"frooti", r"mocktails?", r"coolers?", r"frapp[eé]", r"lattes?",
        r"cappuccino", r"espresso", r"americano", r"mocha", r"hot\s*chocolate", r"jal\s*jeera", r"sharbat",
        r"badam\s*milk", r"haldi\s*doodh", r"kokum", r"energy\s*drink", r"red\s*bull", r"beverages?", r"drinks?",
    )),
    (DESSERTS, _words(
        r"gulab\s*jamun", r"ras\s*malai", r"rasgull?a", r"rasgolla", r"rasogolla", r"kheer", r"halwa", r"halva",
        r"ice\s*creams?", r"kulfi", r"brownies?", r"cakes?", r"pastry", r"pastries", r"jalebi", r"rabri", r"rabdi",
        r"sundaes?", r"mousse", r"puddings?", r"falooda", r"faluda", r"shrikhand", r"barfi", r"burfi", r"ladd?oo?",
        r"laddu", r"phirni", r"firni", r"custard", r"tiramisu", r"cheesecake", r"waffles?", r"desserts?",
        r"sweets", r"kaju\s*katli", r"malpua", r"shahi\s*tukda", r"double\s*ka\s*meetha", r"gajar\s*halwa",
        r"moong\s*dal\s*halwa", r"basundi", r"kalakand", r"peda", r"sandesh", r"cham\s*cham",
    )),
    (SNACKS, _words(
        r"pav\s*bhaji", r"vada\s*pav", r"wada\s*pav", r"samosas?", r"kachori", r"chaat", r"bhel(?:\s*puri)?",
        r"pani\s*puri", r"golgapp?as?", r"gol\s*gappe", r"puchkas?", r"sev\s*puri", r"dahi\s*puri", r"papdi",
        r"dabeli", r"chole\s*bhature", r"chole\s*bhatura", r"chole\s*kulche", r"chole\s*kulcha", r"aloo\s*tikki",
        r"poha", r"dhokla", r"khaman", r"maggi", r"dahi\s*bhall?a", r"dahi\s*vada", r"puri\s*bhaji",
        r"poori\s*bhaji", r"puri\s*sabzi", r"poori\s*sabji", r"misal(?:\s*pav)?", r"bread\s*pakora", r"snacks?",
    )),
    (BREADS, _words(
        r"naan", r"nan", r"roti", r"rotis", r"chapati", r"chapatti", r"chapathi", r"phulka", r"paratha",
        r"parantha", r"parotta", r"porotta", r"kulcha", r"bhatura", r"bhature", r"puri", r"poori",
        r"rumali", r"roomali", r"lachha", r"laccha", r"missi", r"tandoori\s*roti", r"(?<!garlic )breads?", r"tokri",
    )),
    (THALI, _words(r"thali", r"combos?", r"meals?", r"meal\s*box", r"lunch\s*box")),
    (CHINESE, _words(
        r"noodles?", r"chow\s*mein", r"chowmein", r"hakka", r"schezwan", r"szechuan", r"sichuan", r"manchurian",
        r"chilli", r"chili", r"fried\s*rice", r"spring\s*rolls?", r"momos?", r"dim\s*sums?", r"chop\s*suey",
        r"chopsuey", r"kung\s*pao", r"dragon", r"triple\s*rice", r"chinese",
    )),
    (RICE, _words(
        r"biryani", r"biriyani", r"briyani", r"pulao", r"pulav", r"pilaf", r"khichdi", r"khichri", r"rice",
        r"chawal", r"tahiri",
    )),
    (SOUTH_INDIAN, _words(
        r"dosas?", r"dosai", r"idlis?", r"idly", r"vadas?", r"wadas?", r"uttapam", r"uthappam", r"uttappa",
        r"appam", r"sambh?ar", r"upma", r"pongal", r"medu", r"rava", r"pesarattu", r"south\s*indian",
    )),
    (FAST_FOOD, _words(
        r"pizzas?", r"burgers?", r"sandwich(?:es)?", r"fries", r"french\s*fries", r"wraps?", r"pastas?", r"frankie",
        r"hot\s*dogs?", r"garlic\s*bread", r"nachos", r"tacos?", r"subs?", r"kathi\s*rolls?", r"rolls?",
        r"quesadillas?", r"cheese\s*balls?",
    )),
    (SIDES, _words(
        r"raita", r"salads?", r"papad", r"pickles?", r"achar", r"curd", r"plain\s*dahi", r"chutney",
        r"onion\s*rings?\s*salad", r"kachumber",
    )),
    # Words only a starter has: these beat the curry words below ("Palak Pakora", "Hara Bhara Kabab")
    (STARTERS, _words(
        r"pakoras?", r"pakodas?", r"bhajias?", r"bhajji", r"kabab", r"kebab", r"kababs", r"kebabs", r"kabob",
        r"seekh", r"sheekh", r"65", r"lollipops?", r"nuggets", r"fingers", r"cutlets?", r"malai\s*tikka",
        r"hariyali\s*tikka", r"tangdi", r"tikka\s*(?:dry|starter)",
    )),
    # Curries named the way only a curry is: these beat the starter words below ("Paneer Tikka Masala")
    (MAIN_COURSE, _words(
        r"tikka\s*masala", r"butter\s*masala", r"butter\s*chicken", r"makhani", r"makhanwala", r"lababdar",
        r"do\s*pyaz[ae]", r"do\s*pyaja", r"kadai", r"kadhai", r"karahi", r"handi", r"korma", r"kurma",
        r"kofta", r"curry", r"curries", r"gravy", r"rogan\s*josh", r"saag", r"sarson", r"palak", r"dal", r"daal",
        r"dhal", r"rajma", r"chole", r"chana", r"channa", r"kadhi", r"sabzi", r"sabji", r"subzi", r"subji",
        r"bhindi", r"bhendi", r"baingan", r"bharta", r"dum\s*aloo", r"jeera\s*aloo", r"aloo\s*gobi",
        r"aloo\s*matar", r"mix(?:ed)?\s*veg(?:etables?)?", r"navratan", r"methi", r"shahi", r"bhurji",
        r"keema", r"kheema", r"vindaloo", r"jalfrezi", r"nihari", r"paya", r"salan", r"stew", r"main\s*course",
    )),
    (STARTERS, _words(
        r"tikka", r"tikkas", r"kabab", r"kebab", r"kababs", r"kebabs", r"kabob", r"seekh", r"sheekh",
        r"tandoori", r"tangdi", r"hariyali", r"afghani", r"reshmi", r"malai\s*tikka", r"65", r"lollipops?",
        r"wings", r"pakoras?", r"pakodas?", r"bhajias?", r"bhajji", r"fingers", r"nuggets", r"crispy", r"cutlets?",
        r"chaap", r"fry", r"fried", r"amritsari", r"starters?", r"appeti[sz]ers?", r"platter", r"popcorn",
        r"peri\s*peri", r"strips",
    )),
    # Dishes named only by what's in them: almost always a curry on an Indian menu
    (MAIN_COURSE, _words(r"paneer", r"chicken", r"mutton", r"gosht", r"egg", r"anda", r"aloo", r"gobi", r"matar",
                         r"mushroom", r"fish", r"prawns?", r"masala")),
]

# Words a heading uses to name a kind of food (in any language a menu might use): such a heading is kept as
# the menu prints it.
_HEADING_WORDS = _words(
    r"soups?", r"shorba", r"starters?", r"appeti[sz]ers?", r"snacks?", r"chaat", r"main\s*course", r"mains?",
    r"curries", r"curry", r"sabzi", r"sabji", r"subzi", r"dal", r"daal", r"breads?", r"rotis?", r"tokri", r"naan",
    r"rice", r"biryani", r"pulao", r"chawal", r"south\s*indian", r"dosas?", r"chinese", r"oriental", r"noodles",
    r"pizzas?", r"burgers?", r"sandwich(?:es)?", r"fast\s*food", r"thali", r"combos?", r"meals?", r"salads?",
    r"raita", r"sides?", r"accompaniments?", r"desserts?", r"sweets?", r"mithai", r"beverages?", r"drinks?",
    r"shakes?", r"mocktails?", r"juices?", r"tea", r"coffee", r"tandoor", r"tandoori", r"kebabs?", r"kababs?",
    r"grills?", r"barbecue", r"bbq", r"sizzlers?", r"specials?",
    r"chicken", r"mutton", r"seafood", r"fish", r"egg", r"paneer", r"pasta", r"wraps?", r"rolls?", r"momos?",
    r"breakfast", r"lunch", r"dinner", r"ice\s*creams?", r"kulfi", r"lassi", r"pav\s*bhaji", r"extras?", r"add[\s-]*ons?",
)

# Kinds of dish that a section of another kind never holds: dishes like these at the end of a section start a
# section of their own (its heading was missed). Soups and Chinese dishes often sit among the starters, breads
# under a "Tandoor" heading, rice beside the curries; desserts, drinks and breads don't.
_DISTINCT = {DESSERTS, BEVERAGES, BREADS}
# Words of a restaurant's name, not of a menu section ("Highway Dhaba", "Hotel Annapurna", "Sharma Bhojnalaya")
_BUSINESS_RE = _words(
    r"dhaba", r"restaurant", r"restro", r"resto", r"hotel", r"cafe", r"café", r"bhojnalaya?", r"bhojanalaya?",
    r"caterers", r"foods", r"family", r"bistro", r"diner", r"eatery", r"canteen", r"mess", r"pvt", r"ltd",
)

# Which standard kind a known heading is (to tell whether trailing dishes contradict it)
_HEADING_KIND: List[Tuple[str, "re.Pattern[str]"]] = [
    (DESSERTS, _words(r"desserts?", r"sweets?", r"mithai", r"ice\s*creams?", r"kulfi")),
    (BEVERAGES, _words(r"beverages?", r"drinks?", r"shakes?", r"mocktails?", r"juices?", r"tea", r"coffee", r"lassi")),
    (BREADS, _words(r"breads?", r"rotis?", r"tokri", r"naan")),
    (SOUPS, _words(r"soups?", r"shorba")),
    (STARTERS, _words(r"starters?", r"appeti[sz]ers?")),
    (MAIN_COURSE, _words(r"main\s*course", r"mains?", r"curries", r"curry", r"sabzi", r"sabji", r"subzi")),
    (RICE, _words(r"rice", r"biryani", r"pulao", r"chawal")),
]


# A line that is the name of a menu section and nothing else ("MAIN COURSE", "Veg Starters", "Soups & Salads"):
# a heading even when it is printed like the dishes (same size, no extra space)
_SECTION_NOUN = (
    r"(?:soups?|shorbas?|starters?|appeti[sz]ers?|main\s*course|mains|breads?|rotis?|roti|rice|biryanis?|"
    r"desserts?|sweets|beverages?|drinks|cold\s*drinks|hot\s*drinks|shakes|milk\s*shakes|mocktails|juices|snacks|"
    r"chaat|salads?|raitas?|accompaniments|sides|combos|thalis?|pizzas|burgers|sandwiches|noodles|curries|sabzi|"
    r"sabjis?|dal|dals|tandoor|kebabs|kababs|momos|specials|add[\s-]*ons|extras|south\s*indian|chinese|"
    r"continental|ice\s*creams|tea\s*&\s*coffee|breakfast)"
)
_SECTION_RE = re.compile(
    rf"^(?:(?:veg|non[\s-]*veg|indian|chinese|tandoori|special|our|hot|cold|fresh|house)\s+)*{_SECTION_NOUN}"
    rf"(?:\s*(?:&|and|/|,)\s*{_SECTION_NOUN})*$",
    re.I,
)


def is_section_name(text: str) -> bool:
    return bool(_SECTION_RE.match(re.sub(r"\s+", " ", (text or "").strip(" :.-")))) and len(text) <= 40


def guess_category(name: str) -> Optional[str]:
    """The usual menu section for a dish, from its name; None when the name says nothing about it."""
    text = (name or "").strip()
    if not text:
        return None
    for category, pattern in _RULES:
        if pattern.search(text):
            return category
    return None


def is_dish_name(text: str) -> bool:
    """A dish ("Masala Chai"), not a section of the menu ("Beverages", "Chef's Specials")."""
    return guess_category(text) is not None and not _known_heading(text) and not is_section_name(text)


def is_food_word_line(text: str) -> bool:
    """Does this text name a dish or a menu section? Used to tell a menu from other pictures."""
    return guess_category(text) is not None or bool(_HEADING_WORDS.search(text or ""))


def _known_heading(heading: str) -> bool:
    return bool(_HEADING_WORDS.search(heading))


def _heading_kind(heading: str) -> Optional[str]:
    for kind, pattern in _HEADING_KIND:
        if pattern.search(heading):
            return kind
    return None


def _groups(items: Sequence[Dict[str, Any]]) -> List[Tuple[Optional[str], List[int]]]:
    """Consecutive runs of items under the same heading: [(heading, [indexes]), ...]."""
    out: List[Tuple[Optional[str], List[int]]] = []
    for i, item in enumerate(items):
        cat = item.get("category") or None
        if out and out[-1][0] == cat:
            out[-1][1].append(i)
        else:
            out.append((cat, [i]))
    return out


def assign_categories(items: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Give every dish a sensible category (see the module docstring), then list the items section by section:
    sections in the order they first appear, dishes in menu order within a section. Returns new dicts."""
    items = [dict(item) for item in items]
    guesses = [guess_category(item.get("name") or "") for item in items]
    final: List[Optional[str]] = [item.get("category") or None for item in items]

    for heading, idx in _groups(items):
        if heading is None:
            for i in idx:
                final[i] = guesses[i]
            continue
        if not _known_heading(heading):
            # A heading in its own words ("Chef's Specials") is a real section when its dishes are mostly of one
            # kind. The restaurant's name or a tagline over dishes of several kinds isn't: each dish takes its own.
            kinds = [guesses[i] for i in idx if guesses[i]]
            counts: Dict[str, int] = {}
            for k in kinds:
                counts[k] = counts.get(k, 0) + 1
            top = max(counts.values()) if counts else 0
            mixed = len(counts) >= 3 and top * 2 <= len(kinds) or len(counts) >= 2 and len(kinds) >= 4 and top < 0.7 * len(kinds)
            if mixed or counts and _BUSINESS_RE.search(heading):
                for i in idx:
                    final[i] = guesses[i]
                continue
            # A dish read as a heading (its price was missed: "Masala Chai" over the other drinks): the section is
            # the dishes' own kind
            own = guess_category(heading)
            if own and counts and set(counts) == {own}:
                for i in idx:
                    final[i] = own
                continue
        # Dishes at the end of the section that clearly belong elsewhere (the next heading wasn't read). Not under
        # a heading of mixed food the menu names its own way ("Tandoor Se" ends with its rotis on purpose).
        kind = _heading_kind(heading)
        if kind is None and _known_heading(heading):
            continue
        tail: List[int] = []
        tail_kind: Optional[str] = None
        for i in reversed(idx):
            g = guesses[i]
            if g is None:
                tail.append(i)
                continue
            if g in _DISTINCT and g != kind and tail_kind in (None, g):
                tail_kind = g
                tail.append(i)
                continue
            break
        while tail and guesses[tail[-1]] is None:  # the run starts at its first recognised dish
            tail.pop()
        tail_known = [i for i in tail if guesses[i] == tail_kind]
        if tail_kind and len(tail_known) >= 2 and len(tail) < len(idx):
            for i in tail:
                final[i] = tail_kind

    # A dish nothing is known about, between two dishes of one section, is in that section
    for i, cat in enumerate(final):
        if cat is None and 0 < i < len(final) - 1 and final[i - 1] and final[i - 1] == final[i + 1]:
            final[i] = final[i - 1]

    order: Dict[Optional[str], int] = {}
    for cat in final:
        order.setdefault(cat, len(order))
    for item, cat in zip(items, final):
        item["category"] = cat
    ranked = sorted(range(len(items)), key=lambda i: (order[final[i]] if final[i] is not None else len(order), i))
    return [items[i] for i in ranked]
