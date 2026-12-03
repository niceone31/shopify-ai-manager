"""
Creates the demo data the example prompts refer to, so a fresh dev store is
ready for the demo in one command:   python seed_demo.py

Safe to run twice: anything that already exists is skipped.
"""
from dotenv import load_dotenv

load_dotenv()

from actions import Planner  # noqa: E402
from shopify_client import ShopifyClient, ShopifyError  # noqa: E402

PRODUCTS = [
    {"title": "Herbal Face Wash", "price": "299.00", "sku": "HFW-150",
     "description": "<p>Neem and tulsi face wash for daily use. 150 ml.</p>"},
    {"title": "Green Tea", "price": "249.00", "sku": "SKU-1234",
     "description": "<p>Whole-leaf green tea.</p>"},
    {"title": "Old Collection Tee", "price": "499.00", "sku": "OCT-M",
     "description": "<p>Cotton tee from last season's collection.</p>"},
]
PAGES = [{"title": "About Us", "body": "<p>We make everyday Ayurvedic wellness simple.</p>"}]


def main():
    c = ShopifyClient()
    pl = Planner(c)
    print(f"Seeding {c.store} …")

    for p in PRODUCTS:
        found = c.graphql("query($q:String!){ products(first:5, query:$q){ nodes { title } } }",
                          {"q": f'title:"{p["title"]}"'})["products"]["nodes"]
        if any(n["title"] == p["title"] for n in found):
            print(f"  = product '{p['title']}' already exists")
            continue
        res = c.mutate("""mutation($p: ProductCreateInput!) { productCreate(product: $p) {
              product { id variants(first:1){ nodes { id } } } userErrors { field message } } }""",
                       {"p": {"title": p["title"], "descriptionHtml": p["description"], "status": "ACTIVE"}},
                       "productCreate")
        prod = res["product"]
        c.mutate("""mutation($id: ID!, $v: [ProductVariantsBulkInput!]!) {
              productVariantsBulkUpdate(productId: $id, variants: $v) { userErrors { field message } } }""",
                 {"id": prod["id"], "v": [{"id": prod["variants"]["nodes"][0]["id"], "price": p["price"],
                                           "inventoryItem": {"sku": p["sku"]}}]},
                 "productVariantsBulkUpdate")
        note = pl._publish_online_store(prod["id"])
        print(f"  + product '{p['title']}' ({p['sku']}, {p['price']}).{note}")

    for pg in PAGES:
        try:
            pl.find_page(pg["title"])
            print(f"  = page '{pg['title']}' already exists")
            continue
        except ShopifyError:
            pass
        c.mutate("""mutation($p: PageCreateInput!) { pageCreate(page: $p) {
              page { id } userErrors { field message } } }""",
                 {"p": {"title": pg["title"], "body": pg["body"], "isPublished": True}}, "pageCreate")
        print(f"  + page '{pg['title']}'")
    print("Done.")


if __name__ == "__main__":
    try:
        main()
    except ShopifyError as exc:
        print(f"Error: {exc}")
        raise SystemExit(1)
