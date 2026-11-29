"""Shopify's webhooks: a store's privacy requests, and the store removing
Okwan's app (okwan_api.shopify_webhooks).

What would fail silently: a webhook nobody signed acted on; a genuine body
relabelled with another topic's header (a customer's data request read as
the store's redaction, which would delete a working connection); a store
named in an unsigned header instead of the signed body; another store's
accounts touched; a check that never read Shopify losing its results; a
customer's email or phone kept in the ticket a data request raises; a
store's tokens left in the vault after it removed the app, or the
connection still reading as connected; a redaction that misses the
decisions, suggestions or events made from the store's data. Run on both
stores where the store does the deleting.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from okwan_api import shopify_webhooks
from okwan_vault import EnvMasterKey, MemoryStore, PostgresStore, new_key

DSN = os.environ.get("OKWAN_VAULT_DATABASE_URL", "")
needs_db = pytest.mark.skipif(not DSN, reason="no vault database configured")

SECRET = "secret-okwan"
CAFE = "corner-cafe.myshopify.com"
OTHER = "harbour-books.myshopify.com"
PATH = "/v1/connectors/shopify/webhooks"
SHOP_FIELDS = ("shop_domain", "access_token", "refresh_token", "expires_at")
NOW = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)


def _sign(body: bytes, secret: str = SECRET) -> str:
    return base64.b64encode(hmac.new(secret.encode(), body, hashlib.sha256).digest()).decode()


def _body(topic: str, shop: str = CAFE) -> dict:
    """Bodies shaped as Shopify documents them."""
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
    w.cafe = await store.create_tenant("Corner Café", parent_id=w.acme.id)
    w.twin = await store.create_tenant("Corner Café, second account")
    w.books = await store.create_tenant("Harbour Books", parent_id=w.acme.id)
    from okwan_shopify.connector import shop_host

    for tenant, shop in ((w.cafe, CAFE), (w.twin, "Corner-Cafe.myshopify.com"), (w.books, OTHER)):
        # What Connect Shopify's callback writes: the pair, and the record
        # that this account connected the store through Okwan's app.
        for name, value in {"shop_domain": shop, "access_token": f"at-{tenant.id}", "refresh_token": f"rt-{tenant.id}",
                            "expires_at": "9999999999"}.items():
            await store.put_credential(tenant.id, "shopify", name, value)
        await store.note_connected_store(tenant.id, "shopify", shop_host(shop), NOW - timedelta(days=30))
        await store.put_credential(tenant.id, "stripe", "secret_key", f"sk_test_{tenant.id}")
        await _results(store, tenant.id)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://okwan.test") as c:
        w.client = c
        yield w
    if request.param == "postgres":
        for t in (w.acme, w.twin):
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


async def _held(w, tenant_id: str) -> dict:
    """What Okwan holds for a tenant: Shopify's fields, the checks with runs,
    decisions, suggestions and events."""
    store = w.store
    decided, suggested = [], []
    for kind, name in (("across", "rails"), ("pair", "stripe_bank")):
        if await store.decision_history(tenant_id, kind, name, "k1"):
            decided.append(name)
        if await store.suggestions_of(tenant_id, kind, name, "k1"):
            suggested.append(name)
    events = await store.webhook_events(tenant_id, after=None, since=NOW - timedelta(days=1), limit=50)
    return {
        "shopify": sorted((await store.connectors_configured(tenant_id)).get("shopify", [])),
        "runs": sorted({r.name for r in await store.list_runs(tenant_id)}),
        "decisions": decided,
        "suggestions": suggested,
        # Each seeded event's id names its check (`_results`).
        "events": sorted({{"rail": "rails", "stri": "stripe_bank"}[e.id[4:8]] for e in events}),
    }


ALL = {"shopify": sorted(SHOP_FIELDS), "runs": ["rails", "stripe_bank"], "decisions": ["rails", "stripe_bank"],
       "suggestions": ["rails", "stripe_bank"], "events": ["rails", "stripe_bank"]}


async def _send(w, topic: str, body: dict | bytes, *, secret: str = SECRET, header_topic: str | None = None,
                webhook_id: str = "wh-1", signature: str | None = None) -> httpx.Response:
    raw = body if isinstance(body, bytes) else json.dumps(body).encode()
    return await w.client.post(PATH, content=raw, headers={
        "Content-Type": "application/json", "X-Shopify-Topic": header_topic or topic,
        "X-Shopify-Hmac-Sha256": signature if signature is not None else _sign(raw, secret),
        "X-Shopify-Shop-Domain": CAFE, "X-Shopify-Webhook-Id": webhook_id, "X-Shopify-API-Version": "2026-07"})


# ── the signature ─────────────────────────────────────────────────────

@pytest.mark.parametrize("how", ["another app's secret", "no signature", "a signature of another body", "garbage"])
async def test_a_webhook_shopify_did_not_sign_is_refused_with_401_and_changes_nothing(world, how):
    w = world
    body = json.dumps(_body("shop/redact")).encode()
    signature = {"another app's secret": _sign(body, "someone-else"), "no signature": "",
                 "a signature of another body": _sign(b"{}"), "garbage": "not base64 at all"}[how]
    r = await _send(w, "shop/redact", body, signature=signature)
    assert r.status_code == 401
    assert await _held(w, w.cafe.id) == ALL


async def test_without_okwan_s_shopify_app_on_the_server_nothing_is_accepted(world, monkeypatch):
    w = world
    monkeypatch.delenv("OKWAN_SHOPIFY_CLIENT_SECRET")
    r = await _send(w, "shop/redact", _body("shop/redact"))
    assert r.status_code == 401
    assert await _held(w, w.cafe.id) == ALL


# ── what each topic does ──────────────────────────────────────────────

async def test_app_uninstalled_deletes_the_store_s_tokens_for_every_account_connected_to_it(world):
    w = world
    r = await _send(w, "app/uninstalled", _body("app/uninstalled"))
    assert r.status_code == 200, r.text
    for tenant in (w.cafe, w.twin):
        held = await _held(w, tenant.id)
        assert held["shopify"] == ["shop_domain"], "the tokens are gone; the store's name stays for its redaction"
        assert {k: v for k, v in held.items() if k != "shopify"} == {k: v for k, v in ALL.items() if k != "shopify"}
        assert (await w.store.credentials_for(tenant.id, "stripe", ("secret_key",)))["secret_key"], "Stripe is kept"
    assert await _held(w, w.books.id) == ALL, "another store's account is untouched"


async def test_shop_redact_deletes_the_connection_and_everything_made_from_the_store(world):
    w = world
    r = await _send(w, "shop/redact", _body("shop/redact"))
    assert r.status_code == 200, r.text
    for tenant in (w.cafe, w.twin):
        held = await _held(w, tenant.id)
        assert held == {"shopify": [], "runs": ["stripe_bank"], "decisions": ["stripe_bank"],
                        "suggestions": ["stripe_bank"], "events": ["stripe_bank"]}, held
    assert await _held(w, w.books.id) == ALL


async def test_shop_redact_after_uninstall_still_finds_the_account(world):
    w = world
    assert (await _send(w, "app/uninstalled", _body("app/uninstalled"), webhook_id="wh-a")).status_code == 200
    assert (await _send(w, "shop/redact", _body("shop/redact"), webhook_id="wh-b")).status_code == 200
    held = await _held(w, w.cafe.id)
    assert held["shopify"] == [] and held["runs"] == ["stripe_bank"]


async def test_customers_redact_deletes_what_was_made_from_the_store_and_keeps_the_connection(world):
    w = world
    r = await _send(w, "customers/redact", _body("customers/redact"))
    assert r.status_code == 200, r.text
    held = await _held(w, w.cafe.id)
    assert held == {"shopify": sorted(SHOP_FIELDS), "runs": ["stripe_bank"], "decisions": ["stripe_bank"],
                    "suggestions": ["stripe_bank"], "events": ["stripe_bank"]}, held
    assert await _held(w, w.books.id) == ALL


async def test_a_data_request_raises_a_ticket_without_the_customer_s_details(world):
    w = world
    r = await _send(w, "customers/data_request", _body("customers/data_request"))
    assert r.status_code == 200, r.text
    tickets = [t for t in await w.store.list_tickets() if t.tenant_id in (w.cafe.id, w.twin.id)]
    assert len(tickets) == 1, "one request, one ticket, naming every account it concerns"
    text = json.dumps({"summary": tickets[0].summary, "brief": tickets[0].brief}, ensure_ascii=False)
    assert CAFE in text and "9999" in text and "299938" in text
    assert w.cafe.name in text and w.twin.name in text
    assert "ada@customer.example" not in text and "555-625-1199" not in text and "191167" not in text
    assert await _held(w, w.cafe.id) == ALL, "a data request deletes nothing"
    # Shopify sending the same delivery again raises no second ticket.
    await _send(w, "customers/data_request", _body("customers/data_request"))
    again = [t for t in await w.store.list_tickets() if t.tenant_id in (w.cafe.id, w.twin.id)]
    assert len(again) == len(tickets)


async def test_a_store_no_account_connected_is_acknowledged_and_changes_nothing(world):
    w = world
    for topic in shopify_webhooks.TOPICS:
        r = await _send(w, topic, _body(topic, shop="nobody-here.myshopify.com"), webhook_id=f"x-{topic}")
        assert r.status_code == 200
    for tenant in (w.cafe, w.twin, w.books):
        assert await _held(w, tenant.id) == ALL


# ── what is trusted: the signed body, not the headers ─────────────────

@pytest.mark.parametrize("genuine,relabelled", [
    ("customers/data_request", "shop/redact"),
    ("customers/data_request", "customers/redact"),
    ("customers/redact", "shop/redact"),
    ("app/uninstalled", "shop/redact"),
    ("shop/redact", "app/uninstalled"),
    ("customers/data_request", "app/uninstalled"),
])
async def test_a_genuine_body_under_another_topic_s_header_does_nothing(world, genuine, relabelled):
    w = world
    r = await _send(w, genuine, _body(genuine), header_topic=relabelled)
    assert r.status_code == 200
    assert await _held(w, w.cafe.id) == ALL
    assert [t for t in await w.store.list_tickets() if t.tenant_id == w.cafe.id] == []


async def test_the_store_is_the_one_the_signed_body_names_not_the_header(world):
    """Harbour Books' genuine redaction, sent with Corner Café in the
    unsigned store header: Harbour Books' account is redacted, not Corner
    Café's."""
    w = world
    raw = json.dumps(_body("shop/redact", shop=OTHER)).encode()
    r = await _send(w, "shop/redact", raw)
    assert r.status_code == 200
    assert await _held(w, w.cafe.id) == ALL
    assert (await _held(w, w.books.id))["runs"] == ["stripe_bank"]


