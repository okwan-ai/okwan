"""The attacker's pass on Test mode's sample store (87d5111): a sandbox's
Shopify, PayPal and Stripe read as a fixed week (okwan_recon.sample), carried
by one mark on the sandbox's credential resolver (okwan_vault.resolver_for,
`sample=tenant.sandbox`) and read in fetch_side and in the SQL catalog's
credential check.

Each test asserts the safe behaviour. The ones under "Findings" failed on the
attacked commit; the ones under "Held" passed and stay as regression tests.
Both stores, through tests/test_sandbox.py's `world`.
"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from okwan_api import schedule
from okwan_api import webhooks as wh
from okwan_api.recon_reuse import cache
from okwan_core import OkwanError
from okwan_recon import fetch, sample
from okwan_recon.registry import get_across
from okwan_vault import ADMIN, READ
from okwan_vault.accounts import SESSION_PREFIX, new_token

from tests.test_sandbox import (  # noqa: F401  (a fixture)
    _auth,
    _open,
    _plant,
    _sandbox,
    _test_key,
    world,
)
from tests.test_webhooks import HOST, _verify, receiver  # noqa: F401  (a fixture)

TEST = {"Okwan-Mode": "test"}
RAILS = frozenset(sample.CONNECTORS)
#: The sample week's order names: none may ever reach a live tenant.
WEEK = frozenset(name for name, *_ in sample.WEEK)
#: The pairs whose both sides a sandbox reads as the week.
SAMPLE_PAIRS = ("shopify_paypal", "shopify_stripe")
LIVE_CREDS = {
    ("shopify", "access_token"): "shpat_live_x", ("shopify", "shop_domain"): "kofi.myshopify.com",
    ("paypal", "client_id"): "live_client", ("paypal", "client_secret"): "live_secret",
    ("stripe", "secret_key"): "sk_live_x",
}


def _ctx(key: str, **headers: str) -> SimpleNamespace:
    """A hosted MCP tool call's context, as the HTTP transport hands it."""
    return SimpleNamespace(headers={"authorization": f"Bearer {key}", **headers})


def _tool(name: str):
    from okwan_query.mcp_http import build_server

    return build_server()._tool_manager.get_tool(name).fn


async def _session(w):
    full, token_hash = new_token(SESSION_PREFIX)
    await w.store.create_session(w.acme.id, token_hash, datetime.now(UTC) + timedelta(hours=1))
    return full


async def _sample_merchant(w):
    """The sandbox, an admin test key for it, and a merchant made in it."""
    made = await _sandbox(w)
    key = (await _test_key(w))["secret"]
    r = await w.client.post("/v1/tenants", headers=_auth(key), json={"name": "Sample Café"})
    assert r.status_code == 201, r.text
    return made, key, r.json()


class Rails:
    """Every read of a rail: `fetch.get_connector` for Shopify, PayPal or
    Stripe is recorded and refused before anything leaves the process, and
    every read of the sample week is recorded too."""

    def __init__(self, monkeypatch) -> None:
        self.asked: list[str] = []
        self.sampled: list[str] = []
        real_get, real_side = fetch.get_connector, sample.side

        def get(name):
            if name in RAILS:
                self.asked.append(name)
                raise OkwanError(f"the test stopped a read of {name}")
            return real_get(name)

        def side(ref, *a, **kw):
            self.sampled.append(ref.connector)
            return real_side(ref, *a, **kw)

        monkeypatch.setattr(fetch, "get_connector", get)
        monkeypatch.setattr(sample, "side", side)


def _weekly(body) -> bool:
    """Whether a response carries any of the sample week's orders."""
    return any(name in str(body) for name in WEEK)


# ═══ Findings: these failed on the attacked commit ═══════════════════════════


