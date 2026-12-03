"""The attacker's pass on 5905c57: every sandbox furnished with the sample
store (okwan_api.sandbox.furnished, run by `POST /v1/sandbox` when the
sandbox has no merchant), the listing's sample mark (okwan_api.status), and
Test mode's merchants marked sample in the dashboard (its half is
apps/dashboard/scripts/test-mode-furnish-attacks.mjs).

Each test asserts the safe behaviour. The ones under "Findings" fail on
5905c57; the ones under "Held" pass there and stay as regression tests.
Both stores, through tests/test_sandbox.py's `world`. The races are the
Postgres store's: there each statement is a round trip another request can
land in, where the in-memory store runs a check and its write with nothing
in between.

An empty sandbox is reached here as it is in production: a sandbox made
before 5905c57 holds no merchant until it is next asked for, and the
operator's CLI deletes a tenant (okwan_vault.cli). No API route deletes a
merchant.
"""
from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

import pytest
from okwan_api import ops, sandbox, schedule
from okwan_api.ratelimit import Rule
from okwan_vault import ADMIN, READ
from okwan_vault.accounts import SESSION_PREFIX, new_token
from okwan_vault.usage import quota

from tests.test_sandbox import (  # noqa: F401  (a fixture)
    _auth,
    _check,
    _sandbox,
    _test_key,
    world,
)

TEST = {"Okwan-Mode": "test"}
LIVE = {"Okwan-Mode": "live"}
STORE = sandbox.SAMPLE_MERCHANT
#: The pairs whose both sides a sandbox reads as the week.
SAMPLE_PAIRS = ("shopify_paypal", "shopify_stripe")
LIVE_CREDS = {
    ("shopify", "access_token"): "shpat_live_x", ("shopify", "shop_domain"): "kofi.myshopify.com",
    ("paypal", "client_id"): "live_client", ("paypal", "client_secret"): "live_secret",
    ("stripe", "secret_key"): "sk_live_x",
}
FILES = ["sample-bank-statement.csv", "sample-processor-batches.csv"]


async def _kids(w, tenant_id):
    """A tenant's merchants, oldest first."""
    return sorted(await w.store.children_of(tenant_id), key=lambda t: (t.created_at, t.id))


async def _empty(w, sandbox_id):
    """The sandbox with no merchant: as one made before 5905c57 is, or after
    the operator deletes its merchants."""
    for t in await w.store.children_of(sandbox_id):
        await w.store.delete_tenant(t.id)
    assert await w.store.children_of(sandbox_id) == []


async def _session(w, tenant_id=None):
    full, token_hash = new_token(SESSION_PREFIX)
    await w.store.create_session(tenant_id or w.acme.id, token_hash, datetime.now(UTC) + timedelta(hours=1))
    return full


def _hours_pass(monkeypatch, name):
    """The next hour's allowance of sandbox changes: the same 20 an hour, in a
    window not yet spent, as an attacker who waits an hour has."""
    monkeypatch.setattr(sandbox, "SANDBOX_CHANGE", Rule(f"sandbox:change:{name}", 20, 3600), raising=False)


def _unmetered(monkeypatch, name):
    """Changes not limited by the hour, for a test that asks many times over
    (each ask models a later hour's): what is tested is the order of what is
    made, not the limit."""
    monkeypatch.setattr(sandbox, "SANDBOX_CHANGE", Rule(f"sandbox:change:{name}", 10_000, 3600), raising=False)


# ═══ Findings: these fail on 5905c57 ══════════════════════════════════════════


async def test_f1_a_merchant_made_as_the_sandbox_is_asked_for_is_not_joined_by_the_sample_store(
        world, monkeypatch):  # noqa: F811
    """FINDING (low, Postgres). `furnished` reads the sandbox's merchants
    (`children_of`) and then makes the sample store, holding a lock that only
    other `POST /v1/sandbox` requests in this process take. A merchant made
    in the same sandbox on any other route (`POST /v1/tenants` with a test
    key, or a Test mode session) between the read and the write is not seen:
    the sandbox the customer has just put its own merchant in gets the sample
    store as well, which the change says it never does ("One that has a
    merchant, its own or this one, is left as it is"). No hook: the two
    requests are only started a few event-loop turns apart, and over 40
    offsets the sample store is made after the customer's merchant several
    times."""
    w = world
    made = await _sandbox(w)
    key = (await _test_key(w))["secret"]
    _unmetered(monkeypatch, "f1")
    joined = []
    for step in range(40):
        await _empty(w, made["id"])

        async def ask(step=step):
            for _ in range(step):
                await asyncio.sleep(0)
            return await w.client.post("/v1/sandbox", headers=_auth(w.admin))

        mine = w.client.post("/v1/tenants", headers=_auth(key), json={"name": f"Mine {step}"})
        asked, made_mine = await asyncio.gather(ask(), mine)
        assert asked.status_code == 200 and made_mine.status_code == 201, (asked.text, made_mine.text)
        names = [t.name for t in await _kids(w, made["id"])]
        # The customer's merchant was being made first, and the sample store
        # was still added after it.
        if names[0] != STORE and STORE in names:
            joined.append((step, names))
    assert joined == [], f"{len(joined)} of 40: the sample store joined a merchant made first: {joined[:3]}"


