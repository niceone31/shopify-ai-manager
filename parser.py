"""
Prompt -> structured intent.

Two layers:
  1. Rule-based parser (regex). Free, instant, deterministic, works offline.
     Covers every example prompt in the brief plus a few more.
  2. Optional LLM fallback (Gemini or Claude) for phrasing the rules don't catch.
     The LLM is forced to return the SAME JSON schema, which is then validated,
     so the model can never call the Shopify API directly.

Intent schema:
  {"action": <one of ACTIONS>, "target": {...}, "params": {...}, "parser": "rules"|"llm"}
"""
import json
import os
import re

import requests

ACTIONS = {
    "update_homepage_heading":        {"params": ["value"]},
    "update_homepage_seo_description": {"params": ["value"]},
    "update_homepage_seo_title":      {"params": ["value"]},
    "update_product_title":           {"target": True, "params": ["value"]},
    "update_product_price":           {"target": True, "params": ["price"]},
    "update_product_description":     {"target": True, "params": ["value"]},
    "update_product_seo_description": {"target": True, "params": ["value"]},
    "create_product":                 {"params": ["title"]},
    "hide_product":                   {"target": True},
    "show_product":                   {"target": True},
    "delete_product":                 {"target": True},
    "update_page_title":              {"page": True, "params": ["value"]},
    "update_page_body":               {"page": True, "params": ["value"]},
    "update_page_seo_description":    {"page": True, "params": ["value"]},
}

QUOTES = "\"'“”‘’`"
PRICE = r"(?:₹|rs\.?|inr|\$)?\s*(?P<price>\d[\d,]*(?:\.\d{1,2})?)\s*(?:₹|rs\.?|inr|rupees)?"
END = r"\s*[.!]?\s*$"


class ParseError(Exception):
    pass


def clean(text):
    """Strip surrounding whitespace and one layer of quotes of any style."""
    text = (text or "").strip()
    if len(text) >= 2 and text[0] in QUOTES and text[-1] in QUOTES:
        text = text[1:-1]
    return text.strip()


def money(text):
    value = float(text.replace(",", ""))
    if value < 0:
        raise ParseError("Price can't be negative.")
    return f"{value:.2f}"


def product_target(raw, prompt):
    """A product reference is either a SKU or a product title."""
    raw = clean(raw)
    raw = re.sub(r"^(?:the\s+)?(?:product\s+)?", "", raw, flags=re.I)
    m = re.match(r"^(?:with\s+)?sku(?:\s*[:#]\s*|\s+)(?P<sku>\S+)$", raw, re.I)
    if m:
        return {"sku": clean(m.group("sku"))}
    # Bare token that looks like a SKU (e.g. SKU-1234, GT-100G) when the user said "sku".
    if re.fullmatch(r"[A-Za-z0-9][\w\-]*\d[\w\-]*", raw) and "sku" in prompt.lower():
        return {"sku": raw}
    return {"title": clean(raw)}


V = r"(?P<value>.+?)"        # final value, runs to end of prompt
N = r"(?P<name>.+?)"         # a product/page name in the middle
PAGE_REF = r"(?:(?:the\s+)?page\s+(?P<name>.+?)|(?:the\s+)?(?P<name2>.+?)\s+page)"

