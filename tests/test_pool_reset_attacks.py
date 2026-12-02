"""Attacks on 216844e: a pooled vault connection goes back with no reset.

asyncpg's default reset (`SELECT pg_advisory_unlock_all(); CLOSE ALL;
UNLISTEN *; RESET ALL;`) is replaced by `postgres._returned`, which sends
nothing. On release asyncpg still runs `Connection._reset()`: it waits out
a pending cancellation, clears Python-side listeners and sends ROLLBACK
when the protocol (or a managed transaction object) says a transaction is
open. What the removed statement cleared, and nothing else now clears, is
session state: session advisory locks, open (WITH HOLD) cursors, LISTEN
registrations and session-level settings. Note that RESET ALL never reset
`role` (it is GUC_NO_RESET_ALL), so the old statement never protected the
role either.

Each test plays one way a tenant's request could leave such state behind
for the next request on the same backend, and checks every connection the
pool hands out afterwards. All held on 216844e but section 4's, which
failed: asyncpg itself, not the store, left a session setting (`jit`) on
the backend from inside a tenant's request, and nothing cleared it. No
tenant's data, scope or privilege crossed with it. Fixed: the pool's
connections note when asyncpg changes a session setting (`_Connection`),
and only those are reset on return. All stay as regression tests for the
claim in `_returned`'s docstring (docs/audit/red-team.md, 2026-12-02).
"""
from __future__ import annotations

import asyncio
import os
from datetime import UTC, datetime

import asyncpg
import pytest
import test_tenant_rls
from okwan_core import versions
from okwan_vault import postgres as pg

#: The RLS suite's fixtures: a connected store, and two tenants with a row
#: of their own in every tenant table (written through ~20 store methods).
store = test_tenant_rls.store
two = test_tenant_rls.two

DSN = os.environ.get("OKWAN_VAULT_DATABASE_URL", "")
needs_db = pytest.mark.skipif(not DSN, reason="no vault database configured")

#: What a backend may carry from one borrower to the next, read from the
#: backend itself. `session_settings` lists the settings a session changed
#: away from what RESET ALL would put back (`reset_val`); a setting made at
#: session level to the value it already had is section 4's subject, not a
#: leak of a value. `client_encoding` is set by asyncpg at connect (source
#: 'client'), not by a borrower.
_SESSION_STATE = (
    "SELECT pg_backend_pid() AS pid, current_user AS who, session_user AS login,"
    " coalesce(current_setting('okwan.tenant_ids', true), '') AS scope,"
    " (SELECT count(*) FROM pg_locks WHERE pid = pg_backend_pid() AND locktype = 'advisory') AS advisory,"
    " (SELECT count(*) FROM pg_cursors WHERE name <> '') AS cursors,"
    " (SELECT count(*) FROM pg_listening_channels()) AS listening,"
    " (SELECT count(*) FROM pg_class WHERE relnamespace = pg_my_temp_schema()) AS temp_tables,"
    " (SELECT coalesce(array_agg(name || '=' || setting ORDER BY name), '{}') FROM pg_settings"
    "   WHERE source = 'session' AND setting IS DISTINCT FROM reset_val) AS session_settings"
)


async def _every_backend_is_clean(store) -> list[dict]:
    """Borrow every connection the pool can give at once and read what each
    backend still holds. Returns the dirty ones (empty when all are clean)."""
    cons = [await store.pool.acquire() for _ in range(store.pool.get_max_size())]
    dirty = []
    try:
        for con in cons:
            row = dict(await con.fetchrow(_SESSION_STATE))
            row["in_transaction"] = con.is_in_transaction()
            if (row["who"] != row["login"] or row["scope"] or row["advisory"] or row["cursors"]
                    or row["listening"] or row["temp_tables"] or row["session_settings"]
                    or row["in_transaction"]):
                dirty.append(row)
    finally:
        for con in cons:
            await store.pool.release(con)
    return dirty


