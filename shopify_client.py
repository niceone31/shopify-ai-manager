"""
Thin, defensive wrapper around the Shopify GraphQL Admin API.

Auth supports both ways of getting a token:
  1. SHOPIFY_ACCESS_TOKEN            -> an existing Admin API token (shpat_...)
  2. SHOPIFY_CLIENT_ID + SECRET      -> Dev Dashboard app, token fetched with the
                                        client credentials grant and refreshed
                                        automatically before it expires (~24h).

Handles: HTTP errors, GraphQL top-level errors, mutation userErrors,
rate limiting (THROTTLED / HTTP 429) with exponential back-off, network errors.
"""
import os
import time

import requests


class ShopifyError(Exception):
    """Any error we want to show to the user in plain words."""


class ShopifyClient:
    def __init__(self, store=None, api_version=None, access_token=None,
                 client_id=None, client_secret=None, timeout=30):
        store = (store or os.getenv("SHOPIFY_STORE", "")).strip()
        store = store.replace("https://", "").replace("http://", "").strip("/")
        if store and "." not in store:
            store = f"{store}.myshopify.com"
        if not store:
            raise ShopifyError("SHOPIFY_STORE is not set (e.g. my-dev-store.myshopify.com).")

        self.store = store
        self.store_handle = store.split(".")[0]
        self.api_version = api_version or os.getenv("SHOPIFY_API_VERSION", "2026-10")
        self.timeout = timeout
        self._static_token = access_token or os.getenv("SHOPIFY_ACCESS_TOKEN") or None
        self._client_id = client_id or os.getenv("SHOPIFY_CLIENT_ID") or None
        self._client_secret = client_secret or os.getenv("SHOPIFY_CLIENT_SECRET") or None
        self._token = None
        self._token_expiry = 0.0

        if not self._static_token and not (self._client_id and self._client_secret):
            raise ShopifyError(
                "No credentials. Set SHOPIFY_ACCESS_TOKEN, or SHOPIFY_CLIENT_ID and "
                "SHOPIFY_CLIENT_SECRET (Dev Dashboard app)."
            )

    # ------------------------------------------------------------------ auth
    @property
    def endpoint(self):
        return f"https://{self.store}/admin/api/{self.api_version}/graphql.json"

    def _get_token(self):
        if self._static_token:
            return self._static_token
        # Refresh 5 minutes before expiry.
        if self._token and time.time() < self._token_expiry - 300:
            return self._token
        try:
            resp = requests.post(
                f"https://{self.store}/admin/oauth/access_token",
                data={
                    "grant_type": "client_credentials",
                    "client_id": self._client_id,
                    "client_secret": self._client_secret,
                },
                timeout=self.timeout,
            )
        except requests.RequestException as exc:
            raise ShopifyError(f"Could not reach Shopify to get an access token: {exc}") from exc
        if resp.status_code != 200:
            raise ShopifyError(
                f"Shopify refused the client credentials ({resp.status_code}): {resp.text[:300]}. "
                "Check the client ID/secret and that the app is installed on this store "
                "and both belong to the same organization."
            )
        body = resp.json()
        self._token = body["access_token"]
        self._token_expiry = time.time() + int(body.get("expires_in", 86399))
        return self._token

    # --------------------------------------------------------------- graphql
    def graphql(self, query, variables=None, max_retries=4):
        payload = {"query": query, "variables": variables or {}}
        delay = 1.0
        for attempt in range(max_retries + 1):
            try:
                resp = requests.post(
                    self.endpoint,
                    json=payload,
                    headers={
                        "X-Shopify-Access-Token": self._get_token(),
                        "Content-Type": "application/json",
                    },
                    timeout=self.timeout,
                )
            except requests.RequestException as exc:
                if attempt < max_retries:
                    time.sleep(delay)
                    delay *= 2
                    continue
                raise ShopifyError(f"Network error talking to Shopify: {exc}") from exc

            if resp.status_code == 429 or resp.status_code >= 500:
                if attempt < max_retries:
                    time.sleep(float(resp.headers.get("Retry-After", delay)))
                    delay *= 2
                    continue
            if resp.status_code == 401:
                raise ShopifyError("Shopify rejected the access token (401). Check your credentials.")
            if resp.status_code == 403:
                raise ShopifyError("Access denied (403). The app is missing a required access scope.")
            if resp.status_code == 404:
                raise ShopifyError(
                    f"Endpoint not found (404). Check SHOPIFY_STORE and SHOPIFY_API_VERSION ({self.api_version})."
                )
            if resp.status_code != 200:
                raise ShopifyError(f"Shopify returned HTTP {resp.status_code}: {resp.text[:300]}")

            body = resp.json()
            errors = body.get("errors")
            if errors:
                codes = {(e.get("extensions") or {}).get("code") for e in errors if isinstance(e, dict)}
                if "THROTTLED" in codes and attempt < max_retries:
                    time.sleep(delay)
                    delay *= 2
                    continue
                msgs = "; ".join(e.get("message", str(e)) if isinstance(e, dict) else str(e) for e in errors)
                if "ACCESS_DENIED" in codes:
                    raise ShopifyError(f"Access denied: {msgs}")
                raise ShopifyError(f"Shopify API error: {msgs}")
            return body.get("data") or {}
        raise ShopifyError("Shopify kept rate-limiting the request. Please try again in a moment.")

    def mutate(self, query, variables, root):
        """Run a mutation and raise on userErrors. Returns data[root]."""
        data = self.graphql(query, variables)
        result = data.get(root) or {}
        user_errors = result.get("userErrors") or []
        if user_errors:
            msgs = "; ".join(
                f"{'.'.join(map(str, e.get('field') or [])) or 'error'}: {e.get('message')}" for e in user_errors
            )
            raise ShopifyError(f"Shopify rejected the change: {msgs}")
        return result

    # ------------------------------------------------------------- helpers
    @staticmethod
    def numeric_id(gid):
        return gid.rsplit("/", 1)[-1] if gid else ""

    def admin_url(self, kind, gid):
        return f"https://admin.shopify.com/store/{self.store_handle}/{kind}/{self.numeric_id(gid)}"

    def storefront_url(self, path=""):
        return f"https://{self.store}{path}"
