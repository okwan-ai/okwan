"""The attacker's pass over Shopify's webhooks (okwan_api.shopify_webhooks).

Each test here is an attack that worked on ebcfc31: it fails while the
attack works and passes once it is closed. The attacker may own a Shopify
store and make Shopify send Okwan's app genuine, signed webhooks for it
(install and uninstall the app, ask for a customer's data), and may sign up
for Okwan and make merchants; Shopify's signature itself held.

Run on both stores where the store does the deleting.

Every attack failed on ebcfc31 as written and is closed since; each test
stays as a regression test. The fixture's `_connect` now also writes the
record Connect Shopify's callback keeps (which stores an account connected
through Okwan's app): the fix finds a store's accounts there.
1. A redaction stamps each account's record before it deletes; a run, or a
   result kept for reuse, that started reading before the stamp is not kept.
2. The record keeps a store after the account moves to another.
3. A webhook reads that record, never every account.
4. One data request is one ticket, mailed at most five times a day a store.
5. A name typed alone, or with a custom app's token, is not Okwan's app.
6. A delivery is claimed by its id before it is handled.
7. The uninstall deletes only Okwan's own pair (a refresh token).
8. An uninstall from before the connection (Shopify's trigger time) deletes nothing.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import os
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from okwan_api import shopify_webhooks
from okwan_recon import across
from okwan_recon.coverage import Coverage
from okwan_vault import EnvMasterKey, MemoryStore, PostgresStore, new_key
from okwan_vault.accounts import SESSION_PREFIX, new_token

DSN = os.environ.get("OKWAN_VAULT_DATABASE_URL", "")
needs_db = pytest.mark.skipif(not DSN, reason="no vault database configured")

SECRET = "secret-okwan"
CAFE = "corner-cafe.myshopify.com"
OTHER = "harbour-books.myshopify.com"
MOVED = "corner-cafe-2.myshopify.com"
MALLORY = "mallory-dev.myshopify.com"
PATH = "/v1/connectors/shopify/webhooks"
NOW = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)
SHOPIFY_CHECKS = ("rails", "shopify_paypal", "shopify_stripe", "shopify_orders")

# Rows a fake transport returns for the across-rails fold, dated inside its window.
_AT = datetime.now(UTC) - timedelta(days=3)
ROWS = {
    "shopify": [{"name": "#1002", "currency": "USD", "created_at": _AT.isoformat(), "total_price_minor": 99900,
                 "total_received_minor": 99900, "total_refunded_minor": 0, "net_payment_minor": 99900}],
    "paypal": [{"invoice_id": "#1002", "currency": "USD", "initiated_at": _AT.isoformat(),
                "amount_minor": 99900, "fee_minor": -300, "net_minor": 99600}],
    "stripe": [{"order_ref": "#1002", "currency": "usd", "created": int(_AT.timestamp()), "amount": 99900,
                "amount_refunded": 0, "fee_minor": 300, "net_minor": 99600}],
}


def _sign(body: bytes, secret: str = SECRET) -> str:
    return base64.b64encode(hmac.new(secret.encode(), body, hashlib.sha256).digest()).decode()


def _body(topic: str, shop: str = CAFE) -> dict:
    if topic == "app/uninstalled":
        return {"id": 548380009, "name": "Corner Café", "email": "owner@corner.example", "domain": "corner.example",
                "myshopify_domain": shop}
    if topic == "shop/redact":
        return {"shop_id": 954889, "shop_domain": shop}
    if topic == "customers/redact":
        return {"shop_id": 954889, "shop_domain": shop,
                "customer": {"id": 191167, "email": "ada@customer.example", "phone": "555-625-1199"},
                "orders_to_redact": [299938, 280263]}
    return {"shop_id": 954889, "shop_domain": shop, "orders_requested": [299938, 280263],
            "customer": {"id": 191167, "email": "ada@customer.example", "phone": "555-625-1199"},
            "data_request": {"id": 9999}}


class World:
    pass


#: When the fixture's stores were connected: a month before the webhooks.
CONNECTED = datetime.now(UTC) - timedelta(days=30)


async def _connect(store, tenant_id: str, shop: str, token: str = "tok") -> None:
    """What Connect Shopify's callback writes (okwan_shopify.connector.save_tokens):
    the pair, and since the fix, the record that the account connected the
    store through Okwan's app (dated a month back, as a store in use is)."""
    from okwan_shopify.connector import shop_host

    for name, value in {"shop_domain": shop, "access_token": f"at-{token}", "refresh_token": f"rt-{token}",
                        "expires_at": "9999999999"}.items():
        await store.put_credential(tenant_id, "shopify", name, value)
    await store.note_connected_store(tenant_id, "shopify", shop_host(shop), CONNECTED)