async def _cancel_after(coro_fn, steps: int, again: int | None) -> str:
    """Run one store call as a request would and cancel it after `steps`
    turns of the event loop; with `again`, cancel a second time that many
    turns later (a disconnect and a timeout together, or an anyio scope
    that cancels at every await), landing in the ROLLBACK or the release."""
    task = asyncio.create_task(coro_fn())
    for _ in range(steps):
        await asyncio.sleep(0)
    task.cancel()
    if again is not None:
        for _ in range(again):
            await asyncio.sleep(0)
        task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        return "cancelled"
    except Exception as exc:  # noqa: BLE001 — any way the request ends is fine; what it leaves is the test
        return type(exc).__name__
    return "finished"


# ── 1. the whole store, then every backend ─────────────────────────────


@needs_db
async def test_every_store_write_and_read_leaves_no_session_state(store, two):
    """`two` runs ~20 store methods per tenant (credentials, usage, plans,
    runs, decisions and suggestions under advisory xact locks, support,
    imports, layouts, access log and alerts, notify, daily checks, mail,
    webhook endpoints under an advisory xact lock, events). Then some reads.
    No backend may keep a role, scope, lock, cursor, LISTEN, temp table or
    session setting for the next borrower."""
    a, b = two
    for t in (a, b):
        await store.credentials_many(t.id, {"stripe": ("secret_key",)})
        await store.newest_runs_all([t.id], with_rows=True)
        await store.customer_access(t.id, datetime(2000, 1, 1, tzinfo=UTC), 10)
    assert await _every_backend_is_clean(store) == []


@needs_db
async def test_the_migration_leaves_no_session_state(store):
    """The schema runs at every start on a pooled connection, as one simple
    query: nothing in it may set a session setting, lock or listen."""
    await store._migrate()
    await store._check_isolation()
    assert await _every_backend_is_clean(store) == []


# ── 2. cancelled requests ──────────────────────────────────────────────


@needs_db
@pytest.mark.parametrize("again", [None, 0, 1, 3])
async def test_a_request_cancelled_anywhere_leaves_nothing_for_the_next(store, two, monkeypatch, again):
    """Cancel scoped store calls (two of them under advisory xact locks) at
    every turn of the event loop, once or twice, and check what comes back
    to the pool each time. The sweep must actually land inside open scopes,
    or it proves nothing."""
    a, b = two
    now = datetime.now(UTC)
    entered = 0
    real_enter = pg._enter_scope

    async def counting(con, ids):
        nonlocal entered
        entered += 1
        await real_enter(con, ids)

    monkeypatch.setattr(pg, "_enter_scope", counting)
    run = await store.add_run(a.id, kind="across", name="rails", surface="rest", status="ok",
                              started_at=now, finished_at=now, summary={}, rows=[], error=None)
    n = 0

    def calls():
        nonlocal n
        n += 1
        return [
            lambda: store.credentials_many(a.id, {"stripe": ("secret_key",)}),
            lambda: store.add_decision(
                a.id, kind="across", name="rails", key=f"cancel-{n}", status="assigned", owner="ops",
                note=None, actor_tenant_id=a.id, actor_name="Acme", credential="session", run_id=run.id,
                reads_files=False, idempotency_key=f"idem-cancel-{n}", request_hash="h", at=now),
            lambda: store.add_webhook_endpoint(a.id, url=f"https://hooks.cancel{n}.example/okwan",
                                               secret="whsec_" + "B" * 32, created_by="session", at=now,
                                               api_version=versions.current()),
            lambda: store.newest_runs_all([a.id]),
        ]

    outcomes: dict[str, int] = {}
    dirty = []
    for steps in range(40):
        for call in calls():
            before = entered
            how = await _cancel_after(call, steps, again)
            key = f"{how}{'/in-scope' if entered > before and how == 'cancelled' else ''}"
            outcomes[key] = outcomes.get(key, 0) + 1
            left = await _every_backend_is_clean(store)
            if left:
                dirty.append((steps, how, left))
        # Keep the endpoint count under its cap.
        async with store.pool.acquire() as con:
            await con.execute("DELETE FROM webhook_endpoints WHERE tenant_id = $1 AND url LIKE 'https://hooks.cancel%'",
                              a.id)
    assert outcomes.get("cancelled/in-scope", 0) > 0, f"the sweep never cancelled inside a scope: {outcomes}"
    assert dirty == [], f"state left on a pooled connection after a cancelled request: {dirty[:3]}"
    # And the next tenant on those connections reads only its own rows.
    for _ in range(10):
        got = await store.credentials_many(b.id, {"stripe": ("secret_key",)})
        assert got == {"stripe": {"secret_key": "sk_Rival"}}


