# Write-up: Shopify Store Management via Natural Language

## Architecture

```
Browser UI ──prompt──▶ /api/plan ──▶ parser.py ──intent──▶ actions.Planner.plan()
                                                            │ reads live data from Shopify
                         preview (before → after) ◀─────────┘
Browser UI ──confirm──▶ /api/execute ──▶ Planner.execute(op) ──GraphQL mutation──▶ Shopify
                                         └─ stores an undo op built from the "before" values
```

The main design decision is to **separate understanding from acting**:

1. **Parse** the prompt into a small, validated JSON *intent*. The intent says what to do but does not include any API calls.
2. **Plan**: resolve names and SKUs to real Shopify IDs, read the current values, and show a preview.
3. **Execute** only a pre-built, typed operation. Major changes need a click first.

Because of this split, neither the parser nor an LLM can call the API directly or invent an endpoint. The worst a parsing mistake can do is produce a wrong preview, which the user sees before anything is written.

## Research: technology choices

| Choice | Alternatives considered | Why this one |
|---|---|---|
| **Shopify GraphQL Admin API** (version 2026-10) | REST Admin API | Shopify now calls REST *legacy*. New product features (variants bulk update, `productCreate` with the `product:` input, theme file management) are GraphQL-only, and one GraphQL call can fetch a product with its variants and SEO together. |
| **Client credentials grant**, plus support for a static token | Legacy custom-app token from the admin | Since 1 January 2026, new custom apps are created in the Dev Dashboard and tokens are requested programmatically. A static `shpat_` token is still supported in case the point of contact provides one. |
| **Python + Flask** | Node/Express, Django, FastAPI | Small, readable, and has no build step. The app only needs about six JSON routes, so a full framework would be overkill. |
| **Plain HTML/CSS/JS frontend** | React or Next.js | One file and no build tooling, so a reviewer can run it in two commands. |
| **`requests` directly** instead of a Shopify SDK | `ShopifyAPI` Python library | Full control over retries, rate-limit handling and error messages, and the GraphQL calls stay visible in the code for review. |
| **Rules first, LLM as optional fallback** | LLM only | The common commands work free, offline and deterministically. The LLM covers unusual phrasing, and its output is validated so it can't trigger arbitrary API calls. |
| **Gemini or Claude for the fallback** | OpenAI | Gemini has a free tier, which suits a demo. Both are called over plain HTTPS, so switching provider is a one-line `.env` change. |
| **pytest with a fake Shopify** | Testing only against a live store | The tests run in under a second with no credentials, and they cover the full plan → execute → undo flow. |

Sources: Shopify developer docs on the GraphQL Admin API (`themeFilesUpsert`, `productUpdate`, `productVariantsBulkUpdate`) and on the client credentials grant for Dev Dashboard apps, plus the Shopify community announcement about legacy custom apps ending on 1 January 2026.

## How prompts are parsed

**Layer 1: rule engine (`parser.py`).** This is an ordered list of regular expressions, one or more per action. Rules are ordered from most to least specific, so for example *"meta description of the homepage"* is matched before the generic *"description of X"* rule. The rule engine:
- accepts any quote style (`'…'`, `"…"`, `‘…’`, `“…”`) or no quotes at all;
- recognises a product either by SKU (`SKU-1234`, `sku GT-100`) or by title;
- normalises prices (`₹1,299`, `Rs 349`, `999` all become `"1299.00"` and so on).

It is free, instant, deterministic and works offline, and it covers every prompt in the brief.

**Layer 2: optional LLM fallback.** When no rule matches and `LLM_PROVIDER` is set, the prompt goes to Gemini or Claude. A system prompt limits the model to the same JSON schema and lets it reply `"unknown"` when the request isn't supported. The output is **validated** (`validate()`): the action must be on the allow-list, required fields must be present, and prices must be numeric. Anything that fails validation becomes a friendly error.

The rules-first approach means the common commands cost nothing and never hallucinate, while unusual phrasing still works when an LLM key is configured.

## Shopify API endpoints used

All calls go to the **GraphQL Admin API** (`/admin/api/2026-10/graphql.json`). Shopify now treats REST as legacy, and new product features are GraphQL-only.