async def test_f1_the_listing_says_the_sample_pairs_run_as_they_do(world):  # noqa: F811
    """FINDING (low). In a sandbox, `GET /v1/reconciliations` and the hosted
    MCP's `okwan_list_reconciliations` say Shopify against PayPal and Shopify
    against Stripe cannot run, and name Shopify, PayPal and Stripe
    credentials as missing (credentials the sandbox refuses to store), while
    running either returns the sample week with 200, and the across-rails fold
    made of the same two pairs is listed as runnable. The listing reads the
    resolver directly (okwan_api.status.recon_status), not through the mark
    fetch_side and the SQL catalog read."""
    w = world
    _, key, merchant = await _sample_merchant(w)
    mkey = (await w.client.post(f"/v1/tenants/{merchant['id']}/keys", headers=_auth(key),
                                json={"scope": "read"})).json()["secret"]
    listed = {x["name"]: x["status"] for x in
              (await w.client.get("/v1/reconciliations", headers=_auth(mkey))).json()["data"]}
    mcp = await _tool("okwan_list_reconciliations")(ctx=_ctx(mkey))
    mcp_pairs = {x["name"]: x for x in mcp["reconciliations"]}
    assert {x["name"]: x["runnable"] for x in mcp["across"]}["rails"] is True
    for name in SAMPLE_PAIRS:
        ran = await w.client.get(f"/v1/reconciliations/{name}", headers=_auth(mkey))
        assert ran.status_code == 200 and ran.json()["summary"]["coverage"]["left"]["records"] == 8, ran.text
        assert listed[name]["runnable"] is True and listed[name]["missing_credentials"] == [], (name, listed[name])
        assert mcp_pairs[name]["runnable"] is True and mcp_pairs[name]["missing_credentials"] == [], (
            name, mcp_pairs[name])


# ═══ Held: these passed on the attacked commit ═══════════════════════════════


async def test_a_live_key_asking_for_test_mode_never_reads_the_sample(world, monkeypatch):  # noqa: F811
    """A live key sent with `Okwan-Mode: test` is refused on every surface
    that reads the week, never moved into the sandbox, never served it."""
    w = world
    await _sample_merchant(w)
    rails = Rails(monkeypatch)
    for method, path, body in (
        ("GET", "/v1/reconciliations/across/rails", None),
        ("GET", "/v1/reconciliations/shopify_paypal", None),
        ("POST", "/v1/query", {"sql": "SELECT count(*) AS n FROM shopify.orders"}),
        ("POST", f"/v1/tenants/{w.shop.id}/reconciliations/across/rails", None),
    ):
        for key in (w.admin, w.read, w.shop_admin):
            r = await w.client.request(method, path, headers={**_auth(key), **TEST}, json=body)
            assert r.status_code == 400 and not _weekly(r.text), (method, path, r.status_code, r.text)
    for tool, args in (("okwan_reconcile", {"name": "rails"}), ("okwan_query", {"sql": "SELECT * FROM shopify.orders"}),
                       ("okwan_list_reconciliations", {}), ("okwan_describe_tables", {})):
        out = await _tool(tool)(ctx=_ctx(w.read, **{"okwan-mode": "test"}), **args)
        assert "error" in out and not _weekly(out), (tool, out)
    assert rails.sampled == [] and rails.asked == []


async def test_a_live_tenant_reads_its_rails_never_the_sample_on_every_surface(world, monkeypatch):  # noqa: F811
    """A live merchant with Shopify, PayPal and Stripe stored, and its account
    with a sandbox beside it: every surface that runs the check goes to the
    rails (stopped here before the network) and never to the week."""
    w = world
    await _sample_merchant(w)
    for (connector, field), value in LIVE_CREDS.items():
        await w.store.put_credential(w.shop.id, connector, field, value)
    rails = Rails(monkeypatch)
    session = await _session(w)
    outs = [
        await w.client.post(f"/v1/tenants/{w.shop.id}/reconciliations/across/rails", headers=_auth(w.admin)),
        await w.client.post(f"/v1/tenants/{w.shop.id}/reconciliations/across/rails", headers=_auth(session)),
        await w.client.post(f"/v1/tenants/{w.shop.id}/reconciliations/shopify_stripe", headers=_auth(session)),
        await w.client.get("/v1/reconciliations/across/rails", headers=_auth(w.shop_admin)),
        await w.client.get("/v1/reconciliations/shopify_paypal", headers=_auth(w.shop_admin)),
        await w.client.post("/v1/query", headers=_auth(w.shop_admin),
                            json={"sql": "SELECT count(*) AS n FROM shopify.orders", "fresh": True}),
        await w.client.post("/v1/query", headers=_auth(w.shop_admin),
                            json={"sql": "SELECT count(*) AS n FROM recon.across_rails", "fresh": True}),
    ]
    for r in outs:
        assert r.status_code == 502 and not _weekly(r.text), (r.request.url, r.status_code, r.text)
    for tool, args in (("okwan_reconcile", {"name": "rails"}), ("okwan_reconcile", {"name": "shopify_stripe"}),
                       ("okwan_query", {"sql": "SELECT count(*) AS n FROM stripe.charges", "fresh": True})):
        out = await _tool(tool)(ctx=_ctx(w.shop_admin), **args)
        assert "error" in out and "stopped a read" in out["error"] and not _weekly(out), (tool, out)
    assert rails.sampled == [], rails.sampled
    # Each run stops at its first rail (the ledger, Shopify, then Stripe on
    # SQL's charges): the rails were asked, never the week.
    assert {"shopify", "stripe"} <= set(rails.asked) <= RAILS, rails.asked
    # And with nothing stored, the account itself finds no credential; the
    # SQL catalog says so rather than offering the week.
    monkeypatch.undo()
    tables = {t["name"]: t for t in (await w.client.get("/v1/query/tables", headers=_auth(w.read))).json()["tables"]}
    for name in ("shopify.orders", "paypal.transactions", "stripe.charges", "stripe.customers"):
        assert tables[name]["queryable"] is False, tables[name]
    r = await w.client.get("/v1/reconciliations/across/rails", headers=_auth(w.read))
    assert r.status_code == 401 and not _weekly(r.text)


