"""The database's own wall between tenants: row-level security.

tests/test_tenant_isolation.py proves no surface returns another tenant's
records. This file proves the second, independent wall under it: inside
Postgres, the role every tenant-data query runs as cannot see or write a
row outside the tenants its transaction names, whatever the SQL says.
scripts/plant_leaks.py shows each wall holding while the other is broken.

The static checks run everywhere. The database checks skip without
OKWAN_VAULT_DATABASE_URL, like tests/test_vault_postgres.py.
"""
from __future__ import annotations

import ast
import os
import re
from datetime import UTC, datetime
from pathlib import Path

import asyncpg
import pytest
from okwan_core import versions
from okwan_vault import EnvMasterKey, PostgresStore, new_key
from okwan_vault import postgres as pg
from okwan_vault.postgres import TENANT_ROLE, TENANT_TABLES, IsolationUnavailable

DSN = os.environ.get("OKWAN_VAULT_DATABASE_URL", "")
needs_db = pytest.mark.skipif(not DSN, reason="no vault database configured")

#: Tables with a tenant_id that are identity, not a tenant's data: they map
#: a key hash, a session hash, an address, a Stripe customer or a Shopify
#: store connected through Okwan's app to a tenant, which has to work before
#: any tenant is known (a store's webhook names only the store). The login
#: role reads them; okwan_tenant cannot.
IDENTITY_TABLES = {"api_keys", "sessions", "accounts", "billing", "billing_checkouts",
                   "billing_customers", "billing_payments", "billing_disputes", "connected_stores"}
NO_TENANT_COLUMN = {"tenants", "signups", "operator_factors", "operator_actions"}

#: Store methods that read tenant data across every tenant, on purpose, as
#: the login role. Each is reached only by the operator CLI, never by a
#: route: `support list` shows the operator every escalation.
OPERATOR_READS = {"list_tickets", "get_ticket"}
#: Maintenance across every tenant, as the login role, like deleting a
#: tenant: the hourly sweeps delete expired imports, aged access rows and
#: aged webhook events, and read nothing back. `webhook_due` reads which
#: accounts have a delivery due, their ids and nothing of them; each
#: account's deliveries are then claimed in its own scope.
MAINTENANCE = {"sweep_imports", "sweep_access", "sweep_checkouts", "sweep_webhooks", "webhook_due"}


# ── static: every query over tenant data enters a scope ────────────────

_DATA_SQL = re.compile(
    r"\b(?:FROM|INTO|UPDATE|JOIN)\s+(" + "|".join(TENANT_TABLES) + r")\b", re.IGNORECASE
)


def _methods():
    tree = ast.parse(Path(pg.__file__).read_text())
    store = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "PostgresStore")
    for fn in store.body:
        if isinstance(fn, ast.AsyncFunctionDef | ast.FunctionDef):
            yield fn


def _sql_in(fn) -> list[str]:
    body = fn.body[1:] if fn.body and isinstance(fn.body[0], ast.Expr) else fn.body  # not the docstring
    out = []
    for stmt in body:
        for node in ast.walk(stmt):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                out.append(node.value)
    return out


def _enters_scope(fn) -> bool:
    for node in ast.walk(fn):
        if isinstance(node, ast.Call):
            f = node.func
            if isinstance(f, ast.Attribute) and f.attr == "_scoped":
                return True
            if isinstance(f, ast.Name) and f.id == "_enter_scope":
                return True
    return False


def test_every_store_method_over_tenant_data_runs_scoped():
    touching = {fn.name: fn for fn in _methods() if any(_DATA_SQL.search(s) for s in _sql_in(fn))}
    assert len(touching) >= 10, f"the check found too few methods to mean anything: {sorted(touching)}"
    unscoped = sorted(name for name, fn in touching.items()
                      if not _enters_scope(fn) and name not in OPERATOR_READS | MAINTENANCE)
    assert not unscoped, (
        f"PostgresStore methods that read or write {TENANT_TABLES} as the login role, "
        f"outside row-level security: {unscoped}. Use `async with self._scoped(tenant_id)`."
    )