async def _session(store, tenant_id: str) -> dict[str, str]:
    full, token_hash = new_token(SESSION_PREFIX)
    await store.create_session(tenant_id, token_hash, datetime.now(UTC) + timedelta(hours=1))
    return {"Authorization": f"Bearer {full}"}


@pytest.fixture(params=["memory", pytest.param("postgres", marks=needs_db)])
async def world(request, monkeypatch):
    from okwan_api.auth import set_store
    from okwan_api.main import app

    monkeypatch.setenv("OKWAN_SHOPIFY_CLIENT_ID", "cid-okwan")
    monkeypatch.setenv("OKWAN_SHOPIFY_CLIENT_SECRET", SECRET)
    monkeypatch.delenv("OKWAN_SUPPORT_ESCALATION_TO", raising=False)
    monkeypatch.setattr(shopify_webhooks, "_handled", {})
    monkeypatch.setattr(shopify_webhooks, "_mailed", {})
    if request.param == "memory":
        store = MemoryStore(EnvMasterKey(new_key()))
    else:
        store = await PostgresStore(DSN, EnvMasterKey(new_key())).connect()
    set_store(store)
    w = World()
    w.store = store
    w.acme = await store.create_tenant("Acme ISV")
    w.roots = [w.acme]
    w.cafe = await store.create_tenant("Corner Café", parent_id=w.acme.id)
    w.books = await store.create_tenant("Harbour Books", parent_id=w.acme.id)
    for tenant, shop in ((w.cafe, CAFE), (w.books, OTHER)):
        await _connect(store, tenant.id, shop, tenant.id)
        await store.put_credential(tenant.id, "stripe", "secret_key", f"sk_test_{tenant.id}")
        await store.put_credential(tenant.id, "paypal", "client_id", f"pp_{tenant.id}")
        await store.put_credential(tenant.id, "paypal", "client_secret", f"pps_{tenant.id}")
        await _results(store, tenant.id)
    w.session = await _session(store, w.acme.id)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://okwan.test") as c:
        w.client = c
        yield w
    if request.param == "postgres":
        for t in w.roots:
            await store.pool.execute("DELETE FROM tenants WHERE id = $1", t.id)
        await store.close()


async def _results(store, tenant_id: str) -> None:
    """A stored run, a decision, a suggestion and an event for a check that
    reads Shopify, and a run of one that does not."""
    for kind, name in (("across", "rails"), ("pair", "stripe_bank")):
        run = await store.add_run(tenant_id, kind=kind, name=name, surface="dashboard", status="ok",
                                  started_at=NOW, finished_at=NOW, summary={"rows": 1},
                                  rows=[{"outcome": "missing", "order": {"ref": "#1002"}, "key": "k1"}], error=None)
        await store.add_decision(tenant_id, kind=kind, name=name, key="k1", status="explained", owner=None,
                                 note="Customer paid by cheque", actor_tenant_id=tenant_id, actor_name="Ada",
                                 credential="session", run_id=run.id, reads_files=False,
                                 idempotency_key=f"idem-{name}", request_hash="h", at=NOW)
        await store.add_suggestion(tenant_id, kind=kind, name=name, key="k1", terms="", run_id=run.id,
                                   reads_files=False, status="explained", note="A note quoting #1002", evidence=[],
                                   confidence="low", model="m", actor_tenant_id=tenant_id, actor_name="Ada",
                                   credential="session", at=NOW)
        await store.add_webhook_events(tenant_id, run.id, [{
            "id": f"evt_{name[:4]}{tenant_id[4:]}", "tenant_id": tenant_id, "type": "open_item.opened",
            "kind": kind, "check_name": name, "item_key": "k1", "reads_files": False, "body": "{}"}], NOW)


async def _shopify_made(w, tenant_id: str) -> dict:
    """What Okwan holds for a tenant that was made from Shopify's data."""
    store = w.store
    runs = sorted({r.name for r in await store.list_runs(tenant_id) if r.name in SHOPIFY_CHECKS})
    decided = [n for n in ("rails",) if await store.decision_history(tenant_id, "across", n, "k1")]
    suggested = [n for n in ("rails",) if await store.suggestions_of(tenant_id, "across", n, "k1")]
    events = await store.webhook_events(tenant_id, after=None, since=NOW - timedelta(days=1), limit=50)
    return {"runs": runs, "decisions": decided, "suggestions": suggested,
            "events": sorted(e.id for e in events if e.id.startswith("evt_rail"))}