async def test_a_sandbox_never_calls_a_rail_on_any_surface(world, monkeypatch):  # noqa: F811
    """With a credential planted past every route, a sandbox's every read of
    Shopify, PayPal or Stripe is the week or nothing: REST, the dashboard's
    runs, SQL over every table of the three, the hosted MCP, and the
    connectors' own REST routes, which find no credential."""
    w = world
    made, key, merchant = await _sample_merchant(w)
    await _plant(w, merchant["id"])
    await _plant(w, made["id"])
    rails = Rails(monkeypatch)
    mkey = (await w.client.post(f"/v1/tenants/{merchant['id']}/keys", headers=_auth(key),
                                json={"scope": "admin"})).json()["secret"]
    session = await _session(w)
    for r in (
        await w.client.post(f"/v1/tenants/{merchant['id']}/reconciliations/across/rails", headers=_auth(key)),
        await w.client.post(f"/v1/tenants/{merchant['id']}/reconciliations/across/rails",
                            headers={**_auth(session), **TEST}),
        await w.client.get("/v1/reconciliations/across/rails", headers=_auth(mkey)),
        await w.client.get("/v1/reconciliations/shopify_stripe", headers=_auth(mkey)),
        await w.client.get("/v1/reconciliations/shopify_paypal", headers=_auth(key)),
    ):
        assert r.status_code == 200, (r.request.url, r.text)
    every = [t for t in (await w.client.get("/v1/query/tables", headers=_auth(mkey))).json()["tables"]
             if t["name"].split(".")[0] in RAILS]
    assert every and all(t["queryable"] for t in every)
    for t in every:
        r = await w.client.post("/v1/query", headers=_auth(mkey), json={"sql": f"SELECT * FROM {t['name']}"})
        assert r.status_code == 200, (t["name"], r.text)
    r = await w.client.post("/v1/query", headers=_auth(mkey),
                            json={"sql": "SELECT count(*) AS n FROM recon.across_rails", "fresh": True})
    assert r.status_code == 200, r.text
    for tool, args in (("okwan_reconcile", {"name": "rails"}), ("okwan_reconcile", {"name": "shopify_paypal"}),
                       ("okwan_query", {"sql": "SELECT count(*) AS n FROM paypal.transactions"})):
        out = await _tool(tool)(ctx=_ctx(mkey), **args)
        assert "error" not in out, (tool, out)
    # The connectors' own routes read the vault, which holds nothing for a
    # sandbox whatever was planted: no credential, no call.
    for path in ("/v1/stripe/charges/list", "/v1/stripe/customers/list", "/v1/paypal/transactions/list",
                 "/v1/shopify/orders/list"):
        r = await w.client.post(path, headers=_auth(mkey), json={})
        assert r.status_code in (401, 422) and "sk_test_planted" not in r.text, (path, r.status_code, r.text)
    assert rails.asked == [], rails.asked
    assert set(rails.sampled) == RAILS


