"""The attacker's pass on Connect Shopify (62c8f22), API half.

Each test asserts the SAFE behaviour, so it FAILS while the attack works
and passes once fixed. Shopify is httpx's MockTransport throughout: a store
per host, whose refresh tokens are spent on use (as Shopify's are) and whose
Admin API answers 401 to any token it did not issue or has revoked. Nothing
is sent to a real Shopify host.

FINDING 1 (medium): one account fills every account's connections in flight.
  `_PER_ACCOUNT` and CONNECT_START are keyed by `actor.id`, and an admin key
  issued to a merchant acts as that merchant. A free account makes 500
  merchants and an admin key for each (neither is limited), and each key
  starts 20 connections: the shared store's 10,000 slots are full and every
  other account's Connect Shopify (and Connect Gusto) answers 503 for ten
  minutes, again as often as the attacker repeats it.

FINDING 2 (medium): a renewal in flight writes its pair over whatever the
  vault holds by then. `RenewingAuth._renew` reports every new pair and
  `save_tokens` writes it unconditionally, with no check that the vault still
  holds the refresh token that was spent. A read that loaded the Connect
  pair before the merchant pasted a custom-app token (or connected another
  store) renews after it: the pasted token is replaced and a refresh token is
  put back, so it is renewed over, which 62c8f22 says never happens. When the
  merchant connected another store meanwhile, the vault ends up holding the
  new store's name with the old store's tokens, and the next renewal sends
  the old store's refresh token (and Okwan's client secret) to the new
  store's token endpoint.

FINDING 3 (low): the read-only check runs once, at the code exchange. A
  renewed pair is kept whatever scope Shopify says it carries, and a pasted
  token is read with though every orders read is told its scopes
  (`currentAppInstallation.accessScopes`): a write-capable token is held and
  used.

FINDING 4 (low): the operator CLI's `cred set` writes a typed Shopify token
  and leaves the Connect refresh token beside it, so the typed token is
  renewed over by the next read (only the API route clears them).

FINDING 5 (low): the local MCP server (env credentials, now loaded with
  `stored_fields`) spends the refresh token from its environment on the first
  renewal and keeps the new pair nowhere (no tenant, so `on_rotate` writes
  nothing). After a restart the store is disconnected for good.

FINDING 6 (medium): one process-wide lock for every tenant's renewal, and a
  failed refresh is not remembered. A tenant whose Connect pair is dead (it
  uninstalled Okwan's app in Shopify) makes every one of its reads try a
  refresh under that lock; a burst of its reads holds every other tenant's
  renewal behind them, with no bound on the wait. The reads fail (401), and
  a failed REST read is never metered, so the burst costs nothing.

FINDING 7 (low) is the dashboard's: apps/dashboard/scripts/shopify-connect-attacks.mjs.

Every finding failed on 62c8f22 as written and is fixed since; each test
stays as a regression test:
1. Connect's limits count by the paying account (its merchants and their
   keys alike): 20 in flight, 30 starts an hour.
2. A renewed pair is written back only while the vault still holds the
   refresh token that was spent and the same store (okwan_core.renewal
   `write_renewed`), under the lock every write of the connection takes.
3. Every renewed pair is checked read-only, and every read asks Shopify the
   token's scopes and refuses one that can write.
4. The CLI's typed field clears the Connect fields, as the API's does.
5. The local MCP server loads the required fields only: it never renews.
6. A refresh runs under a lock per refresh token, and a refusal is
   remembered, so a dead connection costs one round trip and holds nobody.
7. The dashboard's return acts only on this browser's own connection.
"""
from __future__ import annotations

import asyncio
import time
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import parse_qsl

import httpx
import okwan_api.main  # noqa: F401  (registers the connectors and declarations)
import pytest
from okwan_core import OkwanClient, get
from okwan_shopify import connector as shopify_connector
from okwan_shopify import oauth
from okwan_shopify.connector import API_VERSION

from tests.test_shopify_connect import NODE, SECRET, _redirect

HEADER = "X-Shopify-Access-Token"
CAFE = "corner-cafe.myshopify.com"
OTHER = "harbour-books.myshopify.com"
FIELDS = ("shop_domain", "access_token", "refresh_token", "expires_at")
READ = "read_orders,read_products"