NOTHING = {"runs": [], "decisions": [], "suggestions": [], "events": []}


async def _shopify_fields(w, tenant_id: str) -> list[str]:
    return sorted((await w.store.connectors_configured(tenant_id)).get("shopify", []))


async def _send(w, topic: str, body: dict | bytes, *, webhook_id: str = "wh-1",
                headers: dict[str, str] | None = None) -> httpx.Response:
    raw = body if isinstance(body, bytes) else json.dumps(body).encode()
    return await w.client.post(PATH, content=raw, headers={
        "Content-Type": "application/json", "X-Shopify-Topic": topic, "X-Shopify-Hmac-Sha256": _sign(raw),
        "X-Shopify-Shop-Domain": CAFE, "X-Shopify-Webhook-Id": webhook_id, "X-Shopify-API-Version": "2026-07",
        **(headers or {})})


def _fake_rails(monkeypatch, during_shopify_read=None):
    """A fake transport for the across-rails fold; `during_shopify_read` runs
    while the store's orders are being read, as a webhook can arrive while a
    check of several minutes reads Shopify."""
    reads: dict[str, int] = {}

    async def side(ref, resolver, cap, overrides):
        reads[ref.connector] = reads.get(ref.connector, 0) + 1
        if ref.connector == "shopify" and during_shopify_read is not None and reads["shopify"] == 1:
            await during_shopify_read()
        rows = ROWS[ref.connector]
        return rows, Coverage(source=ref.qualified, records=len(rows), cap=cap, truncated=False)

    monkeypatch.setattr(across, "fetch_side", side)
    return reads


# ── 1. A check reading the store while it is redacted is kept after it ─

@pytest.mark.parametrize("topic", ["shop/redact", "customers/redact"])
async def test_a_check_reading_the_store_while_it_is_redacted_is_not_kept_after_the_redaction(
        world, monkeypatch, topic):
    """A check reads the store's orders (5,000 orders, a page at a time at
    Shopify's 2 requests a second, take tens of seconds, and the daily check
    reads every merchant); Shopify's redaction arrives meanwhile and is
    answered 200, so Shopify never sends it again; then the check finishes
    and stores its result, made from the data the store asked to have
    erased, with nothing left to delete it."""
    w = world
    answered = []

    async def redact():
        answered.append(await _send(w, topic, _body(topic), webhook_id=f"wh-race-{topic}"))
        assert await _shopify_made(w, w.cafe.id) == NOTHING, "the redaction itself worked"

    _fake_rails(monkeypatch, redact)
    r = await w.client.post(f"/v1/tenants/{w.cafe.id}/reconciliations/across/rails", headers=w.session)
    assert r.status_code == 200, r.text
    assert answered and answered[0].status_code == 200
    held = await _shopify_made(w, w.cafe.id)
    assert held["runs"] == [], f"a result made from the redacted store's orders was kept after it: {held}"


async def test_sql_does_not_answer_from_a_result_read_before_the_customer_s_redaction(world, monkeypatch):
    """The same race through SQL: the result is also kept whole in memory
    (every order record) for five minutes, and the next `recon.*` query is
    answered from it, made from the store's data as it was before Shopify
    redacted the customer, although the redaction forgot the window."""
    w = world
    key, _ = await w.store.issue_key(w.cafe.id, scope="read")
    auth = {"Authorization": f"Bearer {key}"}

    async def redact():
        r = await _send(w, "customers/redact", _body("customers/redact"), webhook_id="wh-sql")
        assert r.status_code == 200

    reads = _fake_rails(monkeypatch, redact)
    sql = {"sql": "SELECT * FROM recon.across_rails"}
    first = await w.client.post("/v1/query", json=sql, headers=auth)
    assert first.status_code == 200, first.text
    after = await w.client.post("/v1/query", json=sql, headers=auth)
    assert after.status_code == 200, after.text
    reused = after.json()["runs"]["recon.across_rails"]
    assert reused["reused"] is False and reads["shopify"] == 2, \
        f"answered from the run read before the redaction: {reused}"


# ── 2. A redaction misses an account that moved to another store ─────