async def test_routes_that_refuse_never_reach_the_week(world):  # noqa: F811
    """A read key runs nothing on a dashboard route, a merchant's key never
    reaches the sandbox above it, a live key or a live session never reaches
    a sandbox merchant, and a Test mode session never reaches a live one."""
    w = world
    made, key, merchant = await _sample_merchant(w)
    read = (await _test_key(w, READ))["secret"]
    madmin = (await w.client.post(f"/v1/tenants/{merchant['id']}/keys", headers=_auth(key),
                                  json={"scope": "admin"})).json()["secret"]
    session = await _session(w)
    across = "/v1/tenants/{}/reconciliations/across/rails"
    for headers, target, status in (
        (_auth(read), merchant["id"], 403),
        (_auth(madmin), made["id"], 404),
        (_auth(w.admin), merchant["id"], 404),
        (_auth(w.admin), made["id"], 404),
        (_auth(session), merchant["id"], 404),
        ({**_auth(session), **TEST}, w.shop.id, 404),
        ({**_auth(session), **TEST}, w.acme.id, 404),
        (_auth(key), w.shop.id, 404),
    ):
        r = await w.client.post(across.format(target), headers=headers)
        assert r.status_code == status and not _weekly(r.text), (target, status, r.status_code, r.text)
    # Nothing was stored anywhere by any of them.
    for tid in (made["id"], merchant["id"], w.shop.id, w.acme.id):
        assert await w.store.list_runs(tid, None, 5) == [], tid


async def test_the_weeks_results_stay_in_the_sandbox(world, receiver):  # noqa: F811
    """What the week finds is the sandbox's: its runs, open items, events and
    allowance. None of it reaches the live account's open items, stored runs,
    webhooks or plan, by any surface that runs the check."""
    from okwan_vault.usage import quota

    w = world
    made, key, merchant = await _sample_merchant(w)
    mkey = (await w.client.post(f"/v1/tenants/{merchant['id']}/keys", headers=_auth(key),
                                json={"scope": "admin"})).json()["secret"]
    live_hook = (await w.client.post("/v1/webhooks", headers=_auth(w.admin),
                                     json={"url": f"https://{HOST}/live"})).json()
    test_hook = (await w.client.post("/v1/webhooks", headers=_auth(key),
                                     json={"url": f"https://{HOST}/test"})).json()
    used = (await quota(w.store, w.acme.id)).used
    session = await _session(w)
    assert (await w.client.post(f"/v1/tenants/{merchant['id']}/reconciliations/across/rails",
                                headers={**_auth(session), **TEST})).status_code == 200
    assert (await w.client.get("/v1/reconciliations/across/rails", headers=_auth(mkey))).status_code == 200
    assert (await w.client.post("/v1/query", headers=_auth(mkey),
                                json={"sql": "SELECT * FROM recon.shopify_stripe"})).status_code == 200
    out = await _tool("okwan_reconcile")(ctx=_ctx(mkey), name="shopify_paypal")
    assert "error" not in out
    assert {i["order_ref"] for i in await _open(w, key)} & WEEK
    # Live: nothing of it.
    assert not _weekly(await _open(w, w.read))
    latest = (await w.client.get(f"/v1/tenants/{w.acme.id}/runs/latest", headers=_auth(w.admin))).json()["data"]
    assert set(latest) <= {w.acme.id, w.shop.id} and not _weekly(latest)
    for tid in (w.acme.id, w.shop.id):
        assert await w.store.list_runs(tid, None, 5) == [], tid
    assert (await quota(w.store, w.acme.id)).used == used
    await wh.deliver_due()
    by_path: dict[str, list] = {}
    for req in receiver.requests:
        by_path.setdefault(req["path"], []).append(req)
    assert "/live" not in by_path, by_path.get("/live")
    bodies = [_verify(test_hook["secret"], r) for r in by_path.get("/test", [])]
    assert bodies and all(b["sandbox"] is True and b["account"] in (made["id"], merchant["id"]) for b in bodies)
    assert live_hook["id"] != test_hook["id"]


