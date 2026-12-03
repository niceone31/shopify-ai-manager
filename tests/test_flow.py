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
        if "product(id: $id)" in query:
            return {"product": self.products.get(v["id"])}
        if "stagedUploadsCreate" in query:
            return {"stagedUploadsCreate": {"stagedTargets": [{"url": "https://upload.test", "resourceUrl":
                    "https://cdn.test/photo.png", "parameters": [{"name": "key", "value": "x"}]}], "userErrors": []}}
        if "productCreate" in query:
            pid = f"gid://shopify/Product/{len(self.products) + 100}"
            self.created_media = v.get("m")
            self.products[pid] = {"id": pid, "title": v["p"]["title"], "handle": "new", "status": v["p"]["status"],
                                  "descriptionHtml": "", "onlineStoreUrl": None, "seo": {}, "createdAt": "2026-12-03T15:59:00Z",
                                  "variants": {"nodes": [{"id": pid + "-v", "title": "Default", "price": "0.00", "sku": None}]}}
            return {"productCreate": {"product": {"id": pid, "handle": "new",
                                                  "variants": {"nodes": [{"id": pid + "-v"}]}}, "userErrors": []}}
        if "publications" in query:
            return {"publications": {"nodes": []}}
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


def test_heading_skips_liquid_and_prefers_hero():
    data = {"sections": {
        "grid": {"type": "product-list", "settings": {"title": "{{ closest.collection.title }}"}},
        "hero": {"type": "hero", "settings": {},
                 "blocks": {"t": {"type": "text", "settings": {"text": "<h1>Browse our latest products</h1>"}}}}},
        "order": ["grid", "hero"]}
    path, old = find_heading(data)
    assert old == "<h1>Browse our latest products</h1>"


def test_heading_uses_metafield_once_in_use():
    fake = FakeShopify()
    fake.metafields[("custom", "homepage_heading")] = {"value": "Old sale", "type": "single_line_text_field"}
    pl = Planner(fake)
    plan, undo = run(pl, "Change the homepage heading to 'Summer Sale'")
    assert plan["changes"][0]["before"] == "Old sale"
    assert fake.metafields[("custom", "homepage_heading")]["value"] == "Summer Sale"
    assert fake.index == INDEX  # theme untouched
    pl.execute(undo)
    assert fake.metafields[("custom", "homepage_heading")]["value"] == "Old sale"


def add_duplicate(fake, title="Immunity Booster Kit"):
    for n, price in ((2, "999.00"), (3, "1099.00")):
        pid = f"gid://shopify/Product/{n}"
        fake.products[pid] = {"id": pid, "title": title, "handle": f"kit-{n}", "status": "ACTIVE",
                              "descriptionHtml": "", "onlineStoreUrl": None, "seo": {}, "createdAt": f"2026-12-03T10:2{n}:00Z",
                              "variants": {"nodes": [{"id": f"{pid}-v", "title": "Default", "price": price, "sku": None}]}}


def test_same_name_offers_choice_then_uses_picked_product():
    fake = FakeShopify()
    add_duplicate(fake)
    pl = Planner(fake)
    try:
        pl.plan(parse("Set the price of 'Immunity Booster Kit' to ₹899"))
        raise AssertionError("expected a choice")
    except actions.AmbiguousProductError as exc:
        assert len(exc.candidates) == 2
        assert {c["price"] for c in exc.candidates} == {"₹999", "₹1,099"}
    intent = parse("Set the price of 'Immunity Booster Kit' to ₹899")
    intent["target"] = {"id": "gid://shopify/Product/3"}
    plan = pl.plan(intent)
    pl.execute(plan["op"])
    assert fake.products["gid://shopify/Product/3"]["variants"]["nodes"][0]["price"] == "899.00"
    assert fake.products["gid://shopify/Product/2"]["variants"]["nodes"][0]["price"] == "999.00"


