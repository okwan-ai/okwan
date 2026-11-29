"""Connect Shopify: a store's expiring tokens, got with its own approval,
renewed as they run out, and a pasted custom-app token still working.

What would fail silently: a redirect connecting whatever it says without
Shopify's signature, a state started for one store finishing another (the
caller's own store, approved, swapped in for the merchant's), a state
started for Gusto finishing Shopify, a token that can write kept, a
refresh token never loaded (the connection would die within the hour), a
refresh token spent twice by racing requests (Shopify spends it once, so
the second would disconnect the store), a renewed pair never written back,
a typed token renewed over by the refresh token it replaced, or a token in
a response, an error or a log. Fixture responses are shaped like
Shopify's; the network is httpx's MockTransport.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import time
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import parse_qsl, quote, urlencode

import httpx
import pytest
from okwan_core import OkwanClient, get
from okwan_core.errors import CredentialError
from okwan_shopify import connector as shopify_connector
from okwan_shopify import oauth
from okwan_shopify.connector import API_VERSION, _ShopifyTokenAuth
from okwan_shopify.oauth import RenewingAuth, Tokens

SHOP = "corner-cafe.myshopify.com"
SECRET = "secret-okwan"
HEADER = "X-Shopify-Access-Token"

NODE = {
    "id": "gid://shopify/Order/1", "name": "#1002", "createdAt": "2026-11-20T15:10:03Z",
    "displayFinancialStatus": "PAID", "displayFulfillmentStatus": "UNFULFILLED",
    "currentTotalPriceSet": {"shopMoney": {"amount": "24.50", "currencyCode": "USD"}},
    "totalReceivedSet": {"shopMoney": {"amount": "24.50"}},
    "totalRefundedSet": {"shopMoney": {"amount": "0.00"}},
}


class Shopify:
    """A store's admin as far as these tests need it: its token endpoint
    and its GraphQL Admin API."""

    def __init__(self) -> None:
        self.token_calls: list[tuple[httpx.URL, dict[str, str]]] = []
        self.api_calls: list[tuple[str, str | None]] = []
        self.issued = 0
        self.granted = "read_orders,read_products"
        self.refusing = False
        self.expiring = True

    def handler(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/admin/oauth/access_token":
            form = dict(parse_qsl(request.content.decode()))
            self.token_calls.append((request.url, form))
            if self.refusing:
                return httpx.Response(400, json={"error": "invalid_request", "echo": form.get("refresh_token")})
            self.issued += 1
            body: dict[str, Any] = {"access_token": f"at-shop-{self.issued}", "scope": self.granted}
            if self.expiring:
                body |= {"expires_in": 3600, "refresh_token": f"rt-shop-{self.issued}",
                         "refresh_token_expires_in": 7_776_000}
            return httpx.Response(200, json=body)
        assert request.url.path == f"/admin/api/{API_VERSION}/graphql.json", request.url
        token = request.headers.get(HEADER)
        self.api_calls.append((request.url.host, token))
        if token == "at-stale":
            return httpx.Response(401, json={"errors": "[API] Invalid API key or access token"})
        return httpx.Response(200, json={"data": {
            "orders": {"edges": [{"node": NODE}], "pageInfo": {"hasNextPage": False, "endCursor": None}},
            "currentAppInstallation": {"accessScopes": [{"handle": "read_orders"}]}}})


@pytest.fixture
def app_settings(monkeypatch):
    monkeypatch.setenv("OKWAN_SHOPIFY_CLIENT_ID", "cid-okwan")
    monkeypatch.setenv("OKWAN_SHOPIFY_CLIENT_SECRET", SECRET)
    monkeypatch.setenv("OKWAN_DASHBOARD_URL", "https://app.okwan.test")
    for name in ("OKWAN_SHOPIFY_SCOPES", "OKWAN_SHOPIFY_REDIRECT_URI"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(oauth, "_rotated", {})
    monkeypatch.setattr(oauth, "_refused", {})


@pytest.fixture
def shopify(app_settings, monkeypatch):
    s = Shopify()
    monkeypatch.setattr(oauth, "transport", httpx.MockTransport(s.handler))

    class _Client(OkwanClient):
        """The connector's own client, on the fake network."""

        def __init__(self, base_url, auth, rate_limit) -> None:
            super().__init__(base_url, auth, rate_limit)
            self._client = httpx.AsyncClient(base_url=base_url, auth=auth, timeout=30.0,
                                             transport=httpx.MockTransport(s.handler))

    monkeypatch.setattr(shopify_connector, "OkwanClient", _Client)
    return s


