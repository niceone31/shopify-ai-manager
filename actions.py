"""
Intent -> plan -> execute -> (undo).

plan()     looks up the real objects in Shopify and builds a preview:
           what will change, the current value ("before") and the new value
           ("after"), plus whether the user must confirm first.
execute()  performs the change with GraphQL mutations and returns links to see
           the result in Shopify admin / storefront, and an "undo" operation
           built from the "before" values.

Every operation is a plain dict ({"type": ...}) so it can be stored, logged
and replayed (that's how undo works).
"""
import difflib
import html
import json
import re

import requests

from shopify_client import ShopifyError

# Actions that need an explicit "Confirm" click before running.
NEEDS_CONFIRM = {"update_product_price", "delete_product", "hide_product", "update_homepage_heading",
                 "create_product"}  # create waits so the user can attach a product photo first

IMAGE_TYPES = {"image/png": ".png", "image/jpeg": ".jpg", "image/webp": ".webp", "image/gif": ".gif"}
MAX_IMAGE_BYTES = 10 * 1024 * 1024
MAX_IMAGES = 8  # per product, per request


class AmbiguousProductError(ShopifyError):
    """Several products match. Carries the candidates so the UI can ask the user to pick one."""

    def __init__(self, message, candidates):
        super().__init__(message)
        self.candidates = candidates

PRODUCT_FIELDS = """
  id title handle status descriptionHtml onlineStoreUrl createdAt
  featuredMedia { preview { image { url } } }
  seo { title description }
  variants(first: 100) { nodes { id title price sku } }
"""


