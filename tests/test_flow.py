"""End-to-end test of plan -> execute -> undo against an in-memory fake Shopify."""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("SHOPIFY_STORE", "demo-store")
os.environ.setdefault("SHOPIFY_ACCESS_TOKEN", "test")

import actions  # noqa: E402
from actions import Planner, find_heading, replace_heading_text, split_theme_json  # noqa: E402
from parser import parse  # noqa: E402
from shopify_client import ShopifyClient, ShopifyError  # noqa: E402

INDEX = '/* auto-generated */\n' + json.dumps({
    "sections": {"hero": {"type": "image-banner", "settings": {"x": 1},
                          "blocks": {"h": {"type": "heading", "settings": {"heading": "Welcome"}}},
                          "block_order": ["h"]}},
    "order": ["hero"]})


class FakeShopify(ShopifyClient):
    def __init__(self):
        super().__init__()
        self.products = {"gid://shopify/Product/1": {
            "id": "gid://shopify/Product/1", "title": "Herbal Face Wash", "handle": "herbal-face-wash",
            "status": "ACTIVE", "descriptionHtml": "<p>Old</p>", "onlineStoreUrl": None,
            "seo": {"title": None, "description": None},
            "variants": {"nodes": [{"id": "gid://shopify/ProductVariant/11", "title": "Default", "price": "299.00",
                                    "sku": "SKU-1234"}]}}}
        self.index = INDEX
        self.metafields = {}
        self.calls = []

    def graphql(self, query, variables=None, max_retries=0):
        v = variables or {}
        self.calls.append(query)
        if "shop {" in query and "metafield" in query:
            mf = self.metafields.get((v["ns"], v["key"]))
            return {"shop": {"id": "gid://shopify/Shop/1", "metafield": mf}}
        if "shop {" in query:
            return {"shop": {"id": "gid://shopify/Shop/1", "name": "Demo", "myshopifyDomain": "demo-store.myshopify.com",
                             "currencyCode": "INR", "primaryDomain": {"url": ""}}}
        if "productVariants(first" in query:
            sku = v["q"].split('"')[1]
            return {"productVariants": {"nodes": [
                {"sku": var["sku"], "product": p} for p in self.products.values()
                for var in p["variants"]["nodes"] if var["sku"] == sku]}}
        if "products(first" in query:
            title = v.get("q", 'title:""').split('"')[1] if v else ""
            return {"products": {"nodes": [p for p in self.products.values()
                                            if not title or p["title"].lower() == title.lower()]}}
        if "themes(first" in query:
            return {"themes": {"nodes": [{"id": "gid://shopify/OnlineStoreTheme/9", "name": "Dawn",
                                          "files": {"nodes": [{"filename": "templates/index.json",
                                                               "body": {"content": self.index}}]}}]}}
        if "productUpdate" in query:
            p = self.products[v["p"]["id"]]
            for k, val in v["p"].items():
                if k != "id":
                    p[k] = val
            return {"productUpdate": {"product": {"id": p["id"]}, "userErrors": []}}
        if "productVariantsBulkUpdate" in query:
            for var in v["v"]:
                for p in self.products.values():
                    for node in p["variants"]["nodes"]:
                        if node["id"] == var["id"]:
                            node["price"] = var["price"]
            return {"productVariantsBulkUpdate": {"productVariants": [], "userErrors": []}}
        if "themeFilesUpsert" in query:
            self.index = v["files"][0]["body"]["value"]
            return {"themeFilesUpsert": {"upsertedThemeFiles": [], "userErrors": []}}
        if "metafieldsSet" in query:
            m = v["m"][0]
            self.metafields[(m["namespace"], m["key"])] = {"value": m["value"], "type": m["type"]}
            return {"metafieldsSet": {"metafields": [], "userErrors": []}}
        if "metafieldsDelete" in query:
            m = v["m"][0]
            self.metafields.pop((m["namespace"], m["key"]), None)
            return {"metafieldsDelete": {"deletedMetafields": [], "userErrors": []}}
        raise AssertionError("unexpected query: " + query[:80])


def run(pl, prompt):
    plan = pl.plan(parse(prompt))
    _, _, created_undo = pl.execute(plan["op"])
    return plan, created_undo or plan["undo"]


def test_price_change_and_undo():
    fake = FakeShopify()
    pl = Planner(fake)
    plan, undo = run(pl, "Set the price of 'Herbal Face Wash' to ₹349")
    assert plan["requires_confirmation"]
    assert plan["changes"][0]["before"] == "₹299"
    assert fake.products["gid://shopify/Product/1"]["variants"]["nodes"][0]["price"] == "349.00"
    pl.execute(undo)
    assert fake.products["gid://shopify/Product/1"]["variants"]["nodes"][0]["price"] == "299.00"


def test_title_by_sku():
    fake = FakeShopify()
    pl = Planner(fake)
    run(pl, "Update the product title of SKU-1234 to 'Organic Green Tea — 100g'")
    assert fake.products["gid://shopify/Product/1"]["title"] == "Organic Green Tea — 100g"


def test_hide_then_undo():
    fake = FakeShopify()
    pl = Planner(fake)
    _, undo = run(pl, "Hide the product 'Herbal Face Wash' from the storefront")
    assert fake.products["gid://shopify/Product/1"]["status"] == "DRAFT"
    undo["publish"] = False  # skip publications call in the fake
    pl.execute(undo)
    assert fake.products["gid://shopify/Product/1"]["status"] == "ACTIVE"


def test_homepage_heading_theme_and_undo():
    fake = FakeShopify()
    pl = Planner(fake)
    _, undo = run(pl, "Change the homepage heading to 'Summer Sale — Up to 50% Off'")
    assert "Summer Sale — Up to 50% Off" in fake.index
    assert fake.index.startswith("/* auto-generated */")
    pl.execute(undo)
    assert fake.index == INDEX


def test_homepage_meta_description_and_undo_deletes():
    fake = FakeShopify()
    pl = Planner(fake)
    _, undo = run(pl, "Change the meta description of the homepage to 'Ayurvedic wellness.'")
    assert fake.metafields[("global", "description_tag")]["value"] == "Ayurvedic wellness."
    pl.execute(undo)
    assert ("global", "description_tag") not in fake.metafields


def test_unknown_product_suggests():
    pl = Planner(FakeShopify())
    try:
        pl.plan(parse("Set the price of 'Herbal Facewash' to 100"))
    except ShopifyError as exc:
        assert "Did you mean" in str(exc)
    else:
        raise AssertionError("expected an error")


def test_heading_helpers_horizon_style():
    data = {"sections": {"s": {"settings": {}, "blocks": {"t": {"type": "text",
            "settings": {"text": "<h2>Old heading</h2>"}}}}}, "order": ["s"]}
    path, old = find_heading(data)
    assert path[-1] == "text"
    assert replace_heading_text(old, "New & improved") == "<h2>New &amp; improved</h2>"
    header, parsed = split_theme_json("/* c */\n{\"a\": 1}")
    assert header.startswith("/* c */") and parsed == {"a": 1}