def _sign(params: dict[str, str], secret: str = SECRET) -> str:
    """Shopify's signature, as its own libraries check it: the parameters
    but hmac, sorted, decoded, `key=value` joined by `&`."""
    message = "&".join(f"{k}={v}" for k, v in sorted(params.items()))
    return hmac.new(secret.encode(), message.encode(), hashlib.sha256).hexdigest()


def _redirect(state: str, *, shop: str = SHOP, code: str = "code-1", secret: str = SECRET, **extra: str) -> str:
    params = {"code": code, "shop": shop, "state": state, "timestamp": str(int(time.time())),
              "host": "YWRtaW4uc2hvcGlmeS5jb20vc3RvcmUvY29ybmVyLWNhZmU", **extra}
    return urlencode({**params, "hmac": _sign(params, secret)})


# ── naming the store ──────────────────────────────────────────────────

@pytest.mark.parametrize("typed", ["corner-cafe", "Corner-Cafe.myshopify.com", "https://corner-cafe.myshopify.com/",
                                   "https://admin.shopify.com/store/corner-cafe/orders", " corner-cafe.myshopify.com "])
def test_a_store_is_named_by_its_myshopify_name_its_admin_address_or_its_handle(typed):
    assert oauth.store_domain(typed) == SHOP


@pytest.mark.parametrize("typed", ["cornercafe.com", "corner-cafe.myshopify.com.evil.test",
                                   "evil.test/corner-cafe.myshopify.com", "corner-cafe.myshopify.com@evil.test",
                                   "127.0.0.1", "corner-cafe.myshopify.com:8443", "-cafe", "admin.shopify.com/store/",
                                   "a" * 64 + ".myshopify.com", ""])
def test_anything_but_a_store_s_myshopify_name_is_refused(typed):
    with pytest.raises(CredentialError):
        oauth.store_domain(typed)


# ── the approval link and Shopify's answer ─────────────────────────────

def test_the_approval_link_is_the_store_s_own_and_asks_read_only_offline_access(app_settings):
    url = httpx.URL(oauth.authorize_url(SHOP, "st-1"))
    assert (url.scheme, url.host, url.path) == ("https", SHOP, "/admin/oauth/authorize")
    assert dict(url.params) == {"client_id": "cid-okwan", "scope": "read_orders,read_products", "state": "st-1",
                                "redirect_uri": "https://app.okwan.test/integrations/shopify/callback"}
    assert "grant_options[]" not in str(url), "an online token would be the person's, and end with their session"


def test_a_write_scope_is_never_asked_for_whatever_the_setting_says(app_settings, monkeypatch):
    monkeypatch.setenv("OKWAN_SHOPIFY_SCOPES", "read_orders, write_orders,read_all_orders,read_products")
    assert oauth.scopes() == ("read_orders", "read_all_orders", "read_products")


def test_a_redirect_shopify_signed_is_read(app_settings):
    back = oauth.verify_callback(_redirect("st-1"))
    assert (back.shop, back.code, back.state) == (SHOP, "code-1", "st-1")


def test_a_value_shopify_signed_as_it_was_sent_is_read(app_settings):
    """A padded host, signed over its encoded form."""
    params = {"code": "code-1", "host": quote("YWRtaW4=", safe=""), "shop": SHOP, "state": "st-1", "timestamp": "1"}
    message = "&".join(f"{k}={v}" for k, v in sorted(params.items()))
    signature = hmac.new(SECRET.encode(), message.encode(), hashlib.sha256).hexdigest()
    assert oauth.verify_callback(f"{message}&hmac={signature}").state == "st-1"


@pytest.mark.parametrize("change", [
    lambda q: q.replace("code=code-1", "code=code-2"),
    lambda q: q.replace(f"shop={SHOP}", "shop=other-store.myshopify.com"),
    lambda q: q.replace("state=st-1", "state=st-2"),
    lambda q: q + "&extra=1",
    lambda q: "&".join(p for p in q.split("&") if not p.startswith("hmac=")),
    lambda q: q + "&hmac=" + "0" * 64,
    lambda q: q + "&state=st-2",
])
def test_a_redirect_changed_after_shopify_signed_it_is_refused(app_settings, change):
    with pytest.raises(CredentialError):
        oauth.verify_callback(change(_redirect("st-1")))