class Planner:
    def __init__(self, client):
        self.c = client
        self._shop = None

    # ================================================================ lookups
    def shop(self):
        if self._shop is None:
            data = self.c.graphql("""{
              shop { id name myshopifyDomain currencyCode primaryDomain { url } }
            }""")
            self._shop = data["shop"]
        return self._shop

    def money(self, amount):
        if amount is None:
            return "—"
        cur = self.shop().get("currencyCode", "INR")
        symbol = {"INR": "₹", "USD": "$", "EUR": "€", "GBP": "£"}.get(cur, cur + " ")
        value = float(amount)
        return f"{symbol}{value:,.0f}" if value == int(value) else f"{symbol}{value:,.2f}"

    def find_product(self, target):
        if target.get("id"):  # the user picked one product from the chooser
            data = self.c.graphql(f"""query($id: ID!) {{ product(id: $id) {{ {PRODUCT_FIELDS} }} }}""",
                                  {"id": target["id"]})
            if not data.get("product"):
                raise ShopifyError("That product no longer exists. Send the prompt again.")
            return data["product"]

        if target.get("sku"):
            sku = target["sku"]
            data = self.c.graphql(
                f"""query($q: String!) {{ productVariants(first: 5, query: $q) {{
                      nodes {{ sku product {{ {PRODUCT_FIELDS} }} }} }} }}""",
                {"q": f'sku:"{sku}"'},
            )
            nodes = [n for n in data["productVariants"]["nodes"] if (n.get("sku") or "").lower() == sku.lower()]
            if not nodes:
                raise ShopifyError(f"No product has the SKU '{sku}'.")
            products = list({n["product"]["id"]: n["product"] for n in nodes}.values())
            if len(products) > 1:
                raise AmbiguousProductError(f"{len(products)} products share the SKU '{sku}'. Which one do you mean?",
                                            [self.candidate(p) for p in products])
            return products[0]

        title = target["title"]
        safe = title.replace('"', '\\"')
        data = self.c.graphql(
            f"""query($q: String!) {{ products(first: 10, query: $q) {{ nodes {{ {PRODUCT_FIELDS} }} }} }}""",
            {"q": f'title:"{safe}"'},
        )
        nodes = data["products"]["nodes"]
        exact = [n for n in nodes if n["title"].strip().lower() == title.strip().lower()]
        if len(exact) == 1:
            return exact[0]
        if len(exact) > 1:
            raise AmbiguousProductError(f"{len(exact)} products are called '{title}'. Which one do you mean?",
                                        [self.candidate(p) for p in exact])
        if len(nodes) == 1:
            return nodes[0]
        if len(nodes) > 1:  # no exact match but several close ones, e.g. "Immunity Booster" vs "... Kit"
            raise AmbiguousProductError(f"No product is called exactly '{title}', but these are close. Pick one:",
                                        [self.candidate(p) for p in nodes])
        # Nothing exact: suggest the closest titles in the store.
        all_titles = self._all_product_titles()
        close = difflib.get_close_matches(title, all_titles, n=3, cutoff=0.5)
        hint = f" Did you mean: {', '.join(repr(t) for t in close)}?" if close else ""
        raise ShopifyError(f"I couldn't find a product called '{title}'.{hint}")

    def candidate(self, prod):
        """Short summary of a product for the 'which one?' chooser."""
        variants = prod.get("variants", {}).get("nodes", [])
        prices = sorted({float(v["price"]) for v in variants})
        price = self.money(prices[0]) if len(prices) == 1 else (
            f"{self.money(prices[0])}–{self.money(prices[-1])}" if prices else "—")
        skus = [v["sku"] for v in variants if v.get("sku")]
        image = (((prod.get("featuredMedia") or {}).get("preview") or {}).get("image") or {}).get("url")
        return {"id": prod["id"], "title": prod["title"], "price": price,
                "sku": ", ".join(skus) or None, "status": prod.get("status", "").title(),
                "created": prod.get("createdAt") or "", "image": image,
                "admin": self.c.admin_url("products", prod["id"])}

    def _all_product_titles(self):
        data = self.c.graphql("{ products(first: 100) { nodes { title } } }")
        return [n["title"] for n in data["products"]["nodes"]]

    def find_page(self, name):
        data = self.c.graphql(
            """query { pages(first: 100) { nodes { id title handle body isPublished
                 seoDesc: metafield(namespace: "global", key: "description_tag") { value type } } } }"""
        )
        pages = data["pages"]["nodes"]
        for p in pages:
            if p["title"].strip().lower() == name.strip().lower() or p["handle"] == name.strip().lower():
                return p
        close = difflib.get_close_matches(name, [p["title"] for p in pages], n=3, cutoff=0.5)
        hint = f" Did you mean: {', '.join(repr(t) for t in close)}?" if close else ""
        raise ShopifyError(f"I couldn't find a page called '{name}'.{hint}")

    def shop_metafield(self, namespace, key):
        data = self.c.graphql(
            """query($ns: String!, $key: String!) { shop { id
                 metafield(namespace: $ns, key: $key) { value type } } }""",
            {"ns": namespace, "key": key},
        )
        return data["shop"]["id"], data["shop"]["metafield"]

    def main_theme_index(self):
        data = self.c.graphql("""{
          themes(first: 1, roles: [MAIN]) { nodes { id name
            files(filenames: ["templates/index.json"], first: 1) { nodes { filename
              body { ... on OnlineStoreThemeFileBodyText { content } } } } } }
        }""")
        themes = data["themes"]["nodes"]
        if not themes:
            raise ShopifyError("This store has no published theme.")
        theme = themes[0]
        files = theme["files"]["nodes"]
        if not files:
            raise ShopifyError(f"The theme '{theme['name']}' has no templates/index.json (homepage template).")
        return theme, files[0]["body"]["content"]

    # ================================================================== plan
    def plan(self, intent):
        a, t, p = intent["action"], intent["target"], intent["params"]
        handler = getattr(self, f"_plan_{a}")
        plan = handler(t, p)
        plan["action"] = a
        plan["requires_confirmation"] = a in NEEDS_CONFIRM
        plan.setdefault("warnings", [])
        return plan

    # ---- homepage
    def _plan_update_homepage_heading(self, t, p):
        # Once the store uses the metafield approach (theme writes need an exemption), stay on it.
        _, existing = self.shop_metafield("custom", "homepage_heading")
        if existing:
            return self._heading_metafield_plan(p["value"])
        theme, content = self.main_theme_index()
        header, data = split_theme_json(content)
        loc = find_heading(data)
        if not loc:
            return self._heading_metafield_plan(p["value"], "No heading setting was found in the homepage template.")
        path, old = loc
        new_raw = replace_heading_text(old, p["value"])
        set_path(data, path, new_raw)
        new_content = header + json.dumps(data, indent=2, ensure_ascii=False)
        return {
            "summary": f"Change the homepage heading in theme '{theme['name']}'",
            "changes": [{"field": "Homepage heading", "before": strip_tags(old), "after": p["value"]}],
            "op": {"type": "theme_file", "theme_id": theme["id"], "filename": "templates/index.json",
                   "content": new_content, "fallback_value": p["value"]},
            "undo": {"type": "theme_file", "theme_id": theme["id"], "filename": "templates/index.json",
                     "content": content},
            "links": {"Storefront": self.c.storefront_url("/"),
                      "Theme editor": f"https://admin.shopify.com/store/{self.c.store_handle}/themes/"
                                      f"{self.c.numeric_id(theme['id'])}/editor"},
            "detail": f"Section setting: {'.'.join(map(str, path))}",
        }

    def _heading_metafield_plan(self, value, reason=None):
        shop_id, mf = self.shop_metafield("custom", "homepage_heading")
        before = mf["value"] if mf else None
        return {
            "summary": "Update the homepage heading (shop metafield custom.homepage_heading)",
            "changes": [{"field": "Homepage heading", "before": before, "after": value}],
            "op": metafield_set_op(shop_id, "custom", "homepage_heading", value, "single_line_text_field"),
            "undo": metafield_restore_op(shop_id, "custom", "homepage_heading", mf),
            "links": {"Storefront": self.c.storefront_url("/")},
            "warnings": [reason + " Using the metafield fallback; see README to connect it in the theme editor."]
            if reason else [],
        }

    def _plan_update_homepage_seo_description(self, t, p):
        return self._homepage_seo(p["value"], "description_tag", "Homepage meta description")

    def _plan_update_homepage_seo_title(self, t, p):
        return self._homepage_seo(p["value"], "title_tag", "Homepage meta title")

    def _homepage_seo(self, value, key, label):
        shop_id, mf = self.shop_metafield("global", key)
        warnings = []
        if key == "description_tag" and len(value) > 160:
            warnings.append(f"Meta description is {len(value)} characters; Google usually shows about 155–160.")
        return {
            "summary": f"Change the {label.lower()}",
            "changes": [{"field": label, "before": mf["value"] if mf else None, "after": value}],
            "op": metafield_set_op(shop_id, "global", key, value, field_type(mf)),
            "undo": metafield_restore_op(shop_id, "global", key, mf),
            "links": {"Preferences": f"https://admin.shopify.com/store/{self.c.store_handle}/online_store/preferences"},
            "warnings": warnings,
        }

    # ---- products
    def _product_links(self, prod):
        links = {"Admin": self.c.admin_url("products", prod["id"])}
        links["Storefront"] = prod.get("onlineStoreUrl") or self.c.storefront_url(f"/products/{prod['handle']}")
        return links

    def _plan_update_product_title(self, t, p):
        prod = self.find_product(t)
        return {
            "summary": f"Rename product '{prod['title']}'",
            "changes": [{"field": "Title", "before": prod["title"], "after": p["value"]}],
            "op": {"type": "product_update", "product_id": prod["id"], "fields": {"title": p["value"]}},
            "undo": {"type": "product_update", "product_id": prod["id"], "fields": {"title": prod["title"]}},
            "links": self._product_links(prod),
        }

    def _plan_update_product_description(self, t, p):
        prod = self.find_product(t)
        new_html = text_to_html(p["value"])
        return {
            "summary": f"Update the description of '{prod['title']}'",
            "changes": [{"field": "Description", "before": strip_tags(prod["descriptionHtml"]), "after": p["value"]}],
            "op": {"type": "product_update", "product_id": prod["id"], "fields": {"descriptionHtml": new_html}},
            "undo": {"type": "product_update", "product_id": prod["id"],
                     "fields": {"descriptionHtml": prod["descriptionHtml"]}},
            "links": self._product_links(prod),
        }

    def _plan_update_product_seo_description(self, t, p):
        prod = self.find_product(t)
        seo = prod.get("seo") or {}
        return {
            "summary": f"Update the meta description of '{prod['title']}'",
            "changes": [{"field": "Meta description", "before": seo.get("description"), "after": p["value"]}],
            "op": {"type": "product_update", "product_id": prod["id"],
                   "fields": {"seo": {"description": p["value"]}}},
            "undo": {"type": "product_update", "product_id": prod["id"],
                     "fields": {"seo": {"description": seo.get("description") or ""}}},
            "links": self._product_links(prod),
        }

    def _plan_update_product_price(self, t, p):
        prod = self.find_product(t)
        variants = prod["variants"]["nodes"]
        if t.get("sku"):  # SKU points at one variant: change only that one
            variants = [v for v in variants if (v.get("sku") or "").lower() == t["sku"].lower()] or variants
        new = float(p["price"])
        changes, warnings = [], []
        for v in variants:
            old = float(v["price"])
            pct = ((new - old) / old * 100) if old else 0
            label = "Price" if len(variants) == 1 else f"Price ({v['title']})"
            changes.append({"field": label, "before": self.money(old),
                            "after": f"{self.money(new)}  ({pct:+.1f}%)" if old else self.money(new)})
            if old and abs(pct) >= 50:
                warnings.append(f"Large price change on '{v['title']}' ({pct:+.0f}%). Double-check before confirming.")
        if new == 0:
            warnings.append("The new price is 0: the product will be free.")
        return {
            "summary": f"Change the price of '{prod['title']}'"
                       + (f" ({len(variants)} variants)" if len(variants) > 1 else ""),
            "changes": changes,
            "op": {"type": "variant_prices", "product_id": prod["id"],
                   "variants": [{"id": v["id"], "price": p["price"]} for v in variants]},
            "undo": {"type": "variant_prices", "product_id": prod["id"],
                     "variants": [{"id": v["id"], "price": v["price"]} for v in variants]},
            "links": self._product_links(prod),
            "warnings": warnings,
        }

    def _plan_create_product(self, t, p):
        existing = self.c.graphql(
            "query($q: String!) { products(first: 5, query: $q) { nodes { title } } }",
            {"q": f'title:"{p["title"]}"'},
        )["products"]["nodes"]
        warnings = []
        if any(n["title"].lower() == p["title"].lower() for n in existing):
            warnings.append(f"A product called '{p['title']}' already exists; this will create a second one.")
        if "price" not in p:
            warnings.append("No price given; the product will be created at 0. Set it after with a price prompt.")
        status = p.get("status", "ACTIVE")
        changes = [{"field": "Title", "before": None, "after": p["title"]},
                   {"field": "Price", "before": None, "after": self.money(p.get("price", 0))},
                   {"field": "Status", "before": None, "after": status.title()}]
        if p.get("description"):
            changes.append({"field": "Description", "before": None, "after": p["description"]})
        return {
            "summary": f"Create a new product '{p['title']}'",
            "changes": changes,
            "accepts_image": True,
            "op": {"type": "product_create", "title": p["title"], "price": p.get("price"),
                   "descriptionHtml": text_to_html(p.get("description", "")), "status": status},
            "undo": None,  # filled in after creation (delete the new product)
            "links": {},
            "warnings": warnings,
        }

    def _status_plan(self, t, new_status, verb):
        prod = self.find_product(t)
        if prod["status"] == new_status:
            raise ShopifyError(f"'{prod['title']}' is already {new_status.lower()}. Nothing to change.")
        return {
            "summary": f"{verb} '{prod['title']}' on the storefront",
            "changes": [{"field": "Status", "before": prod["status"].title(), "after": new_status.title()}],
            "op": {"type": "product_update", "product_id": prod["id"], "fields": {"status": new_status},
                   "publish": new_status == "ACTIVE"},
            "undo": {"type": "product_update", "product_id": prod["id"], "fields": {"status": prod["status"]},
                     "publish": prod["status"] == "ACTIVE"},
            "links": self._product_links(prod),
        }

    def _plan_hide_product(self, t, p):
        return self._status_plan(t, "DRAFT", "Hide")

    def _plan_show_product(self, t, p):
        return self._status_plan(t, "ACTIVE", "Show")

    def _plan_delete_product(self, t, p):
        prod = self.find_product(t)
        return {
            "summary": f"Permanently delete '{prod['title']}'",
            "changes": [{"field": "Product", "before": prod["title"], "after": "(deleted)"}],
            "op": {"type": "product_delete", "product_id": prod["id"]},
            "undo": None,
            "links": {"Admin": self.c.admin_url("products", prod["id"])},
            "warnings": ["This cannot be undone. Tip: 'Hide the product …' keeps it but removes it from the store."],
        }

    # ---- pages
    def _plan_update_page_title(self, t, p):
        page = self.find_page(t["page"])
        return self._page_plan(page, "Title", page["title"], p["value"], {"title": p["value"]}, {"title": page["title"]})

    def _plan_update_page_body(self, t, p):
        page = self.find_page(t["page"])
        return self._page_plan(page, "Content", strip_tags(page["body"]), p["value"],
                               {"body": text_to_html(p["value"])}, {"body": page["body"]})

    def _page_plan(self, page, label, before, after, fields, undo_fields):
        return {
            "summary": f"Update the {label.lower()} of page '{page['title']}'",
            "changes": [{"field": label, "before": before, "after": after}],
            "op": {"type": "page_update", "page_id": page["id"], "fields": fields},
            "undo": {"type": "page_update", "page_id": page["id"], "fields": undo_fields},
            "links": {"Admin": self.c.admin_url("pages", page["id"]),
                      "Storefront": self.c.storefront_url(f"/pages/{page['handle']}")},
        }

    def _plan_update_page_seo_description(self, t, p):
        page = self.find_page(t["page"])
        mf = page.get("seoDesc")
        return {
            "summary": f"Update the meta description of page '{page['title']}'",
            "changes": [{"field": "Meta description", "before": mf["value"] if mf else None, "after": p["value"]}],
            "op": metafield_set_op(page["id"], "global", "description_tag", p["value"], field_type(mf)),
            "undo": metafield_restore_op(page["id"], "global", "description_tag", mf),
            "links": {"Admin": self.c.admin_url("pages", page["id"])},
        }

    # =============================================================== execute
    def execute(self, op):
        """Run one operation. Returns (message, extra_links, undo_op_or_None)."""
        kind = op["type"]

        if kind == "theme_file":
            try:
                self.c.mutate("""
                  mutation($themeId: ID!, $files: [OnlineStoreThemeFilesUpsertFileInput!]!) {
                    themeFilesUpsert(themeId: $themeId, files: $files) {
                      upsertedThemeFiles { filename } userErrors { field message } } }""",
                    {"themeId": op["theme_id"],
                     "files": [{"filename": op["filename"], "body": {"type": "TEXT", "value": op["content"]}}]},
                    "themeFilesUpsert")
                return "Homepage heading updated in the live theme.", {}, None
            except ShopifyError as exc:
                msg = str(exc).lower()
                if "fallback_value" not in op or not ("denied" in msg or "exemption" in msg):
                    raise
                # Shopify requires an exemption to write theme files. Fall back to the metafield approach.
                shop_id, mf = self.shop_metafield("custom", "homepage_heading")
                self.execute(metafield_set_op(shop_id, "custom", "homepage_heading",
                                              op["fallback_value"], "single_line_text_field"))
                return ("Theme file writes need a Shopify exemption, so the heading was saved to the shop "
                        "metafield custom.homepage_heading. Connect it once to the hero heading in the theme editor (README, step 5)."), \
                    {}, metafield_restore_op(shop_id, "custom", "homepage_heading", mf)

        if kind == "metafield_set":
            self.c.mutate("""
              mutation($m: [MetafieldsSetInput!]!) { metafieldsSet(metafields: $m) {
                metafields { id } userErrors { field message } } }""",
                {"m": [{"ownerId": op["owner_id"], "namespace": op["namespace"], "key": op["key"],
                        "type": op["field_type"], "value": op["value"]}]},
                "metafieldsSet")
            return "Saved.", {}, None

        if kind == "metafield_delete":
            self.c.mutate("""
              mutation($m: [MetafieldIdentifierInput!]!) { metafieldsDelete(metafields: $m) {
                deletedMetafields { key } userErrors { field message } } }""",
                {"m": [{"ownerId": op["owner_id"], "namespace": op["namespace"], "key": op["key"]}]},
                "metafieldsDelete")
            return "Removed.", {}, None

        if kind == "product_update":
            fields = dict(op["fields"], id=op["product_id"])
            self.c.mutate("""
              mutation($p: ProductUpdateInput!) { productUpdate(product: $p) {
                product { id } userErrors { field message } } }""", {"p": fields}, "productUpdate")
            note = ""
            if op.get("publish"):
                note = self._publish_online_store(op["product_id"])
            return "Product updated." + note, {}, None

        if kind == "variant_prices":
            self.c.mutate("""
              mutation($id: ID!, $v: [ProductVariantsBulkInput!]!) {
                productVariantsBulkUpdate(productId: $id, variants: $v) {
                  productVariants { id price } userErrors { field message } } }""",
                {"id": op["product_id"], "v": op["variants"]}, "productVariantsBulkUpdate")
            return "Price updated.", {}, None

        if kind == "product_create":
            # First image = cover (featured image); the rest become the product gallery, in order.
            images = op.get("images") or ([op["image"]] if op.get("image") else [])
            media = [{"originalSource": self.upload_image(img["data"], img["filename"], img["mime"]),
                      "mediaContentType": "IMAGE",
                      "alt": op["title"] if i == 0 else f"{op['title']} ({i + 1})"}
                     for i, img in enumerate(images[:MAX_IMAGES])]
            res = self.c.mutate("""
              mutation($p: ProductCreateInput!, $m: [CreateMediaInput!]) { productCreate(product: $p, media: $m) {
                product { id handle variants(first: 1) { nodes { id } } } userErrors { field message } } }""",
                {"p": {"title": op["title"], "descriptionHtml": op.get("descriptionHtml") or "",
                       "status": op.get("status", "ACTIVE")}, "m": media},
                "productCreate")
            prod = res["product"]
            if op.get("price"):
                self.c.mutate("""
                  mutation($id: ID!, $v: [ProductVariantsBulkInput!]!) {
                    productVariantsBulkUpdate(productId: $id, variants: $v) {
                      productVariants { id } userErrors { field message } } }""",
                    {"id": prod["id"], "v": [{"id": prod["variants"]["nodes"][0]["id"], "price": op["price"]}]},
                    "productVariantsBulkUpdate")
            note = self._publish_online_store(prod["id"]) if op.get("status", "ACTIVE") == "ACTIVE" else ""
            links = {"Admin": self.c.admin_url("products", prod["id"]),
                     "Storefront": self.c.storefront_url(f"/products/{prod['handle']}")}
            if media:
                note = (" Photo uploaded." if len(media) == 1 else
                        f" {len(media)} photos uploaded (first one is the cover).") + note
            return "Product created." + note, links, {"type": "product_delete", "product_id": prod["id"]}

        if kind == "product_delete":
            self.c.mutate("""
              mutation($i: ProductDeleteInput!) { productDelete(input: $i) {
                deletedProductId userErrors { field message } } }""",
                {"i": {"id": op["product_id"]}}, "productDelete")
            return "Product deleted.", {}, None

        if kind == "page_update":
            self.c.mutate("""
              mutation($id: ID!, $p: PageUpdateInput!) { pageUpdate(id: $id, page: $p) {
                page { id } userErrors { field message } } }""",
                {"id": op["page_id"], "p": op["fields"]}, "pageUpdate")
            return "Page updated.", {}, None

        raise ShopifyError(f"Unknown operation type: {kind}")

    def upload_image(self, data, filename, mime):
        """Upload image bytes to Shopify's staged storage; returns a URL usable as product media."""
        if mime not in IMAGE_TYPES:
            raise ShopifyError("Only PNG, JPG, WEBP or GIF images are supported.")
        if len(data) > MAX_IMAGE_BYTES:
            raise ShopifyError("The photo is larger than 10 MB. Please choose a smaller one.")
        res = self.c.mutate("""
          mutation($input: [StagedUploadInput!]!) { stagedUploadsCreate(input: $input) {
            stagedTargets { url resourceUrl parameters { name value } } userErrors { field message } } }""",
            {"input": [{"resource": "IMAGE", "filename": filename, "mimeType": mime,
                        "fileSize": str(len(data)), "httpMethod": "POST"}]},
            "stagedUploadsCreate")
        target = res["stagedTargets"][0]
        form = {prm["name"]: prm["value"] for prm in target["parameters"]}
        try:
            resp = requests.post(target["url"], data=form, files={"file": (filename, data, mime)}, timeout=60)
        except requests.RequestException as exc:
            raise ShopifyError(f"Photo upload failed (network): {exc.__class__.__name__}")
        if resp.status_code not in (200, 201, 204):
            raise ShopifyError(f"Photo upload failed ({resp.status_code}).")
        return target["resourceUrl"]

    def _publish_online_store(self, product_id):
        """Make sure the product is published to the Online Store sales channel."""
        try:
            pubs = self.c.graphql("{ publications(first: 20) { nodes { id name } } }")["publications"]["nodes"]
            online = next((p for p in pubs if p["name"].lower() == "online store"), None)
            if not online:
                return " (Online Store channel not found, so it was not published there.)"
            self.c.mutate("""
              mutation($id: ID!, $input: [PublicationInput!]!) { publishablePublish(id: $id, input: $input) {
                userErrors { field message } } }""",
                {"id": product_id, "input": [{"publicationId": online["id"]}]}, "publishablePublish")
            return " Published to the Online Store."
        except ShopifyError as exc:
            return f" (Could not publish to the Online Store: {exc}. Add the read/write_publications scopes.)"