def test_the_schema_lists_the_same_tenant_tables_as_the_store():
    schema = Path(pg.__file__).with_name("schema.sql").read_text()
    tenant, identity = (tuple(re.findall(r"'(\w+)'", group))
                        for group in re.findall(r"FOREACH t IN ARRAY ARRAY\[([^\]]+)\]", schema))
    assert tenant == TENANT_TABLES
    assert set(identity) == IDENTITY_TABLES | NO_TENANT_COLUMN


@needs_db
async def test_a_start_against_a_current_database_takes_no_exclusive_lock(store):
    """The migration runs on every start, while another instance may be
    serving: once the schema is current it must not block anyone."""
    async with store.pool.acquire() as con, con.transaction():
        await con.execute(pg.SCHEMA)
        held = await con.fetch(
            "SELECT c.relname, l.mode FROM pg_locks l JOIN pg_class c ON c.oid = l.relation "
            "WHERE l.pid = pg_backend_pid() AND c.relkind = 'r' "
            "AND l.mode IN ('AccessExclusiveLock', 'ExclusiveLock', 'ShareRowExclusiveLock')")
    assert not held, f"a start locks tables: {[(r['relname'], r['mode']) for r in held]}"


# ── the database ───────────────────────────────────────────────────────

@pytest.fixture
async def store():
    s = await PostgresStore(DSN, EnvMasterKey(new_key())).connect()
    created: list[str] = []
    create = s.create_tenant

    async def tracked(name, parent_id=None):
        tenant = await create(name, parent_id=parent_id)
        created.append(tenant.id)
        return tenant

    s.create_tenant = tracked
    try:
        yield s
    finally:
        for tenant_id in reversed(created):
            await s.pool.execute("DELETE FROM tenants WHERE id = $1", tenant_id)
        await s.close()


@pytest.fixture
async def two(store):
    """Two tenants with a row of their own in every tenant table."""
    now = datetime.now(UTC)
    out = []
    for name in ("Acme", "Rival"):
        t = await store.create_tenant(name)
        await store.put_credential(t.id, "stripe", "secret_key", f"sk_{name}")
        await store.record_request(t.id, "rest:test")
        await store.set_plan(t.id, "pro")
        run = await store.add_run(t.id, kind="across", name="rails", surface="rest", status="ok",
                                  started_at=now, finished_at=now, summary={}, rows=[], error=None)
        await store.add_decision(
            t.id, kind="across", name="rails", key=f"key-{name}", status="assigned", owner=f"{name} ops",
            note=None, actor_tenant_id=t.id, actor_name=name, credential="session", run_id=run.id,
            reads_files=False, idempotency_key=f"idem-{name}", request_hash="h", at=now)
        await store.add_suggestion(
            t.id, kind="across", name="rails", key=f"key-{name}", terms="[1,\"USD\",null]", run_id=run.id,
            reads_files=False, status="none", note=f"{name}: look at the bank file", evidence=[],
            confidence="low", model="claude-opus-5-5", actor_tenant_id=t.id, actor_name=name,
            credential="session", at=now)
        cid = await store.save_conversation(t.id, None, [{"role": "user", "content": "hi"}], 1)
        ticket = await store.add_ticket(t.id, conversation_id=cid, severity="sev3", category="other",
                                        summary=f"{name} asked for help", notified=False)
        await store.add_reply(t.id, ticket.id, "owner@okwan.test", "We're on it.", True)
        await store.add_import(
            t.id, kind="bank_deposits", filename=f"{name}.csv", format="csv", layout="custom",
            mapping={}, sha256=f"sha-{name}", rows=[(2, now.date(), {"fitid": name})], skipped=[],
            card_columns=[], first_date=now.date(), last_date=now.date())
        await store.save_layout(t.id, f"{name}-layout", {"kind": "bank_deposits", "columns": {}})
        await store.record_access(t.id, credential=f"okw_{name[:8]:<8}", ip="203.0.113.7",
                                  network="203.0.113.0/24", surface="rest:test", target="/v1/x")
        await store.add_access_alert(t.id, kind="new_network", credential=f"okw_{name[:8]:<8}",
                                     detail={"network": "203.0.113.0/24"})
        await store.set_notify(t.id, finding_emails=False)
        await store.claim_daily_check(t.id, now)
        await store.set_mail_told(t.id, {"at": now.isoformat(), "through": {f"{name}/told": now.isoformat()}})
        await store.add_webhook_endpoint(t.id, url=f"https://hooks.{name.lower()}.example/okwan",
                                         secret="whsec_" + "A" * 32, created_by="session", at=now, api_version=versions.current())
        await store.add_webhook_events(t.id, run.id, [{
            "id": f"evt_{t.id[4:]}{'0' * 8}", "tenant_id": t.id, "type": "open_item.opened", "kind": "across",
            "check_name": "rails", "item_key": f"key-{name}", "reads_files": False, "body": "{}"}], now)
        out.append(t)
    return out


