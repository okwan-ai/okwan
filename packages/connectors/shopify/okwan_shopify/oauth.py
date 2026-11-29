"""Connect Shopify: how a store lets Okwan in, and how Okwan stays in.

Since 1 January 2026 a store can no longer make the admin "custom app"
whose access token a person copied into Okwan. The way in now is an app
the store installs: the merchant names their store, approves Okwan's
read-only access in their Shopify admin, and Shopify sends them back to
the dashboard with a one-time code. Okwan's server swaps the code for the
store's tokens with Okwan's own client id and secret, which are the
server's, from its environment (OKWAN_SHOPIFY_CLIENT_ID,
OKWAN_SHOPIFY_CLIENT_SECRET), never a tenant's.

The tokens are Shopify's expiring offline tokens (`expiring=1`), the kind
a public app must use: the access token lives an hour, the refresh token
ninety days, and each refresh returns a new pair and spends the old
refresh token. So, as with Gusto, a refresh runs once per refresh token
(okwan_core.renewal: a lock per token, the pair handed to a request that
raced it, a refusal remembered), and the new pair is written back to the
vault at once (`on_rotate`), but only while the vault still holds the
refresh token that was spent and the store it belongs to. Every pair,
first or renewed, is checked to be read-only.

Shopify signs the redirect: every parameter it sends back, but `hmac`,
is signed with the app's client secret (`verify_callback`). The dashboard
hands the API the query exactly as it arrived, and the API checks the
signature, the state it issued and the store the state was issued for,
before it spends the code.

A token pasted from a custom app made before 2026 still works: it has no
refresh token, so it is sent as it is and never renewed.
"""
from __future__ import annotations

import hashlib
import hmac
import os
import re
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from urllib.parse import parse_qsl, urlencode

import httpx
from okwan_core.errors import CredentialError
from okwan_core.renewal import RefreshRefused, rotate_once

#: Refresh this long before the access token runs out, not at the edge.
SKEW_SECONDS = 60

#: Read-only, and only what the connector reads: orders and products.
#: `read_all_orders` reaches past Shopify's last 60 days, once Shopify has
#: approved it for the app; add it to OKWAN_SHOPIFY_SCOPES then.
DEFAULT_SCOPES = ("read_orders", "read_products")
#: Without these the connector cannot read what it declares.
NEEDED_SCOPES = ("read_orders", "read_products")

#: The tests' seam for the token endpoint; production leaves it None.
transport: httpx.AsyncBaseTransport | None = None

#: The server's own settings Connect Shopify cannot start without.
APP_SETTINGS = ("OKWAN_SHOPIFY_CLIENT_ID", "OKWAN_SHOPIFY_CLIENT_SECRET")


def missing_settings() -> list[str]:
    """Which of APP_SETTINGS this server lacks, by name, never by value."""
    return [name for name in APP_SETTINGS if not os.environ.get(name, "").strip()]


def configured() -> bool:
    return not missing_settings()


def app_credentials() -> tuple[str, str]:
    """Okwan's own client id and secret, from the server's environment."""
    if missing_settings():
        raise CredentialError("Shopify is not set up on this Okwan server (OKWAN_SHOPIFY_CLIENT_ID and _SECRET)")
    return os.environ["OKWAN_SHOPIFY_CLIENT_ID"].strip(), os.environ["OKWAN_SHOPIFY_CLIENT_SECRET"].strip()


def scopes() -> tuple[str, ...]:
    """What Okwan asks a store for. Never a write scope, whatever the
    setting says: Okwan reads, and a token that could write is refused."""
    raw = os.environ.get("OKWAN_SHOPIFY_SCOPES", "")
    asked = tuple(s.strip() for s in raw.split(",") if s.strip()) or DEFAULT_SCOPES
    return tuple(s for s in asked if s.startswith("read_"))


def redirect_uri() -> str:
    """Where Shopify sends the merchant back: the dashboard's callback,
    exactly as it is listed in the app's allowed redirection URLs."""
    explicit = os.environ.get("OKWAN_SHOPIFY_REDIRECT_URI", "").strip()
    if explicit:
        return explicit
    dashboard = os.environ.get("OKWAN_DASHBOARD_URL", "http://localhost:3000").rstrip("/")
    return f"{dashboard}/integrations/shopify/callback"


#: A store's handle in its new admin address (admin.shopify.com/store/<handle>),
#: which is also its myshopify.com name.
_ADMIN = re.compile(r"admin\.shopify\.com/store/([a-z0-9][a-z0-9-]{0,62})")
_HANDLE = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")