def test_create_with_photo(monkeypatch):
    fake = FakeShopify()
    pl = Planner(fake)

    class Ok:
        status_code = 204
    monkeypatch.setattr(actions.requests, "post", lambda *a, **k: Ok())
    plan = pl.plan(parse("Add a new product called 'Immunity Booster Kit' with price ₹999"))
    assert plan["requires_confirmation"] and plan["accepts_image"]
    op = dict(plan["op"], image={"data": b"\x89PNG...", "filename": "kit.png", "mime": "image/png"})
    msg, _, undo = pl.execute(op)
    assert "Photo uploaded" in msg
    assert fake.created_media[0]["originalSource"] == "https://cdn.test/photo.png"
    assert undo["type"] == "product_delete"


def test_photo_rejects_wrong_type():
    pl = Planner(FakeShopify())
    try:
        pl.upload_image(b"x", "a.pdf", "application/pdf")
        raise AssertionError("expected an error")
    except ShopifyError as exc:
        assert "PNG" in str(exc)


def test_routes_chooser_and_photo_upload(monkeypatch):
    import io
    import app as webapp
    fake = FakeShopify()
    add_duplicate(fake)
    monkeypatch.setattr(webapp, "_planner", Planner(fake))
    client = webapp.app.test_client()

    r = client.post("/api/plan", json={"prompt": "Set the price of 'Immunity Booster Kit' to 899"}).get_json()
    assert r["choose"] and len(r["candidates"]) == 2
    r = client.post("/api/plan", json={"prompt": "Set the price of 'Immunity Booster Kit' to 899",
                                       "product_id": r["candidates"][0]["id"]}).get_json()
    assert r["ok"] and r["plan"]["requires_confirmation"]

    class Ok:
        status_code = 204
    monkeypatch.setattr(actions.requests, "post", lambda *a, **k: Ok())
    r = client.post("/api/plan", json={"prompt": "Add a new product called 'Glow Kit' with price 499"}).get_json()
    res = client.post("/api/execute", data={"plan_id": r["plan_id"],
                                            "image": (io.BytesIO(b"\x89PNGdata"), "glow.png", "image/png")},
                      content_type="multipart/form-data").get_json()
    assert res["ok"] and res["entry"]["photos"] == 1
    assert "Photo uploaded" in res["entry"]["message"]

    # several photos: order is kept, first one is the cover
    uploaded = []

    def fake_post(url, data=None, files=None, timeout=None):
        uploaded.append(files["file"][0])
        return Ok()
    monkeypatch.setattr(actions.requests, "post", fake_post)
    r = client.post("/api/plan", json={"prompt": "Add a new product called 'Multi Kit' with price 599"}).get_json()
    res = client.post("/api/execute", data={"plan_id": r["plan_id"], "images": [
        (io.BytesIO(b"\x89PNGa"), "cover.png", "image/png"),
        (io.BytesIO(b"\xff\xd8b"), "benefits.jpg", "image/jpeg"),
        (io.BytesIO(b"\x89PNGc"), "ingredients.png", "image/png")]},
        content_type="multipart/form-data").get_json()
    assert res["ok"] and res["entry"]["photos"] == 3
    assert uploaded == ["cover.png", "benefits.jpg", "ingredients.png"]
    assert [m["alt"] for m in fake.created_media] == ["Multi Kit", "Multi Kit (2)", "Multi Kit (3)"]
    assert "3 photos uploaded" in res["entry"]["message"]

    # more than 8 photos is refused before anything is created
    r = client.post("/api/plan", json={"prompt": "Add a new product called 'Too Many'"}).get_json()
    res = client.post("/api/execute", data={"plan_id": r["plan_id"], "images": [
        (io.BytesIO(b"\x89PNG"), f"p{i}.png", "image/png") for i in range(9)]},
        content_type="multipart/form-data").get_json()
    assert not res["ok"] and "up to 8" in res["error"]

    r = client.post("/api/plan", json={"prompt": "Add a new product called 'Bad Kit'"}).get_json()
    res = client.post("/api/execute", data={"plan_id": r["plan_id"],
                                            "image": (io.BytesIO(b"%PDF"), "x.pdf", "application/pdf")},
                      content_type="multipart/form-data").get_json()
    assert not res["ok"] and "PNG" in res["error"]