class Stores:
    """Shopify, one store per host: its token endpoint and its Admin API.

    A refresh token works once (Shopify spends it), a code works once, and
    the Admin API answers 401 to a token the store did not issue. `delay`
    holds a store's token endpoint (seconds), `scope` is what it grants."""

    def __init__(self) -> None:
        self.token_calls: list[tuple[str, dict[str, str]]] = []
        self.api_calls: list[tuple[str, str | None]] = []
        self.access: dict[str, set[str]] = {}
        self.refresh: dict[str, set[str]] = {}
        self.scope: dict[str, str] = {}
        self.delay: dict[str, float] = {}
        self.issued = 0

    def seed(self, host: str, access: str, refresh: str) -> None:
        self.access.setdefault(host, set()).add(access)
        self.refresh.setdefault(host, set()).add(refresh)

    def _issue(self, host: str) -> httpx.Response:
        self.issued += 1
        name = host.split(".")[0]
        access, refresh = f"at-{name}-{self.issued}", f"rt-{name}-{self.issued}"
        self.seed(host, access, refresh)
        return httpx.Response(200, json={"access_token": access, "refresh_token": refresh, "expires_in": 3600,
                                         "refresh_token_expires_in": 7_776_000,
                                         "scope": self.scope.get(host, READ)})

    async def handler(self, request: httpx.Request) -> httpx.Response:
        host = request.url.host
        if request.url.path == "/admin/oauth/access_token":
            form = dict(parse_qsl(request.content.decode()))
            self.token_calls.append((host, form))
            if self.delay.get(host):
                await asyncio.sleep(self.delay[host])
            if "code" in form:
                return self._issue(host)
            spent = form.get("refresh_token", "")
            if spent not in self.refresh.get(host, set()):
                return httpx.Response(400, json={"error": "invalid_request"})
            self.refresh[host].discard(spent)
            return self._issue(host)
        assert request.url.path == f"/admin/api/{API_VERSION}/graphql.json", request.url
        token = request.headers.get(HEADER)
        self.api_calls.append((host, token))
        if token not in self.access.get(host, set()):
            return httpx.Response(401, json={"errors": "[API] Invalid API key or access token"})
        scopes = [{"handle": s} for s in self.scope.get(host, READ).split(",")]
        return httpx.Response(200, json={"data": {
            "orders": {"edges": [{"node": NODE}], "pageInfo": {"hasNextPage": False, "endCursor": None}},
            "currentAppInstallation": {"accessScopes": scopes}}})