def test_a_redirect_signed_with_another_app_s_secret_is_refused(app_settings):
    with pytest.raises(CredentialError):
        oauth.verify_callback(_redirect("st-1", secret="someone-else"))


def test_a_signed_redirect_for_something_that_is_not_a_store_is_refused(app_settings):
    with pytest.raises(CredentialError):
        oauth.verify_callback(_redirect("st-1", shop="evil.test"))


# ── the token pair ────────────────────────────────────────────────────

async def test_the_code_is_swapped_for_an_expiring_pair_with_the_secret_in_the_body(shopify):
    before = int(time.time())
    tokens = await oauth.exchange_code(SHOP, "code-1")
    [(url, form)] = shopify.token_calls
    assert (url.host, url.path, url.query) == (SHOP, "/admin/oauth/access_token", b"")
    assert form == {"client_id": "cid-okwan", "client_secret": SECRET, "code": "code-1", "expiring": "1"}
    assert (tokens.access_token, tokens.refresh_token) == ("at-shop-1", "rt-shop-1")
    assert before + 3600 <= tokens.expires_at <= int(time.time()) + 3600
    assert tokens.scope == ("read_orders", "read_products")


async def test_a_token_that_never_expires_is_not_what_connect_shopify_keeps(shopify):
    shopify.expiring = False
    with pytest.raises(CredentialError, match="expiring"):
        await oauth.exchange_code(SHOP, "code-1")


def test_a_token_that_can_write_or_cannot_read_orders_is_refused():
    with pytest.raises(CredentialError, match="read-only"):
        oauth.check_scopes(Tokens("a", "r", 0, ("read_orders", "read_products", "write_orders")))
    with pytest.raises(CredentialError, match="read_orders"):
        oauth.check_scopes(Tokens("a", "r", 0, ("read_products",)))
    oauth.check_scopes(Tokens("a", "r", 0, ("read_orders", "read_products", "read_all_orders")))


CREDS = {"shop_domain": SHOP, "access_token": "at-shop-0", "refresh_token": "rt-shop-0", "expires_at": "9999999999"}


async def _call(auth: httpx.Auth, s: Shopify) -> httpx.Response:
    async with httpx.AsyncClient(transport=httpx.MockTransport(s.handler), auth=auth,
                                 base_url=f"https://{SHOP}/admin/api/{API_VERSION}") as c:
        return await c.post("/graphql.json", json={"query": "{ shop { name } }"})


async def test_an_expired_token_is_renewed_before_the_call_and_the_new_pair_reported(shopify):
    auth = RenewingAuth(HEADER, SHOP, {**CREDS, "expires_at": "0"})
    reported: list[Tokens] = []

    async def keep(t: Tokens) -> None:
        reported.append(t)

    auth.on_rotate = keep
    assert (await _call(auth, shopify)).status_code == 200
    [(url, form)] = shopify.token_calls
    assert url.host == SHOP
    assert form == {"client_id": "cid-okwan", "client_secret": SECRET, "grant_type": "refresh_token",
                    "refresh_token": "rt-shop-0"}
    assert shopify.api_calls == [(SHOP, "at-shop-1")]
    assert [(t.access_token, t.refresh_token) for t in reported] == [("at-shop-1", "rt-shop-1")]


async def test_a_401_renews_once_and_retries(shopify):
    auth = RenewingAuth(HEADER, SHOP, {**CREDS, "access_token": "at-stale"})
    assert (await _call(auth, shopify)).status_code == 200
    assert len(shopify.token_calls) == 1
    assert [t for _, t in shopify.api_calls] == ["at-stale", "at-shop-1"]


async def test_two_requests_racing_spend_the_refresh_token_once(shopify):
    a, b = (RenewingAuth(HEADER, SHOP, {**CREDS, "expires_at": "0"}) for _ in range(2))
    await asyncio.gather(_call(a, shopify), _call(b, shopify))
    assert len(shopify.token_calls) == 1, "Shopify spends a refresh token once; a second refresh would disconnect"
    assert {t for _, t in shopify.api_calls} == {"at-shop-1"}