def store_domain(raw: str) -> str:
    """The <store>.myshopify.com name for what a merchant typed: that name,
    their admin's address, or the store's handle alone. Anything else is
    refused (okwan_shopify.connector.shop_host), never followed."""
    from .connector import shop_host

    text = raw.strip().lower().removeprefix("https://").removeprefix("http://")
    found = _ADMIN.match(text)
    if found:
        return f"{found.group(1)}.myshopify.com"
    text = text.split("/", 1)[0]
    if _HANDLE.fullmatch(text):
        return f"{text}.myshopify.com"
    return shop_host(text)


def authorize_url(shop: str, state: str) -> str:
    """The store's own approval page for Okwan's read-only access. No
    `grant_options[]`: an offline token, the store's, not the person's."""
    client_id, _ = app_credentials()
    query = urlencode({"client_id": client_id, "scope": ",".join(scopes()),
                       "redirect_uri": redirect_uri(), "state": state})
    return f"https://{shop}/admin/oauth/authorize?{query}"


def _signed_forms(pairs: list[tuple[str, str]], raw: str) -> list[str]:
    """The message Shopify signs, from what came back: every parameter but
    `hmac` and `signature`, sorted, as `key=value` joined by `&`. Shopify's
    own libraries build it from the decoded values, escaping `%`, `&` and a
    key's `=`; it is also checked as the pairs arrived, sorted, for a value
    Shopify sent encoded. Both are built from these parameters only, so
    neither lets a parameter in that was not signed."""
    def escape(key: str, value: str) -> str:
        key = key.replace("%", "%25").replace("=", "%3D")
        return f"{key}={value.replace('%', '%25')}".replace("&", "%26")

    decoded = "&".join(sorted(escape(k, v) for k, v in pairs if k not in ("hmac", "signature")))
    as_sent = "&".join(sorted(p for p in raw.split("&")
                              if p and p.split("=", 1)[0] not in ("hmac", "signature")))
    return [decoded] if decoded == as_sent else [decoded, as_sent]


@dataclass(frozen=True, slots=True)
class Callback:
    """What a signed redirect from Shopify says."""

    shop: str
    code: str
    state: str


def verify_callback(query: str) -> Callback:
    """The redirect's query string, exactly as it arrived, checked: signed
    with Okwan's client secret, one of each parameter, a store's
    myshopify.com name. Raises CredentialError otherwise."""
    from .connector import shop_host

    _, secret = app_credentials()
    pairs = parse_qsl(query, keep_blank_values=True, strict_parsing=False)
    keys = [k for k, _ in pairs]
    if len(keys) != len(set(keys)):
        raise CredentialError("Shopify's answer named a parameter twice")
    params: Mapping[str, str] = dict(pairs)
    given = params.get("hmac", "")
    if not re.fullmatch(r"[0-9a-f]{64}", given):
        raise CredentialError("Shopify's answer was not signed")
    if not any(hmac.compare_digest(hmac.new(secret.encode(), form.encode(), hashlib.sha256).hexdigest(), given)
               for form in _signed_forms(pairs, query)):
        raise CredentialError("Shopify's answer was not signed by Shopify for Okwan")
    code, state = params.get("code", ""), params.get("state", "")
    if not code or not state:
        raise CredentialError("Shopify's answer carried no code")
    return Callback(shop=shop_host(params.get("shop", "")), code=code, state=state)


def verify_webhook(body: bytes, signature: str) -> bool:
    """A webhook Shopify sent for Okwan's app: `X-Shopify-Hmac-Sha256` is
    the base64 HMAC-SHA256 of the raw body with the app's client secret.
    False without the secret, or for anything else."""
    import base64

    if not configured() or not signature or len(signature) > 128:
        return False
    _, secret = app_credentials()
    made = base64.b64encode(hmac.new(secret.encode(), body, hashlib.sha256).digest()).decode()
    return hmac.compare_digest(made.encode(), signature.strip().encode())


@dataclass(frozen=True, slots=True)
class Tokens:
    access_token: str
    refresh_token: str
    #: Epoch seconds at which the access token stops working.
    expires_at: int
    #: What Shopify granted, as it said.
    scope: tuple[str, ...] = ()

    def fields(self) -> dict[str, str]:
        """The vault fields this pair writes."""
        return {"access_token": self.access_token, "refresh_token": self.refresh_token,
                "expires_at": str(self.expires_at)}


