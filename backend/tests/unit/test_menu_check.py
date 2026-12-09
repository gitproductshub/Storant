"""Telling a menu from other pictures (app/services/menu_check.py), from the lines of text OCR found."""
from app.services import menu_check
from app.services.menu_check import MENU, NOT_MENU, judge

POS_SCREEN = [
    "Sharma Da Dhaba", "OWNER", "Home", "Billing (POS)", "Running tables", "Online orders", "Kitchen", "Menu & items",
    "Inventory", "Customers", "Offers & rewards", "Reports", "Owner's watch", "Settings", "Development access",
    "Rajesh Sharma · Online", "Search items or scan barcode", "Dine in", "Takeaway", "Delivery", "Table 12",
    "Paneer Tikka", "₹240", "Add", "Butter Naan", "₹45", "Add", "Dal Makhani", "₹210", "Add", "Masala Chai", "₹30",
    "Add", "Current bill", "Subtotal ₹330", "GST 5% ₹16.50", "Total ₹346.50", "Send KOT", "Pay", "Hold bill", "Discount",
    "Customer: Walk-in", "12:12 PM",
]
SCAN_SCREEN = [
    "Sharma Da Dhaba", "OWNER", "Online orders", "Kitchen", "MANAGE", "Menu & items", "Inventory", "Customers",
    "Offers & rewards", "BUSINESS", "Reports", "Owner's watch", "Settings", "Development access", "Rajesh Sharma",
    "Online", "EN", "Scan menu photo", "Large menus and scanned pages can take a few minutes", "Photos", "Reading",
    "Review", "Done", "Reading your menu...", "Reading names and prices...", "0 photos / 1 · 0 items found · 0:59",
    "You can leave this screen, use any other part of the app, or even close it.", "Keep using the app", "Cancel",
]
LETTER = [
    "Annual Maintenance Contract",
    "1. The service provider shall inspect all equipment at the premises every quarter",
    "and submit a written report to the management within seven working days of each",
    "visit, including any parts replaced and the reasons for replacement.",
] * 4
MENU_LINES = [
    "HIGHWAY DHABA", "SOUPS", "Tomato Soup", "90", "Sweet Corn Soup", "100", "STARTERS", "Paneer Tikka", "240",
    "Hara Bhara Kabab", "180", "MAIN COURSE", "Dal Makhani", "210", "Kadai Paneer", "260", "BREADS", "Butter Naan", "45",
    "Tandoori Roti", "20", "Ph: 98765 43210", "Home delivery available",
]


def test_a_screenshot_of_the_app_is_not_a_menu():
    for lines in (SCAN_SCREEN, POS_SCREEN):
        v = judge(lines, digital=True)
        assert (v.kind, v.reason) == (NOT_MENU, menu_check.SCREEN), v.describe()
    # Even photographed (not a screenshot file), a screen full of buttons is no menu
    assert judge(SCAN_SCREEN).kind == NOT_MENU


def test_a_food_app_screenshot_is_refused_even_though_it_lists_dishes_and_prices():
    v = judge(POS_SCREEN, priced_items=4, digital=True)
    assert (v.kind, v.reason) == (NOT_MENU, menu_check.SCREEN), v.describe()


def test_a_photo_of_a_till_screen_full_of_dishes_is_refused():
    """Photographed (not a screenshot file): the dish tiles outnumber the menu words, the "Add" buttons give it away."""
    tiles = []
    for dish in ("Paneer Tikka", "Butter Naan", "Dal Makhani", "Masala Chai", "Jeera Rice", "Veg Biryani", "Kadai Paneer",
                 "Sweet Lassi", "Gulab Jamun", "Cold Coffee"):
        tiles += [dish, "₹120", "Add"]
    lines = ["Sharma Da Dhaba", "Home", "Billing (POS)", "Kitchen", "Inventory", "Customers", "Reports", "Settings"] + tiles
    v = judge(lines + ["Current bill", "Subtotal ₹330", "Total ₹346.50", "Send KOT", "Pay", "Hold bill"], priced_items=10)
    assert (v.kind, v.reason) == (NOT_MENU, menu_check.SCREEN), v.describe()


def test_a_letter_is_not_a_menu():
    v = judge(LETTER)
    assert (v.kind, v.reason) == (NOT_MENU, menu_check.DOCUMENT), v.describe()


def test_a_picture_without_writing_is_not_a_menu():
    assert (judge([]).kind, judge([]).reason) == (NOT_MENU, menu_check.NO_TEXT)
    assert judge(["Happy", "Birthday"]).reason == menu_check.NO_TEXT
    assert judge(["12", "45"], total_lines=2).reason == menu_check.NO_TEXT


def test_real_menus_pass():
    assert judge(MENU_LINES).kind == MENU
    assert judge(MENU_LINES, digital=True).kind == MENU  # a menu designed on a computer (PNG export)
    assert judge(MENU_LINES, priced_items=8).kind == MENU
    # A sample of a big menu photo (only some lines read) is enough
    assert judge(MENU_LINES[:12], total_lines=120).kind == MENU
    # A shop's price list: no dish words, but many prices
    shop = ["Pen", "10", "Notebook 40", "Pencil Box ₹60", "Eraser 5", "Geometry Box 120", "Stapler 85"]
    assert judge(shop, priced_items=6).kind == MENU
    # One page of a PDF menu may hold a single dish
    assert judge(["Pasta", "Red Pasta 189"], priced_items=1).kind == MENU


def test_a_menu_with_a_few_app_words_in_its_footer_is_still_a_menu():
    footer = ["Order online", "Follow us on Instagram", "www.highwaydhaba.in", "Call 98765 43210 for home delivery"]
    assert judge(MENU_LINES + footer, priced_items=8, digital=True).kind == MENU


def test_unsure_pictures_are_read_fully_before_refusing():
    # A few unclear words: not refused from the sample alone
    v = judge(["Welcome", "Sharma Da Dhaba", "Since 1990", "Pure veg"], total_lines=4)
    assert v.kind == menu_check.UNSURE