async def test_a_refused_refresh_says_connect_again_and_never_echoes_shopify(shopify):
    shopify.refusing = True
    with pytest.raises(CredentialError) as caught:
        await _call(RenewingAuth(HEADER, SHOP, {**CREDS, "expires_at": "0"}), shopify)
    assert "connect Shopify again" in str(caught.value)
    assert "rt-shop-0" not in str(caught.value) and SECRET not in str(caught.value)


async def test_a_pasted_token_is_sent_as_it_is_and_never_renewed(shopify):
    auth = shopify_connector.shopify.auth.bind({"shop_domain": SHOP, "access_token": "at-stale"})
    assert isinstance(auth, _ShopifyTokenAuth)
    assert (await _call(auth, shopify)).status_code == 401
    assert shopify.token_calls == []
    blank = shopify_connector.shopify.auth.bind({"shop_domain": SHOP, "access_token": "at-pasted",
                                                 "refresh_token": "", "expires_at": ""})
    assert isinstance(blank, _ShopifyTokenAuth), "a refresh field emptied by a typed save renews nothing"


# ── the SDK: what a connection holds is what a request loads ──────────

def test_a_connection_s_refresh_fields_are_loaded_but_never_asked_for():
    auth = get("shopify").auth
    assert auth.required_fields == ("access_token", "shop_domain")
    assert auth.stored_fields == ("access_token", "shop_domain", "refresh_token", "expires_at")
    import okwan_stripe.connector  # noqa: F401  (registers the connector)

    assert get("stripe").auth.stored_fields == get("stripe").auth.required_fields


async def test_the_resolver_and_scrub_hold_the_refresh_token():
    from okwan_api.scrub import secrets_of
    from okwan_vault import EnvMasterKey, MemoryStore, new_key, resolver_for

    store = MemoryStore(EnvMasterKey(new_key()))
    shop = await store.create_tenant("Corner Café")
    for name, value in CREDS.items():
        await store.put_credential(shop.id, "shopify", name, value)
    resolve = await resolver_for(store, shop.id)
    assert resolve("shopify", get("shopify").auth.stored_fields) == CREDS
    assert "rt-shop-0" in secrets_of(resolve), "an error that echoed the refresh token would show it"


# ── Connect Shopify, end to end ────────────────────────────────────────

@pytest.fixture
async def api(shopify, monkeypatch):
    from okwan_api import connect
    from okwan_api.auth import set_store
    from okwan_api.main import app
    from okwan_vault import READ, EnvMasterKey, MemoryStore, new_key
    from okwan_vault.accounts import SESSION_PREFIX, new_token

    store = MemoryStore(EnvMasterKey(new_key()))
    set_store(store)
    connect._pending.clear()
    w = type("World", (), {})()
    w.store, w.shopify = store, shopify
    w.acme = await store.create_tenant("Acme ISV")
    w.cafe = await store.create_tenant("Corner Café", parent_id=w.acme.id)
    w.other = await store.create_tenant("Someone else")
    w.read_key = (await store.issue_key(w.cafe.id, scope=READ))[0]

    async def session(tenant_id: str) -> dict[str, str]:
        full, token_hash = new_token(SESSION_PREFIX)
        await store.create_session(tenant_id, token_hash, datetime.now(UTC) + timedelta(hours=1))
        return {"Authorization": f"Bearer {full}"}

    w.me, w.stranger = await session(w.acme.id), await session(w.other.id)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://okwan.test") as c:
        w.client = c
        yield w
    connect._pending.clear()


async def _start(w, tenant_id: str | None = None, shop: str = "corner-cafe", headers=None) -> httpx.Response:
    return await w.client.post(f"/v1/tenants/{tenant_id or w.cafe.id}/connectors/shopify/authorize",
                               headers=headers or w.me, json={"shop_domain": shop})


async def _finish(w, query: str, tenant_id: str | None = None, headers=None) -> httpx.Response:
    return await w.client.post(f"/v1/tenants/{tenant_id or w.cafe.id}/connectors/shopify/callback",
                               headers=headers or w.me, json={"query": query})


FIELDS = ("shop_domain", "access_token", "refresh_token", "expires_at")