@needs_db
@pytest.mark.parametrize("delay_ms", [0, 1, 2, 3, 5, 8, 12])
async def test_a_cancelled_slow_scoped_read_comes_back_without_its_scope(store, two, delay_ms):
    """Wall-clock version: the request is cancelled while its statement is
    on the server (asyncpg sends a CancelRequest and must wait for it), then
    a second cancel lands in the ROLLBACK or the release."""
    a, b = two

    async def slow():
        async with store._scoped(a.id) as con:
            await con.fetch("SELECT tenant_id FROM credentials")
            await con.execute("SELECT pg_sleep(0.02)")
            await con.fetch("SELECT tenant_id FROM credentials")

    for _ in range(5):
        task = asyncio.create_task(slow())
        await asyncio.sleep(delay_ms / 1000)
        task.cancel()
        await asyncio.sleep(0.001)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert await _every_backend_is_clean(store) == []
        async with store._scoped(b.id) as con:
            seen = {r["tenant_id"] for r in await con.fetch("SELECT tenant_id FROM credentials")}
        assert seen == {b.id}


@needs_db
async def test_a_cancel_meant_for_one_request_never_lands_on_the_next(store, two):
    """With no reset statement after a cancelled login-role read, the next
    borrower's statement is the first thing the backend runs. A cancel
    request that arrived late would fail another tenant's request. asyncpg
    waits for the CancelRequest connection to close (the postmaster has
    signalled by then) and for the cancelled query's ReadyForQuery; the
    backend drops a cancel that arrives while it is idle."""
    _, b = two
    failures = []
    for i in range(60):
        task = asyncio.create_task(store.pool.fetchval("SELECT pg_sleep(0.005)"))
        await asyncio.sleep((i % 12) / 2000)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        try:
            got = await store.credentials_many(b.id, {"stripe": ("secret_key",)})
            assert got == {"stripe": {"secret_key": "sk_Rival"}}
        except asyncpg.QueryCanceledError as exc:
            failures.append((i, str(exc)))
    assert failures == []


# ── 3. one backend, two tenants, cached plans ──────────────────────────


@needs_db
@pytest.mark.parametrize("plan", ["force_custom_plan", "force_generic_plan", "auto"])
async def test_the_next_tenant_on_the_same_backend_reads_only_its_own(store, two, plan):
    """Prepared statements outlive the transaction (asyncpg caches them per
    connection, and RESET ALL never deallocated them either). A plan made
    under tenant A's scope must not answer tenant B with A's rows, whether
    the server re-plans or reuses a generic plan."""
    a, b = two
    pids = set()
    for i in range(16):
        t = a if i % 2 == 0 else b
        async with store._scoped(t.id) as con:
            if plan != "auto":
                await con.execute(f"SET LOCAL plan_cache_mode = {plan}")
            pids.add(await con.fetchval("SELECT pg_backend_pid()"))
            rows = await con.fetch("SELECT tenant_id, field_name FROM credentials")
            assert {r["tenant_id"] for r in rows} == {t.id}, f"{t.id}'s scope saw {rows}"
        creds = await store.credentials_many(t.id, {"stripe": ("secret_key",)})
        assert creds["stripe"]["secret_key"] == ("sk_Acme" if t is a else "sk_Rival")
    assert len(pids) == 1, "the requests did not share a backend, so this proves nothing"
    assert await _every_backend_is_clean(store) == []