# Order matters: more specific rules first.
RULES = [
    # ---- homepage
    (rf"(?:meta|seo)\s+description\s+(?:of|for|on)\s+(?:the\s+)?home\s*page\s+(?:to|as)\s+{V}{END}",
     "update_homepage_seo_description"),
    (rf"home\s*page(?:'s)?\s+(?:meta|seo)\s+description\s+(?:to|as)\s+{V}{END}",
     "update_homepage_seo_description"),
    (rf"(?:meta|seo|page)\s+title\s+(?:of|for)\s+(?:the\s+)?home\s*page\s+(?:to|as)\s+{V}{END}",
     "update_homepage_seo_title"),
    (rf"home\s*page(?:'s)?\s+(?:meta|seo)\s+title\s+(?:to|as)\s+{V}{END}",
     "update_homepage_seo_title"),
    (rf"home\s*page(?:'s)?\s+(?:main\s+|hero\s+|banner\s+)?(?:heading|headline|title)\s+(?:text\s+)?(?:to|as)\s+{V}{END}",
     "update_homepage_heading"),
    (rf"(?:heading|headline)\s+(?:of|on)\s+(?:the\s+)?home\s*page\s+(?:to|as)\s+{V}{END}",
     "update_homepage_heading"),

    # ---- pages (must come before product rules: they all contain "page")
    (rf"(?:meta|seo)\s+description\s+(?:of|for)\s+{PAGE_REF}\s+(?:to|as)\s+{V}{END}", "update_page_seo_description"),
    (rf"(?:content|body|text)\s+of\s+{PAGE_REF}\s+(?:to|as|with)\s+{V}{END}", "update_page_body"),
    (rf"title\s+of\s+{PAGE_REF}\s+(?:to|as)\s+{V}{END}", "update_page_title"),
    (rf"rename\s+{PAGE_REF}\s+(?:to|as)\s+{V}{END}", "update_page_title"),

    # ---- products
    (rf"(?:meta|seo)\s+description\s+(?:of|for)\s+(?:the\s+)?(?:product\s+)?{N}\s+(?:to|as)\s+{V}{END}",
     "update_product_seo_description"),
    (rf"description\s+of\s+(?:the\s+)?(?:product\s+)?{N}\s+(?:to|as)\s+{V}{END}", "update_product_description"),
    (rf"(?:product\s+)?(?:title|name)\s+of\s+{N}\s+(?:to|as)\s+{V}{END}", "update_product_title"),
    (rf"rename\s+(?:the\s+)?(?:product\s+)?{N}\s+(?:to|as)\s+{V}{END}", "update_product_title"),
    (rf"price\s+(?:of|for)\s+{N}\s+(?:to|at|as)\s+{PRICE}{END}", "update_product_price"),
    (rf"(?:hide|unpublish|archive)\s+(?:the\s+)?(?:product\s+)?{N}(?:\s+from\s+(?:the\s+)?(?:storefront|store|online\s+store|site|website))?{END}",
     "hide_product"),
    (rf"(?:unhide|show|publish|activate|make\s+visible)\s+(?:the\s+)?(?:product\s+)?{N}(?:\s+(?:on|in)\s+(?:the\s+)?(?:storefront|store|online\s+store|site))?{END}",
     "show_product"),
    (rf"(?:delete|remove)\s+(?:the\s+)?(?:product\s+)?{N}(?:\s+from\s+(?:the\s+)?(?:store|shop))?{END}", "delete_product"),
]

CREATE_RE = re.compile(
    r"(?:add|create)\s+(?:a\s+)?(?:new\s+)?product\s+(?:called|named|titled)?\s*(?P<title>.+?)"
    r"(?=\s+(?:with|at|for|priced|costing)\b|,|$)", re.I)
CREATE_PRICE_RE = re.compile(r"(?:price(?:d)?|cost(?:ing)?|at|for)\s+(?:of\s+)?(?:at\s+)?" + PRICE, re.I)
CREATE_DESC_RE = re.compile(r"description\s+(?:of\s+|as\s+)?(?P<desc>.+?)\s*$", re.I)


def parse_rules(prompt):
    text = re.sub(r"\s+", " ", prompt.strip())

    m = CREATE_RE.search(text)
    if m and re.match(r"\s*(?:please\s+)?(?:add|create)\b", text, re.I):
        intent = {"action": "create_product", "target": {}, "params": {"title": clean(m.group("title"))}}
        pm = CREATE_PRICE_RE.search(text[m.end():])
        if pm:
            intent["params"]["price"] = money(pm.group("price"))
        dm = CREATE_DESC_RE.search(text)
        if dm:
            intent["params"]["description"] = clean(dm.group("desc"))
        if re.search(r"\b(?:as\s+)?(?:a\s+)?draft\b|\bhidden\b", text, re.I):
            intent["params"]["status"] = "DRAFT"
        return intent

    for pattern, action in RULES:
        m = re.search(pattern, text, re.I)
        if not m:
            continue
        g = m.groupdict()
        intent = {"action": action, "target": {}, "params": {}}
        if action.startswith("update_page"):
            intent["target"] = {"page": clean(g.get("name") or g.get("name2"))}
        elif "name" in g and g["name"] is not None:
            intent["target"] = product_target(g["name"], text)
        if g.get("value") is not None:
            intent["params"]["value"] = clean(g["value"])
        if g.get("price") is not None:
            intent["params"]["price"] = money(g["price"])
        return intent
    return None


# ------------------------------------------------------------------- LLM
LLM_SYSTEM = """You convert a Shopify store-owner's instruction into JSON. Reply with JSON only.
Schema: {"action": string, "target": object, "params": object}
Allowed actions and fields:
- update_homepage_heading            params.value
- update_homepage_seo_description    params.value
- update_homepage_seo_title          params.value
- update_product_title               target.sku or target.title, params.value
- update_product_price               target.sku or target.title, params.price (number, no currency)
- update_product_description         target.sku or target.title, params.value
- update_product_seo_description     target.sku or target.title, params.value
- create_product                     params.title, params.price (optional), params.description (optional), params.status ("ACTIVE"|"DRAFT", optional)
- hide_product / show_product / delete_product   target.sku or target.title
- update_page_title / update_page_body / update_page_seo_description   target.page, params.value
If the instruction is not one of these, reply {"action": "unknown", "reason": "<short reason>"}.
Copy names and text exactly as the user wrote them."""


