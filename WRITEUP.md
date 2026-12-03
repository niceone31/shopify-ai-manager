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
| Create product | duplicate check via `products` | `productCreate` + `productVariantsBulkUpdate` (price) + `publishablePublish` (Online Store) |
| Hide / show product | `status` | `productUpdate(status: DRAFT / ACTIVE)` |
| Delete product | — | `productDelete` |
| Homepage heading | `themes(roles: MAIN) { files("templates/index.json") }` | `themeFilesUpsert` (fallback: `metafieldsSet` on `custom.homepage_heading`) |
| Homepage meta title / description | `shop.metafield(global.title_tag / description_tag)` | `metafieldsSet` (undo: `metafieldsDelete`) |
| Page title / content / meta description | `pages` | `pageUpdate`, `metafieldsSet` |
| Auth | — | `POST /admin/oauth/access_token` (client credentials grant) |

## Error handling

- **Prompt problems:** an unclear request, a missing value, or an unknown product or page. Unknown names get close-match suggestions using `difflib`.
- **API problems:** 401 (bad token), 403 / ACCESS_DENIED (missing scope), 404 (wrong store or API version), 429 / THROTTLED (retried with exponential back-off), network errors (retried), and mutation `userErrors` (shown field by field).
- **Stale previews:** a preview expires after 15 minutes and can only be executed once, so a double-click cannot apply a change twice.

## Limitations

- **Theme writes need a Shopify exemption** (`themeFilesUpsert`). The app falls back to a shop metafield, which needs a one-time *dynamic source* connection in the theme editor (see README §5). Heading detection picks the *first* heading on the homepage, and that works for Dawn-family and Horizon-style themes. A heavily customised theme may need the setting path configured.
- **Homepage SEO** is written to the `global.title_tag` / `global.description_tag` shop metafields, which is where Online Store → Preferences stores these values.
- **One action per prompt.** "Rename X and set its price" needs two prompts. Multi-step plans would be a natural next step with the LLM layer.
- **Price changes apply to every variant** when a product is referenced by title, and the preview lists each variant. Referencing a SKU changes only that variant.
- **History is per server session.** The on-disk `activity_log.jsonl` keeps the full audit trail, but undo needs the in-memory session. A database would fix this.
- **No user auth on the web UI.** It binds to `127.0.0.1` and is intended as a local admin tool.

## Ethics and compliance

The app uses only official Admin API endpoints with the narrowest scopes it needs, keeps secrets in `.env` (git-ignored), asks for confirmation before price changes and deletions, and keeps an audit log of every change.

## Possible next steps

Multi-action prompts, bulk operations ("increase all face-care prices by 10%"), inventory and discount codes, a Slack or WhatsApp front end that reuses the same plan → confirm → execute core, and role-based access.