| Feature | Read | Write |
|---|---|---|
| Connection check | `shop` | — |
| Find product by title / SKU | `products(query: "title:…")`, `productVariants(query: "sku:…")` | — |
| Rename product, update description, update product SEO | product fields | `productUpdate(product: {title / descriptionHtml / seo})` |
| Change price | `variants { price }` | `productVariantsBulkUpdate` |
| Create product | duplicate check via `products` | `stagedUploadsCreate` + upload for each photo (up to 8, first = cover), `productCreate` with ordered `media`, `productVariantsBulkUpdate` (price), `publishablePublish` (Online Store) |
| Pick one of several matches | `product(id:)` for the product the user chose | — |
| Hide / show product | `status` | `productUpdate(status: DRAFT / ACTIVE)` |
| Delete product | — | `productDelete` |
| Homepage heading | `themes(roles: MAIN) { files("templates/index.json") }` | `themeFilesUpsert` (fallback: `metafieldsSet` on `custom.homepage_heading`) |
| Homepage meta title / description | `shop.metafield(global.title_tag / description_tag)` | `metafieldsSet` (undo: `metafieldsDelete`) |
| Page title / content / meta description | `pages` | `pageUpdate`, `metafieldsSet` |
| Auth | — | `POST /admin/oauth/access_token` (client credentials grant) |

## Error handling

- **Prompt problems:** an unclear request, a missing value, or an unknown product or page. Unknown names get close-match suggestions using `difflib`.
- **Ambiguous products:** when several products share a name or SKU, the app never guesses. It returns the candidates (photo, price, SKU, status, date added) and the user picks one. The follow-up request targets that product by its ID.
- **Photo uploads:** the app checks the type (PNG/JPG/WEBP/GIF), the size (max 10 MB each) and the count (max 8) in the browser and again on the server, before anything is uploaded or created.
- **API problems:** 401 (bad token), 403 / ACCESS_DENIED (missing scope), 404 (wrong store or API version), 429 / THROTTLED (retried with exponential back-off), network errors (retried), and mutation `userErrors` (shown field by field).
- **Stale previews:** a preview expires after 15 minutes and can only be executed once, so a double-click cannot apply a change twice.

## Limitations

- **Homepage heading needs a Shopify exemption.** Editing theme files (`themeFilesUpsert`) is restricted to apps with an exemption from Shopify. Without it, the app saves the heading to a shop metafield and tells the user. On the Horizon theme, the editor does not offer shop metafields as a dynamic source, so the storefront heading does not change. I tested this and documented it rather than hiding it. Possible fixes: request the exemption, or store the heading in a metaobject (which Horizon does accept as a dynamic source). The heading detection itself (hero first, Liquid placeholders skipped) is covered by tests.
- **Homepage SEO** is written to the `global.title_tag` / `global.description_tag` shop metafields, which is where Online Store → Preferences stores these values.
- **One action per prompt.** "Rename X and set its price" needs two prompts. Multi-step plans would be a natural next step with the LLM layer.
- **Price changes apply to every variant** when a product is referenced by title, and the preview lists each variant. Referencing a SKU changes only that variant.
- **History is per server session.** The on-disk `activity_log.jsonl` keeps the full audit trail, but undo needs the in-memory session. A database would fix this.
- **No user auth on the web UI.** It binds to `127.0.0.1` and is intended as a local admin tool.

## Ethics and compliance

- **Official APIs only.** The app uses only Shopify's documented Admin API. It does no scraping and doesn't automate the admin UI, in line with Shopify's API Terms.
- **Least privilege.** The app asks only for the scopes it uses (products, pages, themes, publications). It has no access to customers, orders or payments.
- **Respecting rate limits.** On a THROTTLED or 429 response the app backs off and retries, instead of hammering the API.
- **Respecting Shopify's theme policy.** Theme file writes require an exemption from Shopify. If the store refuses the write, the app does not try to get around this. It switches to a supported method (a shop metafield) and tells the user.
- **Secrets.** Credentials live only in `.env`, which is git-ignored and never sent to the browser or the LLM.
- **Data sent to an LLM.** Only the prompt text goes to the LLM, never store data or credentials. The LLM is off by default, and the rule engine runs fully locally.
- **Human in control.** The app previews every change, asks for confirmation before price changes, hiding, deletion and theme edits, offers Undo, and keeps an audit log (`activity_log.jsonl`). This matters because prices and product visibility directly affect real customers.
- **Testing on test stores.** Development and the demo use a development store, never a live merchant store.

## Possible next steps

Multi-action prompts, bulk operations ("increase all face-care prices by 10%"), inventory and discount codes, a Slack or WhatsApp front end that reuses the same plan → confirm → execute core, and role-based access.