class LLMError(Exception):
    pass


def check_llm_response(resp, name):
    """Turn HTTP errors into short, safe messages (no URLs, no keys)."""
    if resp.status_code == 200:
        return
    try:
        detail = (resp.json().get("error") or {}).get("message", "")
    except ValueError:
        detail = ""
    hints = {400: "bad request: check the model name and API key in .env",
             401: "the API key was rejected", 403: "the API key was rejected or lacks access",
             404: "model not found: check the model name in .env",
             429: "rate limit or free quota reached; wait a minute and retry"}
    msg = hints.get(resp.status_code, f"HTTP {resp.status_code}")
    raise LLMError(f"{name} {msg}" + (f" ({detail[:120]})" if detail else ""))


def _call_llm(prompt):
    provider = os.getenv("LLM_PROVIDER", "").lower()
    if provider == "gemini" and os.getenv("GEMINI_API_KEY"):
        model = os.getenv("GEMINI_MODEL", "gemini-2.5-flash")
        resp = requests.post(
            f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
            # key goes in a header, never in the URL (URLs end up in logs and error messages)
            headers={"x-goog-api-key": os.getenv("GEMINI_API_KEY")},
            json={
                "systemInstruction": {"parts": [{"text": LLM_SYSTEM}]},
                "contents": [{"role": "user", "parts": [{"text": prompt}]}],
                "generationConfig": {"temperature": 0, "responseMimeType": "application/json"},
            },
            timeout=30,
        )
        check_llm_response(resp, "Gemini")
        return resp.json()["candidates"][0]["content"]["parts"][0]["text"]
    if provider == "anthropic" and os.getenv("ANTHROPIC_API_KEY"):
        resp = requests.post(
            "https://api.anthropic.com/v1/messages",
            headers={
                "x-api-key": os.getenv("ANTHROPIC_API_KEY"),
                "anthropic-version": "2023-06-01",
                "content-type": "application/json",
            },
            json={
                "model": os.getenv("ANTHROPIC_MODEL", "claude-haiku-5-5"),
                "max_tokens": 400,
                "system": LLM_SYSTEM,
                "messages": [{"role": "user", "content": prompt}],
            },
            timeout=30,
        )
        check_llm_response(resp, "Claude")
        return resp.json()["content"][0]["text"]
    return None


def validate(intent):
    """Never trust model output: check it against the schema."""
    if not isinstance(intent, dict):
        raise ParseError("The parser returned something unexpected.")
    action = intent.get("action")
    if action == "unknown" or action not in ACTIONS:
        raise ParseError(intent.get("reason") or "I couldn't understand that instruction.")
    spec = ACTIONS[action]
    intent.setdefault("target", {})
    intent.setdefault("params", {})
    t, p = intent["target"], intent["params"]
    if spec.get("target") and not (t.get("sku") or t.get("title")):
        raise ParseError("Which product? Mention its name in quotes or its SKU.")
    if spec.get("page") and not t.get("page"):
        raise ParseError("Which page? Mention the page name, e.g. 'About Us'.")
    for key in spec.get("params", []):
        if p.get(key) in (None, ""):
            raise ParseError(f"I understood the action but the new {key} is missing.")
    if "price" in p and p["price"] not in (None, ""):
        p["price"] = money(str(p["price"]))
    return intent


def parse(prompt):
    if not prompt or not prompt.strip():
        raise ParseError("Type an instruction first.")
    intent = parse_rules(prompt)
    if intent:
        intent["parser"] = "rules"
        return validate(intent)
    try:
        raw = _call_llm(prompt)
    except LLMError as exc:
        raise ParseError(f"I couldn't match that to a known command, and the AI parser failed: {exc}.")
    except requests.RequestException:
        raise ParseError("I couldn't match that to a known command, and the AI parser couldn't be reached "
                         "(network error). Check your internet connection.")
    except (KeyError, IndexError, ValueError):
        raise ParseError("The AI parser returned an unexpected response. Please rephrase.")
    if raw is None:
        raise ParseError(
            "I didn't understand that. Try something like \"Set the price of 'Herbal Face Wash' to ₹349\" "
            "(or set an LLM key in .env to allow free-form phrasing)."
        )
    raw = raw.strip().removeprefix("```json").removeprefix("```").removesuffix("```").strip()
    try:
        intent = json.loads(raw)
    except json.JSONDecodeError:
        raise ParseError("The AI parser returned invalid JSON. Please rephrase.")
    intent["parser"] = "llm"
    return validate(intent)