class _Undo(Exception):
    """Raised to roll a probing transaction back."""


async def _as_tenant_role(con, scope: str | None):
    await con.execute(f"SET LOCAL ROLE {TENANT_ROLE}")
    if scope is not None:
        await con.execute("SELECT set_config('okwan.tenant_ids', $1, true)", scope)


@needs_db
async def test_the_role_cannot_log_in_owns_nothing_and_does_not_bypass(store):
    async with store.pool.acquire() as con:
        role = await con.fetchrow(
            "SELECT rolcanlogin, rolsuper, rolbypassrls, rolcreaterole, rolcreatedb "
            "FROM pg_roles WHERE rolname = $1", TENANT_ROLE)
        owned = await con.fetchval(
            "SELECT count(*) FROM pg_class c JOIN pg_roles r ON r.oid = c.relowner WHERE r.rolname = $1",
            TENANT_ROLE)
        tables = [r["table_name"] for r in await con.fetch(
            "SELECT table_name FROM information_schema.tables "
            "WHERE table_schema = current_schema() AND table_type = 'BASE TABLE'")]
        readable = {t for t in tables if await con.fetchval(
            "SELECT has_table_privilege($1, $2, 'SELECT')", TENANT_ROLE, t)}
    assert dict(role) == {"rolcanlogin": False, "rolsuper": False, "rolbypassrls": False,
                          "rolcreaterole": False, "rolcreatedb": False}
    assert owned == 0
    assert readable == set(TENANT_TABLES), f"okwan_tenant can read {sorted(readable)}"


@needs_db
async def test_every_table_with_a_tenant_is_classified_and_protected(store):
    async with store.pool.acquire() as con:
        with_tenant = {r["table_name"] for r in await con.fetch(
            "SELECT table_name FROM information_schema.columns "
            "WHERE table_schema = current_schema() AND column_name = 'tenant_id'")}
        protected = {r["relname"] for r in await con.fetch(
            "SELECT c.relname FROM pg_class c JOIN pg_policies p ON p.tablename = c.relname "
            "AND p.schemaname = current_schema() AND p.policyname = 'tenant_scope' "
            "WHERE c.relrowsecurity AND c.relnamespace = current_schema()::regnamespace")}
    assert with_tenant == set(TENANT_TABLES) | IDENTITY_TABLES, (
        "a table with a tenant_id is neither tenant data (add it to TENANT_TABLES and the "
        "schema's row-level security) nor declared identity here: "
        f"{sorted(with_tenant - set(TENANT_TABLES) - IDENTITY_TABLES)}"
    )
    assert protected == set(TENANT_TABLES)