# ======================================================== pure helpers
def metafield_set_op(owner_id, namespace, key, value, ftype):
    return {"type": "metafield_set", "owner_id": owner_id, "namespace": namespace,
            "key": key, "value": value, "field_type": ftype}


def metafield_restore_op(owner_id, namespace, key, mf):
    if mf and mf.get("value") is not None:
        return metafield_set_op(owner_id, namespace, key, mf["value"], field_type(mf))
    return {"type": "metafield_delete", "owner_id": owner_id, "namespace": namespace, "key": key}


def field_type(mf):
    t = (mf or {}).get("type")
    return t if t and t != "string" else "single_line_text_field"


def strip_tags(s):
    text = html.unescape(re.sub(r"<[^>]+>", " ", s or ""))
    return re.sub(r"\s+", " ", text).strip()


def text_to_html(text):
    if not text:
        return ""
    return "".join(f"<p>{html.escape(part.strip())}</p>" for part in text.split("\n") if part.strip())


def split_theme_json(content):
    """Shopify adds a /* auto-generated */ comment at the top of JSON templates. Keep it, parse the rest."""
    m = re.match(r"\s*/\*.*?\*/\s*", content, re.S)
    header = m.group(0) if m else ""
    try:
        return header, json.loads(content[len(header):])
    except json.JSONDecodeError as exc:
        raise ShopifyError(f"Couldn't read the homepage template JSON: {exc}")