@pytest.mark.parametrize("body", [b"not json", b"[]", b"{}", json.dumps({"shop_domain": "evil.test"}).encode(),
                                  json.dumps({"shop_id": 1, "shop_domain": "corner-cafe.myshopify.com.evil.test"}).encode()])
async def test_a_signed_body_that_is_not_one_this_reads_is_acknowledged_and_changes_nothing(world, body):
    w = world
    r = await _send(w, "shop/redact", body)
    assert r.status_code == 200
    assert await _held(w, w.cafe.id) == ALL


async def test_another_topic_is_acknowledged(world):
    w = world
    r = await _send(w, "orders/create", {"id": 1, "shop_domain": CAFE})
    assert r.status_code == 200
    assert await _held(w, w.cafe.id) == ALL


async def test_a_failure_answers_500_so_shopify_sends_it_again(world, monkeypatch, caplog):
    w = world

    async def broken(tenant_id, names):
        raise RuntimeError("the database went away")

    monkeypatch.setattr(w.store, "forget_checks", broken)
    with caplog.at_level("ERROR", logger="okwan_api.shopify_webhooks"):
        r = await _send(w, "customers/redact", _body("customers/redact"))
    assert r.status_code == 500
    logged = " ".join(rec.getMessage() for rec in caplog.records)
    assert "customers/redact" in logged and "ada@customer.example" not in logged


# ── the checks that read Shopify ──────────────────────────────────────

def test_what_a_redaction_deletes_is_every_check_that_reads_shopify_and_no_other():
    from okwan_api.runs import checks_reading

    named = checks_reading("shopify")
    assert {"rails", "shopify_paypal", "shopify_stripe"} <= set(named)
    assert "stripe_bank" not in named and all("gusto" not in n for n in named)


async def test_a_typed_token_deletes_the_connect_fields_rather_than_emptying_them(world):
    """So a connection holds no empty field that reads as stored."""
    w = world
    from okwan_vault.accounts import SESSION_PREFIX, new_token

    full, token_hash = new_token(SESSION_PREFIX)
    await w.store.create_session(w.acme.id, token_hash, datetime.now(UTC) + timedelta(hours=1))
    r = await w.client.put(f"/v1/tenants/{w.cafe.id}/credentials", headers={"Authorization": f"Bearer {full}"},
                           json={"connector": "shopify", "field": "access_token", "value": "at-pasted"})
    assert r.status_code == 204, r.text
    assert (await _held(w, w.cafe.id))["shopify"] == ["access_token", "shop_domain"]