@needs_db
@pytest.mark.parametrize("table", TENANT_TABLES)
async def test_with_no_scope_the_role_sees_nothing_and_writes_nothing(store, two, table):
    a, _ = two
    async with store.pool.acquire() as con:
        async with con.transaction():
            await _as_tenant_role(con, None)
            assert await con.fetchval(f"SELECT count(*) FROM {table}") == 0
        with pytest.raises(Exception, match="row-level security"):
            async with con.transaction():
                await _as_tenant_role(con, None)
                await con.execute(f"UPDATE {table} SET tenant_id = tenant_id")  # touches nothing
                await con.execute(*_insert(table, a.id))


@needs_db
@pytest.mark.parametrize("table", TENANT_TABLES)
async def test_scoped_to_one_tenant_a_query_without_where_sees_only_that_tenant(store, two, table):
    a, b = two
    async with store.pool.acquire() as con:
        try:
            async with con.transaction():
                await _as_tenant_role(con, a.id)
                seen = {r["tenant_id"] for r in await con.fetch(f"SELECT tenant_id FROM {table}")}
                changed = await con.execute(f"UPDATE {table} SET tenant_id = tenant_id")
                deleted = await con.execute(f"DELETE FROM {table}")
                await con.execute("SET LOCAL ROLE NONE")
                survivors = await con.fetchval(f"SELECT count(*) FROM {table} WHERE tenant_id = $1", b.id)
                raise _Undo  # leave the seed rows as they were
        except _Undo:
            pass
    assert seen == {a.id}
    own = changed.split()[-1]
    assert own == deleted.split()[-1] != "0", "the scope should reach the tenant's own rows"
    assert survivors >= 1, "a DELETE without WHERE removed another tenant's rows"


@needs_db
@pytest.mark.parametrize("table", TENANT_TABLES)
async def test_scoped_to_one_tenant_the_role_cannot_write_another(store, two, table):
    a, b = two
    async with store.pool.acquire() as con:
        with pytest.raises(Exception, match="row-level security"):
            async with con.transaction():
                await _as_tenant_role(con, a.id)
                await con.execute(*_insert(table, b.id))
        with pytest.raises(Exception, match="row-level security"):
            async with con.transaction():
                await _as_tenant_role(con, a.id)
                await con.execute(f"UPDATE {table} SET tenant_id = $1", b.id)  # move A's rows to B


