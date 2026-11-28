"""The attacker's pass on Connect Gusto as a navigation (e8502e1), API half.

The dashboard half is apps/dashboard/scripts/connect-navigation-attacks.mjs.

e8502e1 lets a Connect button's start and the system's redirect back act in
the browser's mode *now* (lib/api.ts, `navigation`), with no page saying
which mode it was shown in. So the API is what decides whether a connection
started on one side can be finished on the other, by another account, for
another merchant, or into the sandbox. Each test asserts the safe
behaviour; tests named `test_held_` passed when written and stay as
regression tests. Gusto's token endpoint is httpx's MockTransport and it
records every code it is asked to swap, so "connects nothing" also means
"spent no code".

FINDING (low), failed on e8502e1, fixed since: `connect._pending` held at
most 10,000 started connections for every account together and was emptied
whole when full, and starting one had no limit. Any account (a free
self-serve one) that started 10,000 connections of its own wiped every
other account's connection in flight: their Gusto approval then came back
to "wasn't started here". Now each account keeps at most 20 in flight (its
own oldest goes), a full store refuses a new start rather than emptying,
and starts are limited per account (CONNECT_START).
"""
from __future__ import annotations

import os
import time
from datetime import UTC, datetime, timedelta

import httpx
import okwan_api.main  # noqa: F401  (registers the connectors and declarations)
import pytest
from okwan_api import connect
from okwan_api.auth import set_store
from okwan_core import ConnectorContext
from okwan_gusto import auth as gusto_auth
from okwan_gusto import connector as gusto_connector
from okwan_vault import ADMIN, EnvMasterKey, MemoryStore, PostgresStore, new_key
from okwan_vault.accounts import SESSION_PREFIX, new_token

from tests.test_gusto import COMPANY, PAYROLLS, Gusto, _FakeClient

DSN = os.environ.get("OKWAN_VAULT_DATABASE_URL", "")
needs_db = pytest.mark.skipif(not DSN, reason="no vault database configured")
GUSTO_FIELDS = ("company_uuid", "access_token", "refresh_token", "expires_at")
TEST = {"Okwan-Mode": "test"}


class World:
    pass


async def _session(store, tenant_id: str) -> dict[str, str]:
    full, token_hash = new_token(SESSION_PREFIX)
    await store.create_session(tenant_id, token_hash, datetime.now(UTC) + timedelta(hours=1))
    return {"Authorization": f"Bearer {full}"}


async def _make(store, monkeypatch):
    monkeypatch.setenv("OKWAN_GUSTO_CLIENT_ID", "cid-okwan")
    monkeypatch.setenv("OKWAN_GUSTO_CLIENT_SECRET", "secret-okwan")
    monkeypatch.setenv("OKWAN_DASHBOARD_URL", "https://app.okwan.test")
    monkeypatch.delenv("OKWAN_GUSTO_ENV", raising=False)
    monkeypatch.setattr(gusto_auth, "_rotated", {})
    monkeypatch.setattr(gusto_auth, "_refused", {})
    g = Gusto()
    monkeypatch.setattr(gusto_auth, "transport", httpx.MockTransport(g.handler))

    def factory(connector, credentials):
        return ConnectorContext(client=_FakeClient([PAYROLLS[:1]]), credentials=credentials)

    monkeypatch.setattr(gusto_connector.gusto, "context_factory", factory)
    set_store(store)
    connect._pending.clear()
    w = World()
    w.store, w.gusto = store, g
    w.acme = await store.create_tenant("Acme ISV")
    w.shop = await store.create_tenant("Kofi's Store", parent_id=w.acme.id)
    w.shop2 = await store.create_tenant("Accra Coffee Co.", parent_id=w.acme.id)
    w.other = await store.create_tenant("Other ISV")
    w.admin = (await store.issue_key(w.acme.id, scope=ADMIN))[0]
    w.me = await _session(store, w.acme.id)
    w.stranger = await _session(store, w.other.id)
    return w


async def _sandbox(w):
    r = await w.client.post("/v1/sandbox", headers={"Authorization": f"Bearer {w.admin}"})
    assert r.status_code in (200, 201), r.text
    w.sandbox_id = r.json()["id"]
    m = await w.client.post("/v1/tenants", headers={**w.me, **TEST}, json={"name": "Sandbox café"})
    assert m.status_code == 201 and m.json()["sandbox"] is True, m.text
    w.sandbox_shop = m.json()["id"]
    k = await w.client.post("/v1/sandbox/keys", headers={"Authorization": f"Bearer {w.admin}"}, json={"scope": ADMIN})
    assert k.status_code == 201, k.text
    w.test_key = {"Authorization": f"Bearer {k.json()['secret']}"}


@pytest.fixture(params=["memory", pytest.param("postgres", marks=needs_db)])
async def world(request, monkeypatch):
    if request.param == "memory":
        store = MemoryStore(EnvMasterKey(new_key()))
    else:
        store = await PostgresStore(DSN, EnvMasterKey(new_key())).connect()
    w = await _make(store, monkeypatch)
    from okwan_api.main import app

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://okwan.test") as c:
        w.client = c
        await _sandbox(w)
        yield w
    connect._pending.clear()
    if request.param == "postgres":
        for t in (w.acme, w.other):
            await store.pool.execute("DELETE FROM tenants WHERE id = $1", t.id)
        await store.close()


async def _start(w, tenant_id: str, headers: dict[str, str]) -> str:
    r = await w.client.post(f"/v1/tenants/{tenant_id}/connectors/gusto/authorize", headers=headers)
    assert r.status_code == 200, r.text
    return r.json()["state"]


