import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from parser import ParseError, parse  # noqa: E402

CASES = [
    ("Change the homepage heading to 'Summer Sale — Up to 50% Off'",
     "update_homepage_heading", {}, {"value": "Summer Sale — Up to 50% Off"}),
    ("Update the product title of SKU-1234 to 'Organic Green Tea — 100g'",
     "update_product_title", {"sku": "SKU-1234"}, {"value": "Organic Green Tea — 100g"}),
    ("Set the price of 'Herbal Face Wash' to ₹349",
     "update_product_price", {"title": "Herbal Face Wash"}, {"price": "349.00"}),
    ("Add a new product called 'Immunity Booster Kit' with price ₹999 and description 'Vitamin C, Zinc and Giloy in one kit'",
     "create_product", {}, {"title": "Immunity Booster Kit", "price": "999.00",
                            "description": "Vitamin C, Zinc and Giloy in one kit"}),
    ("Hide the product 'Old Collection Tee' from the storefront",
     "hide_product", {"title": "Old Collection Tee"}, {}),
    ("Change the meta description of the homepage to 'Ayurvedic wellness, delivered.'",
     "update_homepage_seo_description", {}, {"value": "Ayurvedic wellness, delivered."}),
    # extras
    ("Set the price of SKU GT-100 to Rs 1,299", "update_product_price", {"sku": "GT-100"}, {"price": "1299.00"}),
    ("Show the product 'Old Collection Tee'", "show_product", {"title": "Old Collection Tee"}, {}),
    ("Delete the product 'Immunity Booster Kit'", "delete_product", {"title": "Immunity Booster Kit"}, {}),
    ("Change the title of the 'About Us' page to 'Our Story'",
     "update_page_title", {"page": "About Us"}, {"value": "Our Story"}),
    ("Update the description of 'Herbal Face Wash' to 'Neem and tulsi face wash for oily skin'",
     "update_product_description", {"title": "Herbal Face Wash"}, {"value": "Neem and tulsi face wash for oily skin"}),
    ("Set the homepage SEO title to 'Jaadu Diet | Ayurvedic Wellness'",
     "update_homepage_seo_title", {}, {"value": "Jaadu Diet | Ayurvedic Wellness"}),
]


@pytest.mark.parametrize("prompt,action,target,params", CASES)
def test_parse(prompt, action, target, params, monkeypatch):
    monkeypatch.delenv("LLM_PROVIDER", raising=False)
    if action is None:
        with pytest.raises(ParseError):
            parse(prompt)
        return
    intent = parse(prompt)
    assert intent["action"] == action
    assert intent["target"] == target
    for k, v in params.items():
        assert intent["params"][k] == v


def test_unclear_prompt(monkeypatch):
    monkeypatch.delenv("LLM_PROVIDER", raising=False)
    with pytest.raises(ParseError):
        parse("make my store look nicer")


def test_empty_prompt():
    with pytest.raises(ParseError):
        parse("   ")