async def test_connect_shopify_stores_the_store_s_tokens_tests_them_and_shows_neither(api):
    w = api
    start = await _start(w)
    assert start.status_code == 200, start.text
    body = start.json()
    assert body["shop_domain"] == SHOP and httpx.URL(body["url"]).host == SHOP
    done = await _finish(w, _redirect(body["state"]))
    assert done.status_code == 200, done.text
    out = done.json()
    assert (out["connected"], out["connector"], out["shop_domain"]) == (True, "shopify", SHOP)
    assert (out["test"]["status"], out["test"]["operation"], out["test"]["rows"]) == ("rows", "shopify.orders.list", 1)
    stored = await w.store.credentials_for(w.cafe.id, "shopify", FIELDS)
    assert (stored["shop_domain"], stored["access_token"], stored["refresh_token"]) == (SHOP, "at-shop-1", "rt-shop-1")
    assert int(stored["expires_at"]) > time.time() + 3000
    for text in (start.text, done.text):
        assert "at-shop-1" not in text and "rt-shop-1" not in text and SECRET not in text
    assert w.shopify.api_calls == [(SHOP, "at-shop-1")], "the test read used the new token, on the store's own host"
    again = await _finish(w, _redirect(body["state"]))
    assert again.status_code == 400, "a state works once"


async def test_connecting_a_store_records_it_for_shopify_s_webhooks(api):
    """The callback notes which store the account connected through Okwan's
    app (okwan_api.shopify_webhooks finds a store's accounts there), and a
    typed name does not."""
    w = api
    assert (await _finish(w, _redirect((await _start(w)).json()["state"]))).status_code == 200
    assert [t for t, _ in await w.store.store_connections("shopify", SHOP)] == [w.cafe.id]
    r = await w.client.put(f"/v1/tenants/{w.cafe.id}/credentials", headers=w.me,
                           json={"connector": "shopify", "field": "shop_domain", "value": "typed-only.myshopify.com"})
    assert r.status_code == 204
    assert await w.store.store_connections("shopify", "typed-only.myshopify.com") == []


async def test_a_store_other_than_the_one_started_connects_nothing(api):
    """The caller starts for the merchant's store, then brings back Shopify's
    genuine, signed answer for a store of their own."""
    w = api
    state = (await _start(w)).json()["state"]
    r = await _finish(w, _redirect(state, shop="callers-own.myshopify.com"))
    assert r.status_code == 400 and "not the store this connection was started for" in r.text
    assert w.shopify.token_calls == [], "the code was never spent"
    assert await w.store.connectors_configured(w.cafe.id) == {}
    assert (await _finish(w, _redirect(state))).status_code == 400, "and the state is spent"


async def test_an_unsigned_answer_connects_nothing_and_spends_the_state(api):
    w = api
    state = (await _start(w)).json()["state"]
    r = await _finish(w, _redirect(state, secret="guessed"))
    assert r.status_code == 400 and "Connect Shopify again" in r.text
    assert (await _finish(w, _redirect(state))).status_code == 400
    assert w.shopify.token_calls == [] and await w.store.connectors_configured(w.cafe.id) == {}


async def test_a_state_finishes_only_the_system_it_was_started_for(api, monkeypatch):
    w = api
    monkeypatch.setenv("OKWAN_GUSTO_CLIENT_ID", "cid-gusto")
    monkeypatch.setenv("OKWAN_GUSTO_CLIENT_SECRET", "secret-gusto")
    gusto_state = (await w.client.post(f"/v1/tenants/{w.cafe.id}/connectors/gusto/authorize",
                                       headers=w.me)).json()["state"]
    assert (await _finish(w, _redirect(gusto_state))).status_code == 400
    shopify_state = (await _start(w)).json()["state"]
    r = await w.client.post(f"/v1/tenants/{w.cafe.id}/connectors/gusto/callback", headers=w.me,
                            json={"code": "c", "state": shopify_state})
    assert r.status_code == 400
    assert w.shopify.token_calls == [] and await w.store.connectors_configured(w.cafe.id) == {}


async def test_another_account_cannot_finish_or_start_this_merchant_s_connection(api):
    w = api
    state = (await _start(w)).json()["state"]
    r = await _finish(w, _redirect(state), tenant_id=w.other.id, headers=w.stranger)
    assert r.status_code == 400
    assert (await _start(w, headers=w.stranger)).status_code in (403, 404)
    assert await w.store.connectors_configured(w.cafe.id) == {}
    assert await w.store.connectors_configured(w.other.id) == {}


