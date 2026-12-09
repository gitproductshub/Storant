"""Sensible categories for scanned menu items (app/services/menu_categories.py)."""
import pytest

from app.services.menu_categories import assign_categories, guess_category


@pytest.mark.parametrize(
    "name, category",
    [
        ("Tomato Soup", "Soups"),
        ("Sweet Corn Soup", "Soups"),  # a soup, not a sweet
        ("Hot & Sour Soup", "Soups"),
        ("Tomato Shorba", "Soups"),
        ("Paneer Tikka", "Starters"),
        ("Hara Bhara Kabab", "Starters"),
        ("Palak Pakora", "Starters"),  # palak, but a pakora
        ("Chicken 65", "Starters"),
        ("Paneer Tikka Masala", "Main Course"),  # tikka, but a curry
        ("Kadai Paneer", "Main Course"),
        ("Shahi Paneer", "Main Course"),
        ("Dal Makhani", "Main Course"),
        ("Dal Fry", "Main Course"),  # not a fried starter
        ("Mix Veg", "Main Course"),
        ("Bhindi Masala", "Main Course"),
        ("Butter Chicken", "Main Course"),
        ("Butter Naan", "Breads"),
        ("Butter Chapati", "Breads"),
        ("Tandoori Roti", "Breads"),
        ("Aloo Paratha", "Breads"),
        ("Jeera Rice", "Rice & Biryani"),
        ("Chicken Biryani", "Rice & Biryani"),
        ("Veg Fried Rice", "Chinese"),
        ("Hakka Noodles", "Chinese"),
        ("Masala Dosa", "South Indian"),
        ("Chole Bhature", "Snacks & Chaat"),
        ("Pav Bhaji", "Snacks & Chaat"),
        ("Margherita Pizza", "Pizza, Burgers & Sandwiches"),
        ("Garlic Bread", "Pizza, Burgers & Sandwiches"),
        ("Boondi Raita", "Salads & Raita"),
        ("Masala Papad", "Salads & Raita"),
        ("Veg Thali", "Thali & Combos"),
        ("Gulab Jamun", "Desserts"),
        ("Masala Chai", "Beverages"),
        ("Sweet Lassi", "Beverages"),
        ("Cold Coffee", "Beverages"),
        ("Mineral Water", "Beverages"),
        ("Settings", None),
        ("Rajesh Sharma", None),
    ],
)
def test_dish_names_give_the_usual_section(name, category):
    assert guess_category(name) == category


def _item(name, category=None, price=100.0):
    return {"name": name, "price": price, "category": category, "variants": [], "confidence": 0.9, "is_veg": None}


def _sections(items):
    out = {}
    for item in items:
        out.setdefault(item["category"], []).append(item["name"])
    return out


def test_a_menu_without_headings_is_grouped_by_dish_names():
    items = assign_categories([
        _item("Tomato Soup"), _item("Butter Naan"), _item("Dal Makhani"), _item("Tandoori Roti"),
        _item("Kadai Paneer"), _item("Manchow Soup"), _item("Butter Chapati"), _item("Mix Veg"),
    ])
    assert _sections(items) == {
        "Soups": ["Tomato Soup", "Manchow Soup"],
        "Breads": ["Butter Naan", "Tandoori Roti", "Butter Chapati"],
        "Main Course": ["Dal Makhani", "Kadai Paneer", "Mix Veg"],
    }
    # Listed section by section, in the order the sections first appear
    assert [i["category"] for i in items] == ["Soups"] * 2 + ["Breads"] * 3 + ["Main Course"] * 3


def test_the_menus_own_headings_are_kept():
    items = assign_categories([
        _item("Paneer Tikka", "Tandoor Se"), _item("Tandoori Roti", "Tandoor Se"), _item("Chicken Tikka", "Tandoor Se"),
        _item("Hot & Sour Soup", "Starters"), _item("Chilli Paneer", "Starters"),
        _item("Kaju Curry", "Chef's Specials"), _item("Paneer Lababdar", "Chef's Specials"),
    ])
    assert _sections(items) == {
        "Tandoor Se": ["Paneer Tikka", "Tandoori Roti", "Chicken Tikka"],
        "Starters": ["Hot & Sour Soup", "Chilli Paneer"],
        "Chef's Specials": ["Kaju Curry", "Paneer Lababdar"],
    }