async def _token_request(shop: str, body: dict[str, str]) -> Tokens:
    client_id, secret = app_credentials()
    async with httpx.AsyncClient(transport=transport, timeout=30.0) as client:
        # Form-encoded in the body, never the address: the secret stays out
        # of every log that records a URL.
        response = await client.post(f"https://{shop}/admin/oauth/access_token",
                                     data={"client_id": client_id, "client_secret": secret, **body},
                                     headers={"Accept": "application/json"})
    if response.status_code >= 500:
        # Shopify failing, not refusing: tried again on the next read.
        raise CredentialError(f"Shopify's token endpoint failed ({response.status_code}); try again shortly")
    if response.status_code >= 400:
        # Never the body: an OAuth error can echo what was sent.
        raise RefreshRefused(f"Shopify refused the token request ({response.status_code}); connect Shopify again")
    try:
        data = response.json()
    except ValueError:
        raise CredentialError("Shopify's token response was not JSON") from None
    access, refresh = data.get("access_token"), data.get("refresh_token")
    if not access or not refresh:
        raise CredentialError("Shopify's token response carried no expiring token pair")
    granted = tuple(s.strip() for s in str(data.get("scope") or "").split(",") if s.strip())
    return Tokens(str(access), str(refresh), int(time.time()) + int(data.get("expires_in") or 3600), granted)


def check_scopes(tokens: Tokens) -> None:
    """Read what the connector reads, and nothing that writes: for the first
    pair and for every renewed one."""
    granted = set(tokens.scope)
    if writes := sorted(s for s in granted if not s.startswith("read_")):
        raise RefreshRefused(f"Shopify granted more than read access ({', '.join(writes)}); "
                             "Okwan keeps read-only access only, so nothing was kept. Connect Shopify again "
                             "once Okwan's app asks only to read")
    if missing := [s for s in NEEDED_SCOPES if s not in granted]:
        raise RefreshRefused(f"Shopify did not grant {', '.join(missing)}, which Okwan needs to read the store")


async def exchange_code(shop: str, code: str) -> Tokens:
    """The merchant's one-time code for the store's first expiring pair."""
    return await _token_request(shop, {"code": code, "expiring": "1"})


async def refresh(shop: str, refresh_token: str) -> Tokens:
    """A spent-on-use refresh token for a new pair."""
    return await _token_request(shop, {"grant_type": "refresh_token", "refresh_token": refresh_token})


#: The pair each spent refresh token turned into, refusals remembered, and
#: a lock per refresh token being renewed (okwan_core.renewal.rotate_once).
_rotated: dict[str, Tokens] = {}
_refused: dict[str, tuple[str, float]] = {}
_locks: dict[str, list] = {}


async def rotate(shop: str, current_refresh: str) -> Tokens:
    """A new pair for this refresh token, once, and read-only."""
    async def renew() -> Tokens:
        fresh = await refresh(shop, current_refresh)
        check_scopes(fresh)
        return fresh

    return await rotate_once(current_refresh, renew, done=_rotated, refused=_refused, locks=_locks)


class RenewingAuth(httpx.Auth):
    """The access token header, renewed before it runs out or when Shopify
    says it has (401), and each new pair reported (`on_rotate`)."""

    def __init__(self, header: str, shop: str, credentials: dict[str, str]) -> None:
        self._header, self._shop = header, shop
        self._access = credentials["access_token"]
        self._refresh = credentials["refresh_token"]
        try:
            self._expires = int(credentials.get("expires_at") or 0)
        except ValueError:
            self._expires = 0
        #: Set by the context factory: writes a new pair to the vault.
        self.on_rotate: Callable[[Tokens], Awaitable[None]] | None = None
        #: The refresh token the last renewal spent: the vault is written only
        #: while it still holds this one (connector.save_renewed).
        self.spent: str | None = None

    async def _renew(self) -> None:
        spent = self._refresh
        fresh = await rotate(self._shop, spent)
        self.spent = spent
        self._access, self._refresh, self._expires = fresh.access_token, fresh.refresh_token, fresh.expires_at
        if self.on_rotate is not None:
            await self.on_rotate(fresh)

    async def async_auth_flow(self, request: httpx.Request):
        if self._expires - SKEW_SECONDS <= time.time():
            await self._renew()
        request.headers[self._header] = self._access
        response = yield request
        if response.status_code == 401:
            await self._renew()
            request.headers[self._header] = self._access
            yield request