async def test_a_token_that_can_write_is_not_kept(api):
    w = api
    w.shopify.granted = "read_orders,read_products,write_orders"
    state = (await _start(w)).json()["state"]
    r = await _finish(w, _redirect(state))
    assert r.status_code == 502 and "read-only" in r.text
    assert await w.store.connectors_configured(w.cafe.id) == {}


async def test_a_name_that_is_not_a_store_is_refused_before_anything_starts(api):
    from okwan_api import connect

    w = api
    r = await _start(w, shop="corner-cafe.myshopify.com.evil.test")
    assert r.status_code == 400 and "Name the store by its" in r.text
    assert connect._pending == {}


async def test_test_mode_offers_no_store_to_connect(api):
    w = api
    assert (await w.client.post("/v1/sandbox", headers=w.me)).status_code == 201
    r = await w.client.post("/v1/tenants", headers={**w.me, "Okwan-Mode": "test"}, json={"name": "Test café"})
    sandbox_shop = r.json()["id"]
    r = await _start(w, tenant_id=sandbox_shop, headers={**w.me, "Okwan-Mode": "test"})
    assert r.status_code == 403


async def test_without_okwan_s_shopify_app_authorize_says_so_and_the_catalog_offers_fields(api, monkeypatch, caplog):
    w = api
    [listed] = [c for c in (await w.client.get("/v1/connectors")).json() if c["name"] == "shopify"]
    assert listed["connect"] == "oauth_or_fields"
    assert listed["credential_fields"] == ["access_token", "shop_domain"], "the refresh fields are never asked for"
    monkeypatch.delenv("OKWAN_SHOPIFY_CLIENT_SECRET")
    with caplog.at_level("WARNING", logger="okwan_api.connect"):
        r = await _start(w)
    assert r.status_code == 503 and "isn't set up" in r.text and "OKWAN_SHOPIFY" not in r.text
    assert [rec.getMessage() for rec in caplog.records if rec.name == "okwan_api.connect"] == [
        "Connect Shopify refused: OKWAN_SHOPIFY_CLIENT_SECRET not set on this server"]
    [listed] = [c for c in (await w.client.get("/v1/connectors")).json() if c["name"] == "shopify"]
    assert listed["connect"] == "fields", "no button is offered that this server cannot finish"


async def test_a_typed_token_replaces_a_connected_store_s_refresh_token(api):
    """A merchant connected with the button, then pastes a custom app's
    token: the old refresh token must not renew over the pasted one."""
    w = api
    await _finish(w, _redirect((await _start(w)).json()["state"]))
    r = await w.client.put(f"/v1/tenants/{w.cafe.id}/credentials", headers=w.me,
                           json={"connector": "shopify", "field": "access_token", "value": "at-pasted"})
    assert r.status_code == 204, r.text
    stored = await w.store.credentials_for(w.cafe.id, "shopify", FIELDS)
    assert stored == {"shop_domain": SHOP, "access_token": "at-pasted", "refresh_token": "", "expires_at": ""}
    r = await w.client.put(f"/v1/tenants/{w.cafe.id}/credentials", headers=w.me,
                           json={"connector": "shopify", "field": "refresh_token", "value": "typed"})
    assert r.status_code == 400, "a refresh token is never typed"


async def test_a_read_with_an_expired_token_renews_it_and_writes_the_new_pair_back(api):
    """The daily check, an SDK call, a SQL query: each loads the connection
    and the token runs out between them. The read renews it, and the next
    read starts from the pair it got, not the spent one."""
    w = api
    for name, value in {**CREDS, "expires_at": "0"}.items():
        await w.store.put_credential(w.cafe.id, "shopify", name, value)
    key = {"Authorization": f"Bearer {w.read_key}"}
    r = await w.client.post("/v1/shopify/orders/list", headers=key, json={"limit": 1})
    assert r.status_code == 200, r.text
    assert [o["name"] for o in r.json()["items"]] == ["#1002"]
    assert "at-shop-1" not in r.text and "rt-shop-1" not in r.text
    stored = await w.store.credentials_for(w.cafe.id, "shopify", FIELDS)
    assert (stored["access_token"], stored["refresh_token"]) == ("at-shop-1", "rt-shop-1")
    r = await w.client.post("/v1/shopify/orders/list", headers=key, json={"limit": 1})
    assert r.status_code == 200
    assert len(w.shopify.token_calls) == 1, "the second read used the stored new pair"
    assert [t for _, t in w.shopify.api_calls] == ["at-shop-1", "at-shop-1"]