@pytest.mark.parametrize("path", ["moved", "uninstalled then moved"])
async def test_a_store_s_redaction_reaches_an_account_that_has_since_connected_another_store(world, path):
    """Corner Café's account read corner-cafe for months, then connected its
    new store (or Corner Café removed Okwan's app and the account connected
    the new store within the 48 hours before Shopify's redaction). The old
    store's redaction finds no account naming it, answers 200, and every
    result, decision, note and event made from the old store's data is
    kept for good."""
    from okwan_shopify import connector, oauth

    w = world
    if path == "uninstalled then moved":
        assert (await _send(w, "app/uninstalled", _body("app/uninstalled"), webhook_id="wh-un")).status_code == 200
    await connector.save_tokens(w.cafe.id, oauth.Tokens("at-moved", "rt-moved", 9999999999), MOVED)
    before = await _shopify_made(w, w.cafe.id)
    assert before["runs"] == ["rails"], "results read from corner-cafe before the move"

    r = await _send(w, "shop/redact", _body("shop/redact"), webhook_id="wh-redact")
    assert r.status_code == 200
    held = await _shopify_made(w, w.cafe.id)
    assert held == NOTHING, f"made from corner-cafe's data and kept after its redaction: {held}"


# ── 3. A store's name typed alone counts as a connection to it ────────

async def test_a_store_name_typed_alone_is_not_a_connection_to_that_store(world):
    """Mallory signs up and types Corner Café's store name, nothing else: no
    token, never through Shopify. Corner Café's customer's data request is
    then raised as a ticket on Mallory's account, mailed for her, with the
    store, the request and its orders, and its draft reply addressed to her."""
    w = world
    mallory = await w.store.create_tenant("Mallory")
    w.roots.append(mallory)
    r = await w.client.put(f"/v1/tenants/{mallory.id}/credentials", headers=await _session(w.store, mallory.id),
                           json={"connector": "shopify", "field": "shop_domain", "value": CAFE})
    assert r.status_code == 204, r.text

    r = await _send(w, "customers/data_request", _body("customers/data_request"))
    assert r.status_code == 200
    hers = [t for t in await w.store.list_tickets(500) if t.tenant_id == mallory.id]
    assert hers == [], f"Corner Café's data request raised on an account that only typed its name: {hers[0].summary}"


async def test_one_data_request_is_not_multiplied_by_the_accounts_an_attacker_connects(world, monkeypatch):
    """Mallory connects her own free development store to 40 merchants of her
    account (Connect Shopify, or typing the name), then presses Shopify's
    "Request customer data" once: Okwan raises 40 tickets and sends 40 mails,
    one after another inside the webhook, so one press costs Okwan a mail per
    merchant she made, and enough of them hold the webhook past Shopify's
    five seconds."""
    from okwan_api import mail

    w = world
    sent: list[str] = []

    class Counting:
        async def send_notice(self, to, subject, text, html=None, reply_to=None, headers=None):
            sent.append(subject)

        async def send_verification(self, email, link):
            pass

    monkeypatch.setattr(mail, "_mailer", Counting())
    monkeypatch.setattr(mail, "_overridden", True)
    monkeypatch.setenv("OKWAN_SUPPORT_ESCALATION_TO", "support@okwan.test")
    mallory = await w.store.create_tenant("Mallory ISV")
    w.roots.append(mallory)
    for i in range(40):
        m = await w.store.create_tenant(f"Mallory merchant {i}", parent_id=mallory.id)
        await _connect(w.store, m.id, MALLORY, m.id)

    r = await _send(w, "customers/data_request", _body("customers/data_request", shop=MALLORY), webhook_id="wh-m")
    assert r.status_code == 200
    assert len(sent) <= 1, f"one data request sent {len(sent)} mails to Okwan's support inbox"


async def test_a_webhook_does_not_open_a_transaction_for_every_account_in_okwan(world, monkeypatch):
    """Worse than G34 says (it says the scan grows with Shopify connections):
    `connected_to` asks the store, in a scoped transaction of its own, for
    the connections of every tenant in Okwan, Shopify or not, and opens the
    store name of every Shopify one, whatever its length (a typed name is
    never checked and may be a megabyte). Merchants are free and unlimited
    for a live account, and her own store's webhooks are Mallory's to send
    (install, uninstall, "Request customer data"). Measured locally on
    Postgres: 3,000 merchants holding nothing make one webhook for a store
    nobody connected take 2.7 s; 100 merchants with a 1 MB typed name, 0.8 s
    and 100 MB read from the database. Past Shopify's five seconds every
    store's webhooks fail and are sent again."""
    w = world
    mallory = await w.store.create_tenant("Mallory ISV")
    w.roots.append(mallory)
    idle = {(await w.store.create_tenant(f"Mallory merchant {i}", parent_id=mallory.id)).id for i in range(150)}
    asked: list[str] = []
    real = w.store.connectors_configured

    async def counted(tenant_id):
        asked.append(tenant_id)
        return await real(tenant_id)

    monkeypatch.setattr(w.store, "connectors_configured", counted)
    r = await _send(w, "shop/redact", _body("shop/redact", shop="nobody-here.myshopify.com"), webhook_id="wh-scan")
    assert r.status_code == 200
    touched = idle & set(asked)
    assert not touched, f"one webhook for a store nobody connected read {len(touched)} accounts with no Shopify at all"