def _insert(table: str, tenant_id: str) -> tuple:
    now = datetime.now(UTC)
    return {
        "credentials": (("INSERT INTO credentials (tenant_id, connector, field_name, ciphertext, "
                        "wrapped_key, key_id) VALUES ($1, 'paypal', 'client_id', '\\x00', '\\x00', 'k')"),
                        tenant_id),
        "usage": ("INSERT INTO usage (tenant_id, hour, surface, requests) VALUES ($1, $2, 'x', 1)",
                  tenant_id, now),
        "plans": (("INSERT INTO plans (tenant_id, name, monthly_requests) VALUES ($1, 'x', 1) "
                  "ON CONFLICT (tenant_id) DO UPDATE SET name = 'x'"), tenant_id),
        "reconciliation_runs": (("INSERT INTO reconciliation_runs (id, tenant_id, kind, name, surface, "
                                "status, started_at, finished_at) VALUES ('run_rls_probe', $1, "
                                "'across', 'rails', 'rest', 'ok', $2, $2)"), tenant_id, now),
        "support_conversations": (("INSERT INTO support_conversations (id, tenant_id, messages) "
                                   "VALUES ('sup_rls_probe', $1, '[]')"), tenant_id),
        "support_tickets": (("INSERT INTO support_tickets (id, tenant_id, severity, category, "
                             "summary) VALUES ('tkt_rls_probe', $1, 'sev3', 'other', 'probe')"),
                            tenant_id),
        "support_replies": (("INSERT INTO support_replies (id, tenant_id, ticket_id, operator, body, "
                             "sent) VALUES ('rpl_rls_probe', $1, 't', 'o', 'b', true)"), tenant_id),
        "import_files": (("INSERT INTO import_files (id, tenant_id, kind, filename, format, layout, "
                          "mapping, sha256, row_count, expires_at) VALUES ('imp_rls_probe', $1, "
                          "'bank_deposits', 'f.csv', 'csv', 'custom', '{}', 'probe', 0, $2)"),
                         tenant_id, now),
        "import_rows": (("INSERT INTO import_rows (file_id, tenant_id, kind, n, row_date, data) "
                         "VALUES ('imp_rls_probe', $1, 'bank_deposits', 1, $2, '{}')"),
                        tenant_id, now.date()),
        "import_layouts": (("INSERT INTO import_layouts (tenant_id, name, kind, mapping) "
                            "VALUES ($1, 'rls-probe', 'bank_deposits', '{}')"), tenant_id),
        "access_log": (("INSERT INTO access_log (tenant_id, credential, ip, network, surface) "
                        "VALUES ($1, 'okw_rlsprobe', '203.0.113.9', '203.0.113.0/24', 'rest:x')"),
                       tenant_id),
        "access_alerts": (("INSERT INTO access_alerts (id, tenant_id, kind, credential) "
                           "VALUES ('alr_rls_probe', $1, 'volume', 'okw_rlsprobe')"), tenant_id),
        "notify_settings": (("INSERT INTO notify_settings (tenant_id, finding_emails) VALUES ($1, false) "
                             "ON CONFLICT (tenant_id) DO UPDATE SET finding_emails = false"), tenant_id),
        "daily_checks": (("INSERT INTO daily_checks (tenant_id, checked_at) VALUES ($1, now()) "
                          "ON CONFLICT (tenant_id) DO UPDATE SET checked_at = now()"), tenant_id),
        "mail_told": (("INSERT INTO mail_told (tenant_id, told) VALUES ($1, '{\"at\": \"rls-probe\"}') "
                       "ON CONFLICT (tenant_id) DO UPDATE SET told = '{\"at\": \"rls-probe\"}'"), tenant_id),
        "exception_decisions": (("INSERT INTO exception_decisions (id, seq, tenant_id, kind, name, "
                                 "item_key, status, actor_tenant_id, actor_name, credential, run_id, "
                                 "idempotency_key, request_hash, created_at) VALUES ('dec_rls_probe_' || $1, "
                                 "1, $1, 'pair', 'batches_deposits', 'rlsprobe', 'assigned', $1, 'x', "
                                 "'session', 'run_x', 'rls-probe', 'h', $2)"), tenant_id, now),
        "webhook_endpoints": (("INSERT INTO webhook_endpoints (id, tenant_id, url, ciphertext, wrapped_key, "
                               "key_id, hint, created_at, created_by) VALUES ('whe_rls_probe', $1, "
                               "'https://x.example/', '\\x00', '\\x00', 'k', 'whsec_x', $2, 'session')"),
                              tenant_id, now),
        "webhook_events": (("INSERT INTO webhook_events (id, tenant_id, merchant_id, type, created_at, body) "
                            "VALUES ('evt_rls_probe', $1, $1, 'open_item.opened', $2, '{}')"), tenant_id, now),
        "webhook_deliveries": (("INSERT INTO webhook_deliveries (endpoint_id, event_id, tenant_id, event_at) "
                                "VALUES ('whe_rls_probe', 'evt_rls_probe', $1, $2)"), tenant_id, now),
        "exception_suggestions": (("INSERT INTO exception_suggestions (id, tenant_id, kind, name, item_key, "
                                   "terms, run_id, reads_files, status, note, evidence, confidence, model, "
                                   "actor_tenant_id, actor_name, credential, created_at) VALUES "
                                   "('sug_rls_probe_' || $1, $1, 'pair', 'batches_deposits', 'rlsprobe', '[]', "
                                   "'run_x', false, 'none', 'x', '[]', 'low', 'm', $1, 'x', 'session', $2)"),
                                  tenant_id, now),
    }[table]


@needs_db
@pytest.mark.parametrize("table", ["tenants", "api_keys", "sessions", "accounts", "signups",
                                   "operator_factors", "operator_actions", "billing",
                                   "billing_checkouts", "billing_customers", "billing_payments",
                                   "billing_disputes"])
