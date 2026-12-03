# Store Copilot: Shopify Store Management in Plain English

A small web app that lets a store owner type instructions like
*"Set the price of 'Herbal Face Wash' to ₹349"* and applies them to a real Shopify store
through the **Shopify GraphQL Admin API**. Every change is real and persisted, so it shows up in the Shopify admin and on the storefront.

**Features**
- **Plain-English prompts.** A rule engine handles all six example prompts from the brief, plus about ten more phrasings. An optional AI parser (Gemini or Claude) handles free-form wording.
- **Preview before writing.** Each prompt is first looked up in the live store, and the UI shows a **Before → After** table built from real data.
- **Confirmation step** for major changes: price changes, hiding or deleting a product, and edits to the homepage heading (live theme).
- **One-click Undo** for every change, using the saved "before" values.
- **Guardrails:** warns on price changes of ±50% or more, a price of 0, duplicate product names, and meta descriptions longer than 160 characters. Suggests close matches for typos ("Did you mean 'Herbal Face Wash'?").
- **Deep links** to the changed object in the Shopify admin and on the storefront, for quick checks during the demo.
- **Activity log**, kept in the side panel and in `activity_log.jsonl` for auditing.
- **Voice input** (🎙 button, Chrome/Edge).
- **Robust API layer:** retries on rate limits (THROTTLED/429) with back-off, clear messages for 401/403/404, and surfaces `userErrors` from mutations.
- **21 automated tests**, including an end-to-end plan → execute → undo flow against a fake Shopify.

---

## 1. Create a Shopify development store

1. Sign up or log in at **https://dev.shopify.com** (Dev Dashboard).
2. Go to **Stores → Create store** and create a *development store*. It's free and has no time limit.
3. Open the store admin once so the default theme gets published.

> If your point of contact gives you a store and an Admin API token, skip to step 3 and use **Option B**.

## 2. Get API credentials (Dev Dashboard app)

Since January 2026, new custom apps are created in the **Dev Dashboard**. Instead of copying a token from the admin, you exchange the app's **Client ID and secret** for a token. The app does this automatically using the client credentials grant, and refreshes the token about every 24 hours.

1. In the Dev Dashboard, go to **Apps → Create app**, give it a name (e.g. *Store Copilot*), and create it.
2. Create a **version** and choose these **Admin API access scopes**:
   ```
   read_products, write_products,
   read_online_store_pages, write_online_store_pages,
   read_themes, write_themes,
   read_publications, write_publications
   ```
3. **Release** the version, then **Install** the app on your development store.
   The app and the store must belong to the same organization.
4. From the app's **Settings**, copy the **Client ID** and **Client secret**.

## 3. Configure and run

```bash
git clone <this repo> && cd shopify-ai-manager
python -m venv .venv
# Windows: .venv\Scripts\activate     macOS/Linux: source .venv/bin/activate
pip install -r requirements.txt

cp .env.example .env        # Windows: copy .env.example .env
```

Edit `.env`:

```ini
SHOPIFY_STORE=your-dev-store.myshopify.com
SHOPIFY_CLIENT_ID=...        # Option A: Dev Dashboard app
SHOPIFY_CLIENT_SECRET=...
# SHOPIFY_ACCESS_TOKEN=shpat_...   # Option B: a token you were given
```

Load the demo products and page that the example prompts refer to, then start the app:

```bash
python seed_demo.py        # Herbal Face Wash, Green Tea (SKU-1234), Old Collection Tee, About Us page
python app.py              # → http://localhost:5000
```

The pill in the top-right corner should turn green and show your store name.

**Optional: AI parser for free-form prompts.** Set `LLM_PROVIDER=gemini` and `GEMINI_API_KEY=...`
(free key at https://aistudio.google.com), or `LLM_PROVIDER=anthropic` and `ANTHROPIC_API_KEY=...`.
Without a key, the rule engine handles the supported phrasings and politely rejects anything else.

## 4. Demo script (covers at least 5 prompts)

Click the example chips or type these prompts. After each one, click the **Admin ↗** or **Storefront ↗** link to show the change in Shopify.

| # | Prompt | What to show in Shopify |
|---|--------|-------------------------|
| 1 | `Update the product title of SKU-1234 to 'Organic Green Tea — 100g'` | Products list shows the new title |
| 2 | `Set the price of 'Herbal Face Wash' to ₹349` | Confirmation card (₹299 → ₹349, +16.7%), then the product price in the admin |
| 3 | `Add a new product called 'Immunity Booster Kit' with price ₹999 and description 'Vitamin C, Zinc and Giloy in one daily kit'` | New product in the admin and on the storefront |
| 4 | `Hide the product 'Old Collection Tee' from the storefront` | Status changes to Draft, and the storefront URL returns 404 |
| 5 | `Change the meta description of the homepage to 'Ayurvedic wellness for modern India.'` | Online Store → Preferences |
| 6 | `Change the homepage heading to 'Summer Sale — Up to 50% Off'` | Storefront hero heading |
| 7 | `Change the title of the 'About Us' page to 'Our Story'` | Online Store → Pages |
| + | Click **↶ Undo** on the price change | Price goes back to ₹299 |
| + | `Set the price of 'Herbal Facewash' to 100` (typo) | "Did you mean 'Herbal Face Wash'?" |
| + | `make my store look nicer` | A clear "I didn't understand" message |

## 5. Homepage heading: how it works, plus a fallback

The homepage heading is a **theme setting** stored in `templates/index.json`. The app:
1. Reads the live (MAIN) theme's `templates/index.json` with the `themes` query.
2. Finds the first heading on the page. It checks settings named `heading`, `title` or `headline`, which covers Dawn and similar themes. Failing that, it looks for a rich-text setting containing `<h1>`–`<h3>`, which covers Horizon-style text blocks.
3. Writes the updated file back with `themeFilesUpsert`.

Shopify requires an **exemption** for apps that write theme files. If the store refuses the write, the app automatically saves the heading to the **shop metafield `custom.homepage_heading`** instead. To make that metafield appear on the storefront, do this one-time setup:

1. Admin → **Settings → Custom data → Shop → Add definition**: name *Homepage heading*, namespace and key `custom.homepage_heading`, type *Single line text*.
2. **Online Store → Themes → Customize** → select the hero/banner heading → click the **Connect dynamic source** icon → choose **Homepage heading**. Save.

After that, every heading prompt updates the storefront through the metafield.

## 6. Run the tests

```bash
python -m pytest -q
```

## Project structure

```
app.py              Flask routes (status, plan, execute, cancel, history, undo)
parser.py           Prompt → intent (regex rules + optional LLM), schema validation
actions.py          Intent → preview plan; executes GraphQL mutations; builds undo operations
shopify_client.py   Auth (token or client credentials), GraphQL calls, retries and error mapping
static/index.html   Single-page UI (no build step)
seed_demo.py        Creates demo products and a page
tests/              Parser tests and end-to-end tests against a fake Shopify
WRITEUP.md          Approach, endpoints used, limitations
```

## Troubleshooting

| Message | Fix |
|---|---|
| `Shopify refused the client credentials` | Check the ID and secret, make sure the app version is released and installed on this store, and that the app and store are in the same organization |
| `Access denied … scope` | Add the missing scope to a new app version, release it, and reinstall the app |
| `Endpoint not found (404)` | Check `SHOPIFY_STORE`, and try `SHOPIFY_API_VERSION=2026-07` |
| Created product not visible on the storefront | Add the `read_publications` and `write_publications` scopes so the app can publish it to the Online Store |