# ── 4. Shopify sending a data request again raises it twice ───────────

async def test_shopify_sending_a_data_request_again_while_the_first_is_handled_raises_no_second_ticket(
        world, monkeypatch):
    """Shopify waits five seconds and then sends the delivery again, with the
    same webhook id. The id is remembered only once the first delivery is
    done, so a second that arrives while the first is still mailing is
    raised again, ticket and mail."""
    from okwan_api import support

    w = world
    real = support._notify

    async def slow(e):
        await asyncio.sleep(0.3)  # Resend, or a store connected to several accounts
        return await real(e)

    monkeypatch.setattr(support, "_notify", slow)
    first, again = await asyncio.gather(
        _send(w, "customers/data_request", _body("customers/data_request"), webhook_id="wh-dup"),
        _send(w, "customers/data_request", _body("customers/data_request"), webhook_id="wh-dup"))
    assert first.status_code == 200 and again.status_code == 200
    cafe = [t for t in await w.store.list_tickets(500) if t.tenant_id == w.cafe.id]
    assert len(cafe) == 1, f"one delivery sent twice raised {len(cafe)} tickets"


# ── 5. The uninstall deletes tokens Shopify did not revoke ────────────

async def test_removing_okwan_s_app_keeps_a_token_pasted_from_the_store_s_own_custom_app(world):
    """A second account reads Corner Café with a token pasted from Corner
    Café's own custom app (no refresh token: never Okwan's app). Corner Café
    removes Okwan's app, which revokes Okwan's tokens and nothing of its
    custom app's; Okwan deletes the pasted token too, and that account's
    working connection reads as not connected."""
    w = world
    pasted = await w.store.create_tenant("Corner Café, bookkeeper")
    w.roots.append(pasted)
    session = await _session(w.store, pasted.id)
    for field, value in (("shop_domain", CAFE), ("access_token", "shpat_custom_app_token")):
        r = await w.client.put(f"/v1/tenants/{pasted.id}/credentials", headers=session,
                               json={"connector": "shopify", "field": field, "value": value})
        assert r.status_code == 204, r.text

    r = await _send(w, "app/uninstalled", _body("app/uninstalled"))
    assert r.status_code == 200
    assert await _shopify_fields(w, w.cafe.id) == ["shop_domain"], "Okwan's own tokens for the store are gone"
    assert await _shopify_fields(w, pasted.id) == ["access_token", "shop_domain"], \
        "a custom app's token, which uninstalling Okwan's app does not revoke, was deleted"


async def test_an_uninstall_shopify_sends_again_after_the_store_reconnected_keeps_the_new_tokens(world, monkeypatch):
    """Corner Café removes Okwan's app; Okwan's first answer fails (a
    database blip, or the scan of every connection taking more than
    Shopify's five seconds), so Shopify sends it again over the next hours.
    Meanwhile Corner Café installs Okwan's app again ("uninstall and
    reinstall" is the usual fix). The retried uninstall, from before the
    reinstall, deletes the new tokens: the store reads as not connected
    although it has Okwan's app installed."""
    from okwan_shopify import connector, oauth

    w = world
    removed_at = datetime.now(UTC) - timedelta(hours=2)
    body = {**_body("app/uninstalled"), "updated_at": removed_at.isoformat()}
    headers = {"X-Shopify-Triggered-At": removed_at.isoformat()}
    real = w.store.forget_credentials
    calls = {"n": 0}

    async def blip(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise ConnectionError("the database went away")
        return await real(*args, **kwargs)

    monkeypatch.setattr(w.store, "forget_credentials", blip)
    assert (await _send(w, "app/uninstalled", body, webhook_id="wh-u", headers=headers)).status_code == 500

    # Installed again an hour later: Connect Shopify's callback writes a new pair.
    await connector.save_tokens(w.cafe.id, oauth.Tokens("at-reinstalled", "rt-reinstalled",
                                                         int(datetime.now(UTC).timestamp()) + 3600), CAFE)
    assert (await _send(w, "app/uninstalled", body, webhook_id="wh-u", headers=headers)).status_code == 200
    held = await w.store.credentials_for(w.cafe.id, "shopify", ("access_token", "refresh_token"))
    assert held == {"access_token": "at-reinstalled", "refresh_token": "rt-reinstalled"}, \
        "an uninstall from before the reinstall deleted the reinstalled store's tokens"