@pytest.fixture
def stores(monkeypatch):
    monkeypatch.setenv("OKWAN_SHOPIFY_CLIENT_ID", "cid-okwan")
    monkeypatch.setenv("OKWAN_SHOPIFY_CLIENT_SECRET", SECRET)
    monkeypatch.setenv("OKWAN_DASHBOARD_URL", "https://app.okwan.test")
    for name in ("OKWAN_SHOPIFY_SCOPES", "OKWAN_SHOPIFY_REDIRECT_URI"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(oauth, "_rotated", {})
    monkeypatch.setattr(oauth, "_refused", {})
    s = Stores()
    monkeypatch.setattr(oauth, "transport", httpx.MockTransport(s.handler))

    class _Client(OkwanClient):
        def __init__(self, base_url, auth, rate_limit) -> None:
            super().__init__(base_url, auth, rate_limit)
            self._client = httpx.AsyncClient(base_url=base_url, auth=auth, timeout=30.0,
                                             transport=httpx.MockTransport(s.handler))

    monkeypatch.setattr(shopify_connector, "OkwanClient", _Client)
    return s


class World:
    pass


async def _session(store, tenant_id: str) -> dict[str, str]:
    from okwan_vault.accounts import SESSION_PREFIX, new_token

    full, token_hash = new_token(SESSION_PREFIX)
    await store.create_session(tenant_id, token_hash, datetime.now(UTC) + timedelta(hours=1))
    return {"Authorization": f"Bearer {full}"}


@pytest.fixture
async def world(stores):
    from okwan_api import connect
    from okwan_api.auth import set_store
    from okwan_api.main import app
    from okwan_vault import READ as READ_SCOPE
    from okwan_vault import EnvMasterKey, MemoryStore, new_key

    store = MemoryStore(EnvMasterKey(new_key()))
    set_store(store)
    connect._pending.clear()
    w = World()
    w.store, w.stores = store, stores
    w.acme = await store.create_tenant("Acme ISV")
    w.cafe = await store.create_tenant("Corner Café", parent_id=w.acme.id)
    w.me = await _session(store, w.acme.id)
    w.read = {"Authorization": f"Bearer {(await store.issue_key(w.cafe.id, scope=READ_SCOPE))[0]}"}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://okwan.test") as c:
        w.client = c
        yield w
    connect._pending.clear()


async def _stored(w, tenant_id: str | None = None) -> dict[str, str]:
    return await w.store.credentials_for(tenant_id or w.cafe.id, "shopify", FIELDS)


async def _connect(w, shop: str, tenant_id: str | None = None) -> dict[str, Any]:
    """Connect Shopify as the dashboard drives it: start, approve, return."""
    tenant_id = tenant_id or w.cafe.id
    start = await w.client.post(f"/v1/tenants/{tenant_id}/connectors/shopify/authorize", headers=w.me,
                                json={"shop_domain": shop})
    assert start.status_code == 200, start.text
    done = await w.client.post(f"/v1/tenants/{tenant_id}/connectors/shopify/callback", headers=w.me,
                               json={"query": _redirect(start.json()["state"], shop=shop)})
    assert done.status_code == 200, done.text
    return done.json()


async def _expire(w, tenant_id: str | None = None) -> None:
    """An hour on: the stored access token has run out."""
    await w.store.put_credential(tenant_id or w.cafe.id, "shopify", "expires_at", "0")


class _LongRead:
    """A reconciliation's fetch (okwan_recon.fetch.fetch_side): it loads the
    tenant's credentials and builds the context once, then reads page after
    page. `page()` reads one; `an_hour_passes()` moves the clock on."""

    def __init__(self, ctx, monkeypatch) -> None:
        self.ctx, self._mp, self._offset = ctx, monkeypatch, 0.0

    @classmethod
    async def start(cls, w, monkeypatch) -> _LongRead:
        from okwan_vault import resolver_for

        resolve = await resolver_for(w.store, w.cafe.id)
        connector = get("shopify")
        ctx = connector.context(resolve("shopify", connector.auth.stored_fields), tenant_id=resolve.tenant_id)
        return cls(ctx, monkeypatch)

    def an_hour_passes(self) -> None:
        import types

        self._offset += 3600
        offset, real = self._offset, time.time
        self._mp.setattr(oauth, "time", types.SimpleNamespace(time=lambda: real() + offset))

    async def page(self):
        from okwan_shopify.connector import list_orders
        from okwan_shopify.schemas import ListOrdersIn

        return await list_orders(self.ctx, ListOrdersIn(limit=1))

    async def close(self) -> None:
        await self.ctx.client.aclose()


# ── FINDING 1: one account's merchant keys fill every account's starts ──

async def test_one_account_cannot_fill_every_account_s_connections_in_flight_through_its_merchants_keys(world):
    """A free self-serve account (no paying customer behind it) makes
    merchants and an admin key for each through the public API, and starts
    Connect Shopify with every key. Then a real ISV starts connecting its
    merchant's store: it must still be able to."""
    from okwan_api import connect

    w = world
    attacker = await w.store.create_tenant("free sign-up")
    me = await _session(w.store, attacker.id)
    per_key = connect._PER_ACCOUNT
    merchants = connect._MAX_PENDING // per_key
    started = time.monotonic()
    held_by_attacker = 0
    for i in range(merchants):
        made = await w.client.post("/v1/tenants", headers=me, json={"name": f"m{i}"})
        assert made.status_code == 201, made.text
        mid = made.json()["id"]
        key = await w.client.post(f"/v1/tenants/{mid}/keys", headers=me, json={"scope": "admin"})
        assert key.status_code == 201, key.text
        as_merchant = {"Authorization": f"Bearer {key.json()['secret']}"}
        for _ in range(per_key):
            r = await w.client.post(f"/v1/tenants/{mid}/connectors/shopify/authorize", headers=as_merchant,
                                    json={"shop_domain": "anything"})
            if r.status_code != 200:
                break
            held_by_attacker += 1
    elapsed = time.monotonic() - started
    victim = await w.client.post(f"/v1/tenants/{w.cafe.id}/connectors/shopify/authorize", headers=w.me,
                                 json={"shop_domain": "corner-cafe"})
    assert victim.status_code == 200, (
        f"one account ({merchants} merchants, an admin key each, made in {elapsed:.0f}s) holds "
        f"{held_by_attacker} connections in flight, though one account may hold {connect._PER_ACCOUNT}; "
        f"another account's Connect Shopify is refused: {victim.status_code} {victim.text}")


# ── FINDING 2: a renewal in flight writes its pair over a newer one ─────

async def test_a_renewal_in_flight_never_writes_its_pair_over_a_token_pasted_meanwhile(world, monkeypatch):
    """The daily check (or a SQL query, or an MCP tool) loads Corner Café's
    Connect pair and reads page after page. While it runs, the merchant
    pastes a custom app's token: the API route clears the refresh token, as
    62c8f22 means it to. The run's token then runs out, and it renews the
    pair it loaded."""
    w = world
    await _connect(w, CAFE)
    run = await _LongRead.start(w, monkeypatch)
    assert (await run.page()).items, "page one, with the token the run loaded"
    r = await w.client.put(f"/v1/tenants/{w.cafe.id}/credentials", headers=w.me,
                           json={"connector": "shopify", "field": "access_token", "value": "at-pasted"})
    assert r.status_code == 204, r.text
    assert (await _stored(w))["refresh_token"] == "", "the paste cleared the refresh token"
    run.an_hour_passes()
    await run.page()
    await run.close()
    stored = await _stored(w)
    assert (stored["access_token"], stored["refresh_token"]) == ("at-pasted", ""), (
        f"the read renewed over the pasted token: the vault now holds {stored['access_token']!r} and refresh "
        f"token {stored['refresh_token']!r}, so every later read renews the old Connect pair")


async def test_a_renewal_in_flight_never_sends_one_store_s_refresh_token_to_another_store(world, monkeypatch):
    """The run loads Corner Café's store and reads page after page. While it
    runs, the merchant connects their other store (Connect Shopify again,
    another name). The run's token runs out and it renews Corner Café's
    pair, written beside the other store's name; an hour on, the next read
    renews what the vault then holds."""
    w = world
    await _connect(w, CAFE)
    run = await _LongRead.start(w, monkeypatch)
    assert (await run.page()).items
    await _connect(w, OTHER)
    run.an_hour_passes()
    await run.page()
    await run.close()
    stored = await _stored(w)
    await _expire(w)
    await w.client.post("/v1/shopify/orders/list", headers=w.read, json={"limit": 1})
    misdirected = [(host, form["refresh_token"]) for host, form in w.stores.token_calls
                   if "refresh_token" in form and not form["refresh_token"].startswith(f"rt-{host.split('.')[0]}-")]
    assert stored["shop_domain"] == OTHER
    assert stored["refresh_token"].startswith("rt-harbour-books-") and misdirected == [], (
        f"the vault names {stored['shop_domain']} but holds another store's tokens "
        f"({stored['access_token']!r}, {stored['refresh_token']!r}), and the next renewal sent a store's refresh "
        f"token, with Okwan's client secret, to another store's token endpoint: {misdirected}")


# ── FINDING 3: the read-only check runs once ───────────────────────────

async def test_a_renewed_pair_that_can_write_is_not_kept(world):
    """Connected read-only. Later, Okwan's app gains a write scope in its
    configuration (a mistake, or a managed install's app config) and the
    store approves it: Shopify's next refreshed pair says it can write."""
    w = world
    await _connect(w, CAFE)
    await _expire(w)
    w.stores.scope[CAFE] = "read_orders,read_products,write_orders"
    r = await w.client.post("/v1/shopify/orders/list", headers=w.read, json={"limit": 1})
    stored = await _stored(w)
    kept = stored["access_token"] in w.stores.access[CAFE] and stored["access_token"] != "at-corner-cafe-1"
    assert not (r.status_code == 200 and kept), (
        f"a pair Shopify said can write_orders was stored ({stored['access_token']!r}) and read with ({r.status_code})")


async def test_a_pasted_token_that_can_write_is_not_read_with(world):
    """The fallback: a token from a custom app made before 2026, pasted.
    Every orders read asks Shopify for the token's scopes, and Shopify says
    it can write orders."""
    w = world
    w.stores.seed(CAFE, "shpat-custom", "unused")
    w.stores.scope[CAFE] = "read_orders,read_products,write_orders"
    for field, value in (("shop_domain", CAFE), ("access_token", "shpat-custom")):
        r = await w.client.put(f"/v1/tenants/{w.cafe.id}/credentials", headers=w.me,
                               json={"connector": "shopify", "field": field, "value": value})
        assert r.status_code == 204, r.text
    r = await w.client.post("/v1/shopify/orders/list", headers=w.read, json={"limit": 1})
    assert r.status_code != 200, "Okwan read with a token Shopify had just said can write_orders"


# ── FINDING 4: the operator CLI's typed token is renewed over ──────────

async def test_a_token_the_operator_types_is_not_renewed_over(world, monkeypatch):
    """Support sets a merchant's token with `python -m okwan_vault cred set`."""
    from okwan_vault import cli

    w = world
    await _connect(w, CAFE)
    w.stores.seed(CAFE, "shpat-typed", "unused")

    class _Held:
        def __getattr__(self, name):
            return getattr(w.store, name)

        async def close(self) -> None:
            return None

    async def held():
        return _Held()

    monkeypatch.setattr(cli, "_store", held)
    monkeypatch.setattr(cli.getpass, "getpass", lambda prompt: "shpat-typed")
    await cli.cred_set(w.cafe.id, "shopify", "access_token")
    await _expire(w)  # the old Connect pair's expiry, an hour on
    r = await w.client.post("/v1/shopify/orders/list", headers=w.read, json={"limit": 1})
    stored = await _stored(w)
    assert stored["access_token"] == "shpat-typed" and stored["refresh_token"] == "", (
        f"the typed token was renewed over ({r.status_code}): the vault holds {stored['access_token']!r}, "
        f"refresh token {stored['refresh_token']!r}")


# ── FINDING 5: the local MCP server spends a refresh token it cannot keep

async def test_the_local_mcp_server_keeps_the_pair_it_renews(stores, monkeypatch):
    """`okwan-mcp` with a Connect Shopify pair in its environment
    (OKWAN_SHOPIFY_<FIELD>, the convention, and 62c8f22 loads the optional
    fields from it). The access token has run out; a tool call renews it.
    Then the process restarts, as a local server does."""
    from okwan_mcp import generator

    stores.seed(CAFE, "at-env", "rt-env")
    for field, value in {"SHOP_DOMAIN": CAFE, "ACCESS_TOKEN": "at-env", "REFRESH_TOKEN": "rt-env",
                         "EXPIRES_AT": "0"}.items():
        monkeypatch.setenv(f"OKWAN_SHOPIFY_{field}", value)
    from okwan_shopify.connector import orders

    tool = generator._make_tool_fn(get("shopify"), orders.operations["list"])
    first = await tool(limit=1)
    assert first["items"], first
    oauth._rotated.clear()  # the process restarts
    try:
        await tool(limit=1)
    except Exception as exc:  # noqa: BLE001
        pytest.fail(f"after a restart the store is disconnected: the env's refresh token was spent and its "
                    f"renewed pair kept nowhere ({type(exc).__name__}: {exc})")


# ── FINDING 6: a dead connection holds every tenant's renewal ──────────

async def test_one_tenant_s_dead_connection_does_not_hold_another_tenant_s_renewal(world):
    """Mallory connected their own store, then uninstalled Okwan's app in
    Shopify: its refresh token is refused. Each of Mallory's reads tries a
    refresh, under the lock every tenant's renewal takes. Corner Café's
    token runs out at the same moment."""
    from okwan_vault import READ as READ_SCOPE

    w = world
    await _connect(w, CAFE)
    mallory = await w.store.create_tenant("Mallory")
    evil = "mallory-shop.myshopify.com"
    for name, value in {"shop_domain": evil, "access_token": "at-revoked", "refresh_token": "rt-revoked",
                        "expires_at": "0"}.items():
        await w.store.put_credential(mallory.id, "shopify", name, value)
    mallory_key = {"Authorization": f"Bearer {(await w.store.issue_key(mallory.id, scope=READ_SCOPE))[0]}"}
    w.stores.delay[evil] = 0.2  # Shopify's refusal takes a round trip
    await _expire(w)

    burst = [asyncio.create_task(w.client.post("/v1/shopify/orders/list", headers=mallory_key, json={"limit": 1}))
             for _ in range(15)]
    await asyncio.sleep(0.05)
    started = time.monotonic()
    r = await w.client.post("/v1/shopify/orders/list", headers=w.read, json={"limit": 1})
    waited = time.monotonic() - started
    await asyncio.gather(*burst)
    assert r.status_code == 200, r.text
    refused = sum(1 for host, f in w.stores.token_calls if host == evil and f.get("refresh_token") == "rt-revoked")
    assert waited < 1.0, (
        f"Corner Café's renewal waited {waited:.1f}s behind {refused} refreshes of another tenant's dead "
        "connection, each a round trip to Shopify under one process-wide lock")