async def test_f1_two_api_instances_asked_at_once_make_one_sample_store(world, monkeypatch):  # noqa: F811
    """FINDING (low, Postgres, once there is more than one API instance). The
    lock that makes "two asks at once make one" is an asyncio lock in one
    process (`_furnishing`); nothing in the database holds the sandbox to one
    sample store. The Dockerfile scales by adding instances, not workers.
    Two instances are modelled here by giving each request a lock no other
    request holds, which is what a second process's `_furnishing` is: two
    Test mode switches at once (two tabs, a double click) on an empty
    sandbox then make two sample stores. Over 30 offsets of a few event-loop
    turns between the two asks, several end with two."""
    w = world
    made = await _sandbox(w)
    _unmetered(monkeypatch, "f1b")

    class Instances(dict):
        """Each request served by its own API instance: its own lock."""

        def setdefault(self, key, default=None):
            return asyncio.Lock()

    monkeypatch.setattr(sandbox, "_furnishing", Instances())
    doubled = []
    for step in range(30):
        await _empty(w, made["id"])

        async def ask(turns):
            for _ in range(turns):
                await asyncio.sleep(0)
            return await w.client.post("/v1/sandbox", headers=_auth(w.admin))

        rs = await asyncio.gather(ask(0), ask(step))
        assert {r.status_code for r in rs} == {200}, [r.text for r in rs]
        names = [t.name for t in await _kids(w, made["id"])]
        if names != [STORE]:
            doubled.append((step, names))
    assert doubled == [], f"{len(doubled)} of 30: two asks at once made {doubled[:3]}"


async def test_f2_merchants_made_at_once_never_take_a_sandbox_past_its_size(world, monkeypatch):  # noqa: F811
    """FINDING (low, Postgres; from 8e3f97b, #84, not from 5905c57). The size
    check (`room_for_one`) counts the sandbox and then `POST /v1/tenants`
    makes the merchant, two awaits apart, with nothing holding the sandbox in
    between: requests sent at once each see room for one and each make one.
    An hour's 20 changes (make, key, 18 merchants) leave 20 tenants; an hour
    later 20 merchants sent at once take the sandbox past
    SANDBOX_TENANTS_MAX (25) on Postgres, where each request sees the count
    before the others' merchants are written."""
    w = world
    made = await _sandbox(w)
    key = (await _test_key(w))["secret"]
    for i in range(18):
        r = await w.client.post("/v1/tenants", headers=_auth(key), json={"name": f"Shop {i}"})
        assert r.status_code == 201, r.text
    assert (await w.client.post("/v1/tenants", headers=_auth(key), json={"name": "x"})).status_code == 429
    assert len(await w.store.subtree(made["id"], 8)) == 20
    _hours_pass(monkeypatch, "f2")
    rs = await asyncio.gather(*(w.client.post("/v1/tenants", headers=_auth(key), json={"name": f"Later {i}"})
                                for i in range(20)))
    assert {r.status_code for r in rs} <= {201, 409}, [r.text for r in rs if r.status_code not in (201, 409)]
    held = len(await w.store.subtree(made["id"], 8))
    assert held <= sandbox.SANDBOX_TENANTS_MAX, (
        f"the sandbox holds {held} tenants, past its {sandbox.SANDBOX_TENANTS_MAX}: "
        f"{sorted(r.status_code for r in rs)}")


# ═══ Held: these pass on 5905c57 ══════════════════════════════════════════════