async def test_sql_reuse_never_answers_one_mode_with_the_others_run(world):  # noqa: F811
    """A sandbox's SQL run of the fold is kept for reuse under its own id
    only: a live tenant's query of the same table, in the reuse window, is
    read for itself (here: no credential), never answered from the week;
    and a live tenant's kept run is never a sandbox's answer."""
    w = world
    made, key, merchant = await _sample_merchant(w)
    spec = get_across("rails")
    r = await w.client.post("/v1/query", headers=_auth(key), json={"sql": "SELECT count(*) AS n FROM recon.across_rails"})
    assert r.status_code == 200, r.text
    assert cache.get(made["id"], spec) is not None
    for k in (w.read, w.shop_admin):
        r = await w.client.post("/v1/query", headers=_auth(k), json={"sql": "SELECT * FROM recon.across_rails"})
        assert r.status_code == 401 and not _weekly(r.text), r.text
    assert cache.get(w.acme.id, spec) is None and cache.get(w.shop.id, spec) is None
    # A live merchant's run kept for reuse is its own; the sandbox merchant
    # beside it still reads the week.
    marker = SimpleNamespace(rows=list, summary={})
    cache.put(w.shop.id, spec, marker, "run_live")
    mkey = (await w.client.post(f"/v1/tenants/{merchant['id']}/keys", headers=_auth(key),
                                json={"scope": "read"})).json()["secret"]
    r = await w.client.post("/v1/query", headers=_auth(mkey), json={"sql": "SELECT * FROM recon.across_rails"})
    assert r.status_code == 200 and _weekly(r.text) and "run_live" not in r.text, r.text


async def test_the_daily_check_never_runs_a_sandbox(world, monkeypatch):  # noqa: F811
    """Even if a sandbox's merchants counted as ready and its account asked
    for daily checks, the round never runs one: a sandbox has no daily
    check, so the week never reaches the daily mail."""
    w = world
    made, _key, merchant = await _sample_merchant(w)
    await w.store.set_notify(made["id"], daily_checks=True)
    checked: list[str] = []

    async def _check(tenant, spec, now):
        checked.append(tenant.id)
        return True

    monkeypatch.setattr(schedule, "_check", _check)
    monkeypatch.setattr(schedule, "ready", lambda need, configured: True)
    await schedule.run_due(datetime.now(UTC))
    assert made["id"] not in checked and merchant["id"] not in checked, checked
    assert w.shop.id in checked


async def test_a_sandboxs_files_still_read_as_files(world):  # noqa: F811
    """The mark changes Shopify, PayPal and Stripe only: a sandbox's uploaded
    sample files still read, and check, as files, on REST and SQL."""
    w = world
    made, key, merchant = await _sample_merchant(w)
    for tid in (made["id"], merchant["id"]):
        r = await w.client.post(f"/v1/tenants/{tid}/reconciliations/batches_deposits", headers=_auth(key))
        assert r.status_code == 200, r.text
        refs = {row.get("left_ref") or row.get("right_ref") for row in r.json()["data"]}
        assert r.json()["summary"]["unmatched_left"] >= 1 and r.json()["summary"]["unmatched_right"] >= 1, r.json()
        assert not refs & WEEK
    r = await w.client.post("/v1/query", headers=_auth(key),
                            json={"sql": "SELECT count(*) AS n FROM files.bank_deposits"})
    assert r.status_code == 200 and r.json()["rows"][0]["n"] > 0, r.text
    r = await w.client.post("/v1/query", headers=_auth(key), json={"sql": "SELECT * FROM recon.batches_deposits"})
    assert r.status_code == 200 and r.json()["row_count"] > 0, r.text


@pytest.mark.parametrize("scope", [ADMIN, READ])
async def test_a_test_key_reads_the_week_and_a_live_key_of_the_same_account_does_not(world, scope):  # noqa: F811
    """The same account, both kinds of key, side by side in one process: the
    test key's answer is the week, the live key's is its own."""
    w = world
    await _sandbox(w)
    test = (await _test_key(w, scope))["secret"]
    live = (await w.client.post(f"/v1/tenants/{w.acme.id}/keys", headers=_auth(w.admin),
                                json={"scope": scope})).json()["secret"]
    a = await w.client.get("/v1/reconciliations/across/rails", headers=_auth(test))
    b = await w.client.get("/v1/reconciliations/across/rails", headers=_auth(live))
    c = await w.client.get("/v1/reconciliations/across/rails", headers=_auth(test))
    assert a.status_code == c.status_code == 200 and _weekly(a.text)
    assert b.status_code == 401 and not _weekly(b.text)