def test_a_restaurant_name_taken_as_the_only_heading_is_replaced():
    name = "Sharma Da Dhaba"
    items = assign_categories([
        _item("Tomato Soup", name), _item("Dal Makhani", name), _item("Kadai Paneer", name), _item("Butter Naan", name),
        _item("Tandoori Roti", name), _item("Jeera Rice", name), _item("Gulab Jamun", name), _item("Masala Chai", name),
    ])
    assert _sections(items) == {
        "Soups": ["Tomato Soup"], "Main Course": ["Dal Makhani", "Kadai Paneer"], "Breads": ["Butter Naan", "Tandoori Roti"],
        "Rice & Biryani": ["Jeera Rice"], "Desserts": ["Gulab Jamun"], "Beverages": ["Masala Chai"],
    }


def test_a_restaurant_name_over_breads_and_rice_is_replaced():
    """A two-column menu: the name at the top is read as the heading of the right column (breads, rice)."""
    items = assign_categories([
        _item("Tomato Soup"), _item("Paneer Tikka"), _item("Dal Makhani"),
        _item("Tandoori Roti", "Highway Dhaba"), _item("Butter Naan", "Highway Dhaba"),
        _item("Lachha Paratha", "Highway Dhaba"), _item("Jeera Rice", "Highway Dhaba"), _item("Veg Biryani", "Highway Dhaba"),
    ])
    sections = _sections(items)
    assert "Highway Dhaba" not in sections
    assert sections["Breads"] == ["Tandoori Roti", "Butter Naan", "Lachha Paratha"]
    assert sections["Rice & Biryani"] == ["Jeera Rice", "Veg Biryani"]


def test_a_dish_read_as_a_heading_gives_its_own_kind():
    """"Masala Chai ₹30" lost its price and became the heading over the other drinks."""
    items = assign_categories([
        _item("Dal Makhani", "Main Course"), _item("Sweet Lassi", "Masala Chai"), _item("Cold Coffee", "Masala Chai"),
    ])
    assert _sections(items) == {"Main Course": ["Dal Makhani"], "Beverages": ["Sweet Lassi", "Cold Coffee"]}


def test_a_section_of_one_kind_in_the_menus_words_is_kept():
    items = assign_categories([
        _item("Kaju Curry", "Ghar Ka Khana"), _item("Dal Tadka", "Ghar Ka Khana"), _item("Aloo Gobi", "Ghar Ka Khana"),
        _item("Butter Naan", "Ghar Ka Khana"),
    ])
    assert {i["category"] for i in items} == {"Ghar Ka Khana"}


def test_dishes_after_a_missed_heading_get_their_own_section():
    """The "BREADS" heading wasn't read: the naans and rotis after the curries are breads, not main course."""
    items = assign_categories([
        _item("Dal Makhani", "Main Course"), _item("Kadai Paneer", "Main Course"), _item("Malai Kofta", "Main Course"),
        _item("Butter Naan", "Main Course"), _item("Missi", "Main Course"), _item("Butter Chapati", "Main Course"),
    ])
    assert _sections(items) == {
        "Main Course": ["Dal Makhani", "Kadai Paneer", "Malai Kofta"],
        "Breads": ["Butter Naan", "Missi", "Butter Chapati"],
    }


def test_one_odd_dish_in_a_section_stays_where_the_menu_put_it():
    items = assign_categories([
        _item("Dal Makhani", "Main Course"), _item("Kadai Paneer", "Main Course"), _item("Butter Naan", "Main Course"),
    ])
    assert {i["category"] for i in items} == {"Main Course"}


def test_an_unknown_dish_between_two_of_a_kind_joins_them():
    items = assign_categories([_item("Dal Makhani"), _item("Chef Ka Jadoo"), _item("Mix Veg")])
    assert {i["category"] for i in items} == {"Main Course"}
    items = assign_categories([_item("Dal Makhani"), _item("House Special")])
    assert [i["category"] for i in items] == ["Main Course", None]