async def test_only_the_asking_accounts_own_sandbox_is_ever_furnished(world):  # noqa: F811
    """`furnished` is reached from `POST /v1/sandbox` only, with the asking
    live account's own sandbox: a live merchant, a read key, a test key, a
    Test mode session and a merchant's session are refused before it, and
    asking for one account's sandbox never furnishes another's. No sample
    store is ever made in a live tree."""
    w = world
    made = await _sandbox(w)
    theirs = await _sandbox(w, "other_admin")
    await _empty(w, made["id"])
    await _empty(w, theirs["id"])
    test = (await _test_key(w))["secret"]
    session = await _session(w)
    shop_session = await _session(w, w.shop.id)
    for headers in (_auth(w.shop_admin), _auth(w.read), _auth(test), {**_auth(session), **TEST},
                    _auth(shop_session), {**_auth(shop_session), **TEST}, {**_auth(w.admin), **TEST},
                    {**_auth(test), **LIVE}):
        r = await w.client.post("/v1/sandbox", headers=headers)
        assert r.status_code in (400, 403), (headers.keys(), r.status_code, r.text)
    assert await w.store.children_of(made["id"]) == [] and await w.store.children_of(theirs["id"]) == []
    # The account's own ask furnishes its own sandbox, and only it.
    assert (await w.client.post("/v1/sandbox", headers={**_auth(session), **LIVE})).status_code == 200
    assert [t.name for t in await _kids(w, made["id"])] == [STORE]
    assert await w.store.children_of(theirs["id"]) == []
    assert [t.id for t in await _kids(w, w.acme.id)] == [w.shop.id]
    assert await w.store.children_of(w.shop.id) == [] and await w.store.children_of(w.other.id) == []
    for t in await w.store.list_tenants():
        if t.name == STORE:
            root = await w.store.get_tenant(t.parent_id)
            assert t.sandbox and root.sandbox and root.sandbox_of in (w.acme.id, w.other.id), t


async def test_the_sample_store_carries_nothing_of_the_live_account(world, monkeypatch):  # noqa: F811
    """The store is a sandbox tenant like any merchant made in it: named
    only "Sample store", on the sandbox's version, test keys only. Making it
    and checking it spend nothing of the account's allowance, add nothing to
    the console's count of the account's merchants, and the daily round
    never checks it."""
    w = world
    before = (await quota(w.store, w.acme.id)).used
    made = await _sandbox(w)
    key = (await _test_key(w))["secret"]
    store = (await _kids(w, made["id"]))[0]
    assert (store.name, store.sandbox, store.sandbox_of, store.parent_id) == (STORE, True, None, made["id"])
    assert store.api_version == made["api_version"]
    tree = (await w.client.get("/v1/tenants", headers=_auth(key))).text
    assert w.acme.name not in tree and "Kofi" not in tree and "Other" not in tree
    issued = (await w.client.post(f"/v1/tenants/{store.id}/keys", headers=_auth(key), json={"scope": ADMIN})).json()
    assert issued["prefix"].startswith("okw_test_")
    r = await w.client.post(f"/v1/tenants/{store.id}/reconciliations/across/rails", headers=_auth(key))
    assert r.status_code == 200, r.text
    await _check(w, issued["secret"], store.id)
    assert (await quota(w.store, w.acme.id)).used == before
    row = await ops._account_row(w.acme, {})
    assert row["merchants"] == 1 and row["sandbox"] == made["id"], row
    # The daily round, even with every merchant counted ready and checks on.
    await w.store.set_notify(made["id"], daily_checks=True)
    checked: list[str] = []

    async def _daily(tenant, spec, now):
        checked.append(tenant.id)
        return True

    monkeypatch.setattr(schedule, "_check", _daily)
    monkeypatch.setattr(schedule, "ready", lambda need, configured: True)
    await schedule.run_due(datetime.now(UTC))
    assert store.id not in checked and made["id"] not in checked and w.shop.id in checked, checked


async def test_a_failed_furnish_takes_only_the_half_made_store(world, monkeypatch):  # noqa: F811
    """The store's week failing to go in deletes the store and nothing else:
    the sandbox, its own week, the live account and its merchants are as
    they were, and the next ask makes the store whole."""
    w = world
    made = await _sandbox(w)
    await _empty(w, made["id"])
    root_files = sorted(f.id for f in await w.store.list_imports(made["id"]))
    live = {t.id for t in await w.store.list_tenants() if not t.sandbox}
    real_add = w.store.add_import

    async def failing(tenant_id, **kw):
        if tenant_id != made["id"]:
            raise ConnectionError("the store went away")
        return await real_add(tenant_id, **kw)

    monkeypatch.setattr(w.store, "add_import", failing)
    with pytest.raises(ConnectionError):
        await w.client.post("/v1/sandbox", headers=_auth(w.admin))
    assert await w.store.children_of(made["id"]) == []
    assert sorted(f.id for f in await w.store.list_imports(made["id"])) == root_files
    assert {t.id for t in await w.store.list_tenants() if not t.sandbox} == live
    assert not [t for t in await w.store.list_tenants() if t.name == STORE]
    monkeypatch.setattr(w.store, "add_import", real_add)
    await _sandbox(w)
    store = await _kids(w, made["id"])
    assert [t.name for t in store] == [STORE]
    assert sorted(f.filename for f in await w.store.list_imports(store[0].id)) == FILES