HEADING_KEYS = ("heading", "title", "headline")


def find_heading(data):
    """Return (path, current_value) of the first heading setting on the homepage.

    Pass 1: a setting literally called heading/title/headline (Dawn, Sense, Craft...).
    Pass 2: a rich-text setting that contains an <h1>-<h3> (Horizon-style text blocks).
    """
    sections = data.get("sections", {})
    order = data.get("order") or list(sections)

    def walk(node, path):
        yield node, path
        blocks = node.get("blocks") or {}
        b_order = node.get("block_order") or list(blocks)
        for bid in b_order:
            if bid in blocks and not blocks[bid].get("disabled"):
                yield from walk(blocks[bid], path + ["blocks", bid])

    def is_hero(sid):
        return bool(re.search(r"hero|banner|slideshow|slide|image", sections[sid].get("type", ""), re.I))

    # Hero/banner sections first: that's where "the homepage heading" lives.
    ranked = [sid for sid in order if sid in sections and is_hero(sid)] + \
             [sid for sid in order if sid in sections and not is_hero(sid)]
    nodes = []
    for sid in ranked:
        sec = sections[sid]
        if not sec.get("disabled"):
            nodes.extend(walk(sec, ["sections", sid]))

    def usable(val):  # real text, not a Liquid placeholder such as {{ closest.collection.title }}
        return isinstance(val, str) and val.strip() and "{{" not in val and "{%" not in val

    for node, path in nodes:
        settings = node.get("settings") or {}
        for key in HEADING_KEYS:
            if usable(settings.get(key)):
                return path + ["settings", key], settings[key]
        for key, val in settings.items():
            if usable(val) and re.search(r"<h[1-3][^>]*>", val):
                return path + ["settings", key], val
    return None


def replace_heading_text(old, new):
    """Keep the HTML wrapper (e.g. <h1>…</h1>) if there is one, swap the text inside."""
    safe = html.escape(new, quote=False)
    m = re.match(r"^(\s*<(h[1-6]|p)[^>]*>)(.*?)(</\2>)(.*)$", old, re.S)
    if m:
        return m.group(1) + safe + m.group(4) + m.group(5)
    return safe


def set_path(data, path, value):
    node = data
    for key in path[:-1]:
        node = node[key]
    node[path[-1]] = value