# ── 4. a session setting the store does not send, but asyncpg does ─────


@needs_db
async def test_no_tenant_request_leaves_a_session_setting_for_the_next_borrower(store):
    """Failed on 216844e (low: no tenant's data, scope or privilege crossed);
    fixed by `postgres._Connection`, which has `_returned` reset a connection
    asyncpg changed a session setting on.

    `_returned` rests on "nothing sets a session setting", and the guard in
    tests/test_tenant_rls.py greps the store's own source for it. asyncpg
    sends one the grep cannot see: the first time a connection prepares a
    statement with a type it has no codec for yet (here `int4[]` and
    `date[]` in add_import's unnest; add_webhook_events does the same with
    `bool[]`), `Connection._introspect_types` runs
    `set_config('jit', 'off', false)` and then `set_config('jit', <old>,
    false)`, inside the tenant's own scoped transaction. The transaction
    commits, so the session-level setting stays on the backend, and with
    RESET ALL gone nothing takes it off: the next borrower, any tenant or
    the login role, gets a backend whose `jit` was set by tenant A's
    request (pg_settings.source = 'session'). Today the value written back
    equals the default, so nothing changes behaviour; the invariant the
    hook relies on is false all the same."""
    t = await store.create_tenant("Introspected")
    await store.pool.expire_connections()  # fresh backends: no codec cached yet
    now = datetime.now(UTC)
    await store.add_import(
        t.id, kind="bank_deposits", filename="a.csv", format="csv", layout="custom", mapping={},
        sha256="sha-introspected", rows=[(2, now.date(), {"fitid": "x"})], skipped=[], card_columns=[],
        first_date=now.date(), last_date=now.date())
    left = []
    cons = [await store.pool.acquire() for _ in range(store.pool.get_max_size())]
    try:
        for con in cons:
            rows = await con.fetch("SELECT name, setting FROM pg_settings WHERE source = 'session'")
            if rows:
                left.append((await con.fetchval("SELECT pg_backend_pid()"),
                             {r["name"]: r["setting"] for r in rows}))
    finally:
        for con in cons:
            await store.pool.release(con)
    assert left == [], f"session settings a tenant's request left on a pooled backend: {left}"


# ── 5. a connection whose transaction outlived the request ─────────────


@needs_db
@pytest.mark.parametrize("how", ["open", "failed", "savepoint", "cancelled-mid-scope"])
async def test_a_connection_given_back_mid_transaction_is_rolled_back_first(store, two, how):
    """The ROLLBACK on release is asyncpg's, not the reset statement's: it
    must still happen for a transaction left open, failed, inside a
    savepoint, or cancelled while its scoped statement ran."""
    a, b = two
    con = await store.pool.acquire()
    pid = await con.fetchval("SELECT pg_backend_pid()")
    try:
        if how == "cancelled-mid-scope":
            tx = con.transaction()

            async def begin():
                await tx.start()
                await pg._enter_scope(con, [a.id])
                await con.execute("SELECT pg_sleep(1)")

            task = asyncio.create_task(begin())
            await asyncio.sleep(0.05)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            await con.execute("BEGIN")
            if how == "savepoint":
                await con.execute("SAVEPOINT s")
            await pg._enter_scope(con, [a.id])
            if how == "failed":
                with pytest.raises(asyncpg.PostgresError):
                    await con.execute("SELECT 1 / 0")
    finally:
        await store.pool.release(con)
    async with store.pool.acquire() as con:
        assert await con.fetchval("SELECT pg_backend_pid()") == pid
        state = dict(await con.fetchrow(_SESSION_STATE))
        assert state["who"] == state["login"] and state["scope"] == "", state
        assert not con.is_in_transaction()
    async with store._scoped(b.id) as con:
        assert {r["tenant_id"] for r in await con.fetch("SELECT tenant_id FROM credentials")} == {b.id}