async def test_the_role_cannot_read_the_identity_tables(store, table):
    async with store.pool.acquire() as con:
        with pytest.raises(Exception, match="permission denied"):
            async with con.transaction():
                await _as_tenant_role(con, "ten_anything")
                await con.fetch(f"SELECT * FROM {table} LIMIT 1")


@needs_db
@pytest.mark.parametrize("ending", ["commit", "error"])
async def test_a_scope_never_outlives_its_transaction(store, two, ending):
    """Pooled connections are shared by every tenant: what one request set
    must be gone before the connection serves the next."""
    a, _ = two
    pool = store.pool
    async with pool.acquire() as con:
        login = await con.fetchval("SELECT current_user")
        try:
            async with con.transaction():
                await pg._enter_scope(con, [a.id])
                assert await con.fetchval("SELECT current_user") == TENANT_ROLE
                if ending == "error":
                    raise RuntimeError("the request failed half way")
        except RuntimeError:
            pass
        assert await con.fetchval("SELECT current_user") == login
        assert await con.fetchval("SELECT coalesce(current_setting('okwan.tenant_ids', true), '')") == ""


# ── a connection goes back to the pool without a reset ─────────────────
# asyncpg's default reset sends a statement each time a connection is
# returned: one more round trip to the database on every read. The store
# returns connections with nothing to reset (postgres._returned), which is
# safe only while nothing it sends outlives a transaction.

_LASTING = {
    "a session advisory lock": r"pg_(?:try_)?advisory_lock(?:_shared)?\s*\(",
    "a session setting": r"set_config\([^)]*,\s*(?:false|is_local\s*=>\s*false)\s*\)",
    "a SET statement": r"(?:\.(?:execute|fetch\w*)\(\s*f?[\"']|;)\s*SET\b",
    "a LISTEN": r"\bLISTEN\b|\badd_listener\(",
    "a cursor": r"\.cursor\(|\bWITH\s+HOLD\b",
    "a temporary table": r"\bCREATE\s+(?:TEMP|TEMPORARY)\b",
}


def test_the_store_sets_nothing_that_outlives_a_transaction():
    source = Path(pg.__file__).read_text()
    schema = Path(pg.__file__).with_name("schema.sql").read_text()
    for name, text in (("the store", source), ("the migration", schema)):
        found = {what: re.findall(rx, text) for what, rx in _LASTING.items()}
        assert not any(found.values()), f"session state {name} would leave on a returned connection: {found}"
        # Every set_config is transaction-local, written out, never a parameter.
        calls = re.findall(r"set_config\([^)]*\)", text)
        assert all(re.search(r",\s*true\s*\)$", c) for c in calls), f"{name}: a set_config not plainly local: {calls}"
    assert not re.findall(r"(?im)^\s*(?:SET|RESET)\s", schema), "the migration sets a session setting"
    assert "reset=_returned" in source and "connection_class=_Connection" in source


def test_the_guard_finds_what_it_looks_for():
    """Each pattern catches the thing it names, so a clean pass means something."""
    lasting = [
        "await con.fetchval(\"SELECT pg_advisory_lock(1)\")",
        "await con.execute(\"SELECT pg_try_advisory_lock(1)\")",
        "await con.execute(\"SELECT set_config('role', $1, false)\", r)",
        "await con.execute(\"SET statement_timeout = 5000\")",
        "await con.execute('SET ROLE okwan_tenant')",
        "await con.execute(\"LISTEN changes\")",
        "async for row in con.cursor(\"SELECT 1\"):",
        "DECLARE c CURSOR WITH HOLD FOR SELECT 1",
        "await con.add_listener('changes', on_change)",
        "\"SELECT set_config('jit', 'off', is_local => false)\"",
        "await con.execute(\"SELECT 1; SET work_mem = '64MB'\")",
        "await con.execute(\"CREATE TEMP TABLE scratch (id int)\")",
    ]
    for line in lasting:
        assert any(re.search(rx, line) for rx in _LASTING.values()), line
    harmless = [
        "await con.fetchval(\"SELECT pg_try_advisory_xact_lock(hashtextextended($1, 0))\", k)",
        "\"SELECT set_config('okwan.tenant_ids', $1, true), set_config('role', $2, true)\"",
        "\"UPDATE sessions SET last_seen_at = now() WHERE token_hash = $1\"",
        "\"SET kind = EXCLUDED.kind, mapping = EXCLUDED.mapping, updated_at = now() \"",
        "await con.execute(\"RESET ALL\")",
    ]
    for line in harmless:
        assert not any(re.search(rx, line) for rx in _LASTING.values()), line