async def test_a_store_half_made_and_not_deleted_is_made_whole_when_asked_again(world, monkeypatch):  # noqa: F811
    """With its delete failing too (the store went away mid-request), the
    store is left with half its week; asked again once its own request can
    no longer be putting it in, it is given the whole week, and the sandbox
    still holds that one store."""
    w = world
    made = await _sandbox(w)
    await _empty(w, made["id"])
    real_add, real_delete = w.store.add_import, w.store.delete_tenant
    calls = {"n": 0}

    async def flaky(tenant_id, **kw):
        if tenant_id != made["id"]:
            calls["n"] += 1
            if calls["n"] == 2:
                raise ConnectionError("the store went away")
        return await real_add(tenant_id, **kw)

    async def gone(*a, **k):
        raise ConnectionError("the store went away")

    monkeypatch.setattr(w.store, "add_import", flaky)
    monkeypatch.setattr(w.store, "delete_tenant", gone)
    with pytest.raises(ConnectionError):
        await w.client.post("/v1/sandbox", headers=_auth(w.admin))
    monkeypatch.setattr(w.store, "add_import", real_add)
    monkeypatch.setattr(w.store, "delete_tenant", real_delete)
    half = await _kids(w, made["id"])
    assert [t.name for t in half] == [STORE] and len(await w.store.list_imports(half[0].id)) == 1
    later = datetime.now(UTC) + sandbox.SETTLING + timedelta(seconds=5)
    monkeypatch.setattr(sandbox, "_now", lambda: later, raising=False)
    await _sandbox(w)
    assert [t.id for t in await _kids(w, made["id"])] == [half[0].id]
    assert sorted(f.filename for f in await w.store.list_imports(half[0].id)) == FILES


async def test_asking_again_never_adds_and_every_ask_spends_the_hours_changes(world):  # noqa: F811
    """A sandbox with its store is left as it is however often it is asked
    for, and every ask spends one of the hour's 20 changes, before anything
    is made: with them spent an empty sandbox is refused, not furnished."""
    w = world
    made = await _sandbox(w)
    for _ in range(19):
        assert (await w.client.post("/v1/sandbox", headers=_auth(w.admin))).status_code == 200
    assert [t.name for t in await _kids(w, made["id"])] == [STORE]
    await _empty(w, made["id"])
    assert (await w.client.post("/v1/sandbox", headers=_auth(w.admin))).status_code == 429
    assert await w.store.children_of(made["id"]) == []


async def test_the_listing_marks_only_a_sandbox_and_only_its_three_rails(world):  # noqa: F811
    """REST and the hosted MCP: a live account and a live merchant beside a
    furnished sandbox are told the sample pairs cannot run and which
    credentials they lack, until their own are stored; the sample store is
    told they run, and every other system still names what it lacks. No
    credential's value is ever in the listing."""
    from types import SimpleNamespace

    from okwan_query.mcp_http import build_server

    tool = build_server()._tool_manager.get_tool("okwan_list_reconciliations").fn

    def ctx(key, **h):
        return SimpleNamespace(headers={"authorization": f"Bearer {key}", **h})

    w = world
    made = await _sandbox(w)
    key = (await _test_key(w))["secret"]
    store = (await _kids(w, made["id"]))[0]
    skey = (await w.client.post(f"/v1/tenants/{store.id}/keys", headers=_auth(key),
                                json={"scope": READ})).json()["secret"]
    shop_read = (await w.client.post(f"/v1/tenants/{w.shop.id}/keys", headers=_auth(w.admin),
                                      json={"scope": READ})).json()["secret"]

    async def listed(k):
        rest = {x["name"]: x["status"] for x in
                (await w.client.get("/v1/reconciliations", headers=_auth(k))).json()["data"]}
        mcp = {x["name"]: x for x in (await tool(ctx=ctx(k)))["reconciliations"]}
        return rest, mcp

    for k in (w.read, shop_read):
        rest, mcp = await listed(k)
        for name in SAMPLE_PAIRS:
            for s in (rest[name], mcp[name]):
                assert s["runnable"] is False and "shopify.access_token" in s["missing_credentials"], (name, s)
    rest, mcp = await listed(skey)
    for name in SAMPLE_PAIRS:
        for s in (rest[name], mcp[name]):
            assert s["runnable"] is True and s["missing_credentials"] == [], (name, s)
    for name, lacks in (("square_payments_payouts", "square."), ("shopify_orders", "postgres.")):
        for s in (rest[name], mcp[name]):
            assert s["runnable"] is False and any(m.startswith(lacks) for m in s["missing_credentials"]), (name, s)
    # The live merchant's own credentials, once stored, are what it lists.
    for (connector, field), value in LIVE_CREDS.items():
        await w.store.put_credential(w.shop.id, connector, field, value)
    r = await w.client.get("/v1/reconciliations", headers=_auth(shop_read))
    status = {x["name"]: x["status"] for x in r.json()["data"]}
    assert all(status[n]["runnable"] for n in SAMPLE_PAIRS), status
    assert not any(v in r.text for v in LIVE_CREDS.values())
    rest, _ = await listed(skey)
    assert not any(v in str(rest) for v in LIVE_CREDS.values())