async def _finish(w, tenant_id: str, state: str, headers: dict[str, str]) -> httpx.Response:
    return await w.client.post(f"/v1/tenants/{tenant_id}/connectors/gusto/callback", headers=headers,
                               json={"code": "code-from-gusto", "state": state})


async def _nothing_connected(w, *tenant_ids: str) -> None:
    for tid in tenant_ids:
        stored = await w.store.credentials_for(tid, "gusto", GUSTO_FIELDS)
        assert not any(stored.values()), f"{tid} holds Gusto tokens"
    assert w.gusto.token_calls == [], "a code was swapped at Gusto"


# ── the browser's mode changed between the start and the return ────────

async def test_held_a_connection_started_live_and_returned_in_test_mode_lands_nowhere(world):
    """Connect Gusto on a live page; another tab switches to Test mode; Gusto
    sends the person back. The dashboard's callback (navigation: true) now
    sends the live merchant's state with Okwan-Mode: test."""
    w = world
    state = await _start(w, w.shop.id, w.me)
    # Back on the live merchant, as the cookie names it: the sandbox can't reach it.
    r = await _finish(w, w.shop.id, state, {**w.me, **TEST})
    assert r.status_code == 404, r.text
    # Or retargeted at the sandbox's own merchant: the state is not the sandbox's.
    r = await _finish(w, w.sandbox_shop, state, {**w.me, **TEST})
    assert r.status_code == 400, r.text
    await _nothing_connected(w, w.shop.id, w.acme.id, w.sandbox_id, w.sandbox_shop)


async def test_held_test_mode_starts_no_connection_on_either_side(world):
    """A Connect start in Test mode (a stale live page clicked after another
    tab switched, or a crafted link) issues no state, for the sandbox or for
    anything live."""
    w = world
    for target, refused in ((w.sandbox_id, 403), (w.sandbox_shop, 403), (w.acme.id, 404), (w.shop.id, 404)):
        r = await w.client.post(f"/v1/tenants/{target}/connectors/gusto/authorize", headers={**w.me, **TEST})
        assert r.status_code == refused, (target, r.status_code, r.text)
        r = await w.client.post(f"/v1/tenants/{target}/connectors/gusto/authorize", headers=w.test_key)
        assert r.status_code == refused, (target, r.status_code, r.text)
    assert connect._pending == {}


async def test_held_a_live_session_starts_no_connection_for_its_sandbox(world):
    """`?tenant=` naming the sandbox or its merchant, from a live page."""
    w = world
    for target in (w.sandbox_id, w.sandbox_shop):
        r = await w.client.post(f"/v1/tenants/{target}/connectors/gusto/authorize", headers=w.me)
        assert r.status_code == 404, (target, r.text)
    assert connect._pending == {}


# ── a crafted okwan_connect cookie, another account, another key ────────

async def test_held_a_crafted_connect_cookie_naming_another_merchant_connects_nothing(world):
    """okwan_connect's `t` is the tenant the callback finishes for. A cookie
    rewritten to name a sibling (or the account itself) with a real state
    started for Kofi's Store connects neither."""
    w = world
    for other in (w.shop2.id, w.acme.id):
        state = await _start(w, w.shop.id, w.me)
        r = await _finish(w, other, state, w.me)
        assert r.status_code == 400, r.text
    await _nothing_connected(w, w.shop.id, w.shop2.id, w.acme.id)


async def test_held_a_state_is_not_finished_by_another_account_or_a_test_key(world):
    """A shared browser signed in as someone else when Gusto sends the person
    back, or the account's own test key: neither finishes the live state."""
    w = world
    state = await _start(w, w.shop.id, w.me)
    assert (await _finish(w, w.shop.id, state, w.stranger)).status_code == 404
    assert (await _finish(w, w.shop.id, state, w.test_key)).status_code == 404
    assert (await _finish(w, w.sandbox_shop, state, w.test_key)).status_code == 400
    await _nothing_connected(w, w.shop.id, w.sandbox_shop, w.other.id)


async def test_held_the_person_s_own_live_connection_still_finishes(world):
    """Ordinary use: started and returned live, by the same account."""
    w = world
    state = await _start(w, w.shop.id, w.me)
    r = await _finish(w, w.shop.id, state, w.me)
    assert r.status_code == 200 and r.json()["connected"] is True, r.text
    stored = await w.store.credentials_for(w.shop.id, "gusto", GUSTO_FIELDS)
    assert stored["company_uuid"] == COMPANY


# ── FINDING: one account empties every account's connections in flight ──

@pytest.fixture
async def memory_world(monkeypatch):
    w = await _make(MemoryStore(EnvMasterKey(new_key())), monkeypatch)
    from okwan_api.main import app

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://okwan.test") as c:
        w.client = c
        yield w
    connect._pending.clear()


async def test_one_account_cannot_empty_every_other_account_s_connection_in_flight(memory_world):
    """Acme's person starts Connect Gusto and is on Gusto's approval page. In
    those minutes another account (any self-serve sign-up) starts
    connections of its own as fast as it can. When Acme's person approves,
    their connection must still finish."""
    w = memory_world
    state = await _start(w, w.shop.id, w.me)
    started = time.monotonic()
    for _ in range(connect._MAX_PENDING):
        r = await w.client.post(f"/v1/tenants/{w.other.id}/connectors/gusto/authorize", headers=w.stranger)
        if r.status_code != 200:  # refused: a limit held
            break
    elapsed = time.monotonic() - started
    r = await _finish(w, w.shop.id, state, w.me)
    assert r.status_code == 200, (
        f"another account's {connect._MAX_PENDING} starts in {elapsed:.0f}s wiped Acme's connection: "
        f"{r.status_code} {r.text}")