@needs_db
async def test_a_connection_goes_back_to_the_pool_without_a_round_trip(store):
    sent: list[str] = []

    def log(q):
        sent.append(q.query)

    async with store.pool.acquire() as con:
        pid = await con.fetchval("SELECT pg_backend_pid()")
        con.add_query_logger(log)
    assert sent == [], f"returning a connection sent {sent}"
    async with store.pool.acquire() as con:
        con.remove_query_logger(log)
        assert await con.fetchval("SELECT pg_backend_pid()") == pid, "not the connection just returned"


@needs_db
@pytest.mark.parametrize("state", ["open", "failed"])
async def test_a_connection_returned_inside_a_scope_comes_back_without_it(store, two, state):
    """A request that ends with its transaction still open (or failed) gives
    the connection back rolled back: no scope, no role, no transaction."""
    a, _ = two
    async with store.pool.acquire() as con:
        login = await con.fetchval("SELECT current_user")
        pid = await con.fetchval("SELECT pg_backend_pid()")
        await con.execute("BEGIN")
        await pg._enter_scope(con, [a.id])
        assert await con.fetchval("SELECT current_user") == TENANT_ROLE
        if state == "failed":
            with pytest.raises(asyncpg.PostgresError):
                await con.execute("SELECT 1 / 0")
    async with store.pool.acquire() as con:
        assert await con.fetchval("SELECT pg_backend_pid()") == pid, "not the connection just returned"
        assert not con.is_in_transaction()
        assert await con.fetchval("SELECT current_user") == login
        assert await con.fetchval("SELECT coalesce(current_setting('okwan.tenant_ids', true), '')") == ""


@needs_db
async def test_the_store_reads_through_the_wall(store, two):
    """The store's own scoped connection: no WHERE in sight, one tenant's rows."""
    a, b = two
    async with store._scoped(a.id) as con:
        assert await con.fetchval("SELECT current_user") == TENANT_ROLE
        for table in TENANT_TABLES:
            assert {r["tenant_id"] for r in await con.fetch(f"SELECT tenant_id FROM {table}")} == {a.id}
    assert (await store.credentials_for(b.id, "stripe", ("secret_key",)))["secret_key"] == "sk_Rival"


@needs_db
async def test_the_api_refuses_to_start_without_the_wall(store):
    """Fail closed: a database where a tenant table lost its row-level
    security is one the store will not serve from."""
    other = PostgresStore(DSN, EnvMasterKey(new_key()))
    async with store.pool.acquire() as con:
        await con.execute("ALTER TABLE credentials DISABLE ROW LEVEL SECURITY")
        try:
            with pytest.raises(IsolationUnavailable, match="credentials"):
                await other.connect(migrate=False)
        finally:
            await con.execute("ALTER TABLE credentials ENABLE ROW LEVEL SECURITY")
            await other.close()
    await other.connect(migrate=False)  # and starts again once it is back
    await other.close()


@needs_db
async def test_comma_in_a_tenant_id_cannot_widen_a_scope(store):
    async with store.pool.acquire() as con, con.transaction():
        with pytest.raises(ValueError, match="comma"):
            await pg._enter_scope(con, ["ten_a,ten_b"])
