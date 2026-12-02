"""Durable credential store on Postgres.

Same Store interface as MemoryStore, so nothing above it changes. The
vault belongs in its own database rather than alongside business data:
`postgres.sql.query` runs caller-supplied read-only SQL against whatever
DSN it is handed, and tenant secrets should not be reachable from a
connector at all.

Key lookup is by hash with a partial index on active keys, so
authenticating a request stays O(1) as tenants accumulate.

Tenants are kept apart twice. Every query names its tenant in a WHERE
clause, and every read or write of a tenant's own data also runs as the
restricted TENANT_ROLE inside a transaction scoped to that tenant, where
row-level security (schema.sql) hides every other tenant's rows. Either
wall alone keeps a tenant's data from another; tests/test_tenant_rls.py
proves each one, and scripts/plant_leaks.py shows each holding while the
other is broken.
"""
from __future__ import annotations

import asyncio
import json
import random
import uuid
from collections.abc import AsyncIterator, Callable, Collection, Iterable
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import asyncpg
from okwan_core import versions

from . import access as access_rules
from . import accounts, apikey
from .access import Seen
from .accounts import AccountRefused
from .crypto import new_key, open_sealed, seal
from .keys import MasterKeyProvider
from .models import (
    CLOSED_STATUSES,
    IMPORT_KEPT_MONTHS,
    ITEM_DECISIONS_MAX,
    ITEM_SUGGESTIONS_MAX,
    KEY_SCOPES,
    LAYOUTS_KEPT,
    NOTIFY_DEFAULTS,
    RUNS_KEPT,
    SKIPPED_ROWS_KEPT,
    SUPPORT_KEPT_DAYS,
    WEBHOOK_ENDPOINTS_MAX,
    ApiKey,
    DailyCheck,
    Decision,
    DecisionConflict,
    DuplicateImport,
    EndpointsFull,
    FilesGone,
    HistoryFull,
    ImportFile,
    ItemBusy,
    ItemGone,
    RunRecord,
    SandboxFull,
    SandboxRefused,
    SealedCredential,
    Suggestion,
    SuggestionAnswered,
    SuggestionsFull,
    SupportConversation,
    SupportTicket,
    Tenant,
    WebhookClaim,
    WebhookEndpoint,
    WebhookEvent,
    add_months,
    new_unsubscribe_token,
)
from .store import NO_RAILS, SANDBOX_NAME, _sandboxable, _stampable
from .usage import (
    CHECKOUTS_LISTED,
    DEFAULT_PLAN,
    DISPUTE_ENDED,
    DISPUTE_NEEDS,
    DISPUTE_NOTICE_HELD,
    NOT_ROOT_PLAN,
    PLANS,
    UNMATCHED_PAYMENT_KEPT,
    UNPAID_CHECKOUT_KEPT,
    PlanRefused,
    hour_bucket,
)

SCHEMA = (Path(__file__).parent / "schema.sql").read_text()

#: The role every read and write of a tenant's own data runs as. It cannot
#: log in, owns nothing, does not bypass row-level security, and holds
#: privileges on TENANT_TABLES only.
TENANT_ROLE = "okwan_tenant"

#: Tables holding a tenant's own data. Each has row-level security with one
#: policy: a row is visible, and may be written, only while its tenant_id
#: is in the transaction's scope.
TENANT_TABLES = (
    "credentials", "usage", "plans", "reconciliation_runs",
    "support_conversations", "support_tickets", "support_replies",
    "import_files", "import_rows", "import_layouts", "access_log", "access_alerts",
    "notify_settings",
    "daily_checks",
    "exception_decisions",
    "exception_suggestions",
    "mail_told",
    "webhook_endpoints",
    "webhook_events",
    "webhook_deliveries",
)


class IsolationUnavailable(RuntimeError):
    """The database cannot enforce tenant isolation; refuse to serve."""


async def _enter_scope(con, tenant_ids: Iterable[str]) -> None:
    """Become TENANT_ROLE, limited to these tenants, until the transaction ends.

    Both settings are transaction-local, so a pooled connection goes back
    to the pool as the login role with no scope: nothing one request sets
    can be inherited by the next. One round trip for both.
    """
    ids = list(tenant_ids)
    if any("," in t for t in ids):
        raise ValueError("a tenant id cannot contain a comma")
    await con.execute(
        "SELECT set_config('okwan.tenant_ids', $1, true), set_config('role', $2, true)",
        ",".join(ids), TENANT_ROLE,
    )


class _Connection(asyncpg.Connection):
    """A pooled connection that notes when asyncpg itself changed a session
    setting. The first time a connection meets a type it has no codec for,
    asyncpg looks the type up with `jit` turned off for the session and then
    set back (`Connection._introspect_types`), inside whatever transaction
    is open, a tenant's own. The value is the old one, but the setting is
    the session's from then on, so `_returned` resets that connection
    (attacker's pass, 2026-12-02; tests/test_pool_reset_attacks.py)."""

    _session_changed = False

    async def _introspect_types(self, *args, **kwargs):
        self._session_changed = True
        return await super()._introspect_types(*args, **kwargs)


async def _returned(con: _Connection) -> None:
    """What a connection needs on its way back to the pool: almost always
    nothing.

    Before calling this, asyncpg's pool rolls back a transaction left open,
    ending any scope and role it held. Its default reset would then send one
    more statement every time (release advisory locks, close cursors,
    unlisten, RESET ALL): a round trip to the database on every read, which
    at the API's distance from the database is a fifth to a third of a
    page's wait. This store leaves nothing for it to undo. The scope and
    role are transaction-local (`_enter_scope`), every advisory lock is a
    transaction lock, and nothing it sends sets a session setting, listens
    or holds a cursor. asyncpg's own type lookup does set one, rarely, and
    only then is the connection reset. tests/test_tenant_rls.py and
    tests/test_pool_reset_attacks.py keep it so.
    """
    if con._session_changed:
        con._session_changed = False
        await con.execute("RESET ALL")


class _Lost(Exception):
    """Raised inside a transaction to roll it back."""


def _tenant(row) -> Tenant:
    return Tenant(
        id=row["id"],
        name=row["name"],
        parent_id=row["parent_id"],
        created_at=row["created_at"],
        api_version=row["api_version"],
        sandbox=row["sandbox"],
        sandbox_of=row["sandbox_of"],
    )


#: How many times a start runs the schema before giving up on a race.
MIGRATE_TRIES = 8


def _raced(exc: asyncpg.PostgresError) -> bool:
    """Whether a schema run was aborted by another one running beside it."""
    if isinstance(exc, asyncpg.DeadlockDetectedError | asyncpg.DuplicateTableError | asyncpg.DuplicateObjectError
                  | asyncpg.DuplicateFunctionError | asyncpg.DuplicateColumnError):
        return True
    said = str(exc)
    return "tuple concurrently updated" in said or ("duplicate key value" in said and "pg_" in said)


#: A dispute's row, as every reader gets it.
_DISPUTE = ("dispute_id, kind, charge_id, tenant_id, okwan, amount_minor, currency, reason, status, due_by, "
            "has_evidence, submitted, opened_at, disputed_at, closed_at, event_at, told, reminded_at, claimed_at")
#: `usage.dispute_heard` in SQL, with the ended states as $1.
_HEARD = ("(CASE WHEN status = ANY($1::text[]) THEN status ELSE "
          "(CASE WHEN starts_with(status, 'warning_') THEN 'inquiry' WHEN starts_with(status, 'appeal_') THEN 'appeal' "
          "ELSE 'open' END) || (CASE WHEN okwan THEN '' ELSE ':unmatched' END) END)")
#: Remember a Stripe customer as an account's. The first link is kept.
_LINK_CUSTOMER = ("INSERT INTO billing_customers (customer_id, tenant_id) VALUES ($1, $2) "
                  "ON CONFLICT (customer_id) DO NOTHING")


class PostgresStore:
    """Async store. Call `await connect()` before use."""

    def __init__(self, dsn: str, master: MasterKeyProvider) -> None:
        self._dsn = dsn
        self._master = master
        self._pool: asyncpg.Pool | None = None
        #: The names of the checks that read imported files, asked for when
        #: a file is removed (the API sets it from its registry). A run of
        #: one goes with the tenant's files even when it was stored without
        #: the mark, by a release from before the mark existed.
        self.file_checks: Callable[[], Collection[str]] = tuple

    async def connect(self, migrate: bool = True) -> PostgresStore:
        self._pool = await asyncpg.create_pool(
            self._dsn, min_size=1, max_size=5, reset=_returned, connection_class=_Connection)
        if migrate:
            await self._migrate()
        await self._check_isolation()
        return self

    async def _migrate(self) -> None:
        """Run schema.sql, trying again when another start got in the way.

        Every step in it checks before it changes anything, so against a
        current database a start takes no exclusive table lock. The first
        start after a schema change does, and can meet autovacuum or an
        instance still serving during a deploy; and two instances starting
        at once run the same statements side by side. Postgres then aborts
        one side (a deadlock, "tuple concurrently updated" for a function
        both replace, a duplicate for a table both create), and here that
        side tries again: every step is safe to run twice.
        """
        for attempt in range(1, MIGRATE_TRIES + 1):
            try:
                async with self.pool.acquire() as con:
                    await con.execute(SCHEMA)
                return
            except asyncpg.PostgresError as exc:
                if attempt == MIGRATE_TRIES or not _raced(exc):
                    raise
                await asyncio.sleep(0.2 * attempt + random.random() * 0.3)

    async def _check_isolation(self) -> None:
        """Fail closed: never serve while the database could not keep
        tenants apart. Checked on every connect, migrating or not."""
        async with self.pool.acquire() as con:
            role = await con.fetchrow(
                "SELECT rolsuper, rolbypassrls, rolcanlogin FROM pg_roles WHERE rolname = $1",
                TENANT_ROLE,
            )
            unprotected = await con.fetch(
                "SELECT c.relname FROM pg_class c "
                "WHERE c.relname = ANY($1::text[]) AND c.relnamespace = current_schema()::regnamespace "
                "AND NOT (c.relrowsecurity AND EXISTS ("
                " SELECT 1 FROM pg_policies p WHERE p.schemaname = current_schema()"
                " AND p.tablename = c.relname AND p.policyname = 'tenant_scope'))",
                list(TENANT_TABLES),
            )
        if role is None:
            raise IsolationUnavailable(f"role {TENANT_ROLE} does not exist; run the migration")
        if role["rolsuper"] or role["rolbypassrls"] or role["rolcanlogin"]:
            raise IsolationUnavailable(
                f"role {TENANT_ROLE} must be NOSUPERUSER NOBYPASSRLS NOLOGIN"
            )
        if unprotected:
            names = ", ".join(r["relname"] for r in unprotected)
            raise IsolationUnavailable(f"row-level security is off for: {names}")

    @asynccontextmanager
    async def _scoped(self, *tenant_ids: str) -> AsyncIterator[asyncpg.Connection]:
        """A connection in a transaction that can see only these tenants' data."""
        async with self.pool.acquire() as con, con.transaction():
            await _enter_scope(con, tenant_ids)
            yield con

    async def close(self) -> None:
        if self._pool is not None:
            await self._pool.close()
            self._pool = None

    @property
    def pool(self) -> asyncpg.Pool:
        if self._pool is None:
            raise RuntimeError("store is not connected — await store.connect()")
        return self._pool

    # ── tenants ─────────────────────────────────────────────────────

    async def create_tenant(self, name: str, parent_id: str | None = None, *,
                            api_version: str | None = None) -> Tenant:
        """Create a tenant, optionally as a child of an existing one.

        The parent must exist; the foreign key enforces that rather than a
        prior read, so two concurrent creates cannot both pass a check
        against a parent one of them is deleting.
        """
        _stampable(parent_id, api_version)
        tenant_id = f"ten_{uuid.uuid4().hex[:16]}"
        try:
            # A merchant is answered as the account that made it is; a new
            # account in the newest version, or on the day it is stamped with.
            # A parent that is not there leaves the newest, and the foreign key
            # refuses the row.
            row = await self.pool.fetchrow(
                "INSERT INTO tenants (id, name, parent_id, api_version, sandbox) VALUES ($1, $2, $3, "
                "COALESCE((SELECT api_version FROM tenants WHERE id = $3), $4), "
                "COALESCE((SELECT sandbox FROM tenants WHERE id = $3), false)) "
                "RETURNING id, name, parent_id, created_at, api_version, sandbox, sandbox_of",
                tenant_id, name, parent_id, api_version or versions.current(),
            )
        except asyncpg.ForeignKeyViolationError:
            raise KeyError(f"unknown parent tenant {parent_id!r}") from None
        return _tenant(row)

    async def create_in_sandbox(self, name: str, parent_id: str, *, max_tenants: int,
                                only_if_empty: bool = False) -> Tenant | None:
        """A tenant made under `parent_id`, in a sandbox, while the sandbox
        holds fewer than `max_tenants` (SandboxFull otherwise). With
        `only_if_empty`, only while the parent has no tenant under it; None
        when it has one.

        The count and the write are one transaction holding the sandbox's
        lock, so requests at once, from any instance of the API, are counted
        one after the other: each sees what the one before it made. The row
        is stamped when it is written (clock_timestamp), in that order, not
        when its transaction began waiting.
        """
        tenant_id = f"ten_{uuid.uuid4().hex[:16]}"
        async with self.pool.acquire() as con, con.transaction():
            root = await con.fetchrow(
                "WITH RECURSIVE up AS (SELECT id, parent_id, sandbox FROM tenants WHERE id = $1 "
                "UNION ALL SELECT t.id, t.parent_id, t.sandbox FROM tenants t JOIN up ON t.id = up.parent_id) "
                "SELECT id, sandbox FROM up WHERE parent_id IS NULL", parent_id)
            if root is None:
                raise KeyError(f"unknown parent tenant {parent_id!r}")
            if not root["sandbox"]:
                raise SandboxRefused("not in a sandbox")
            await con.execute("SELECT pg_advisory_xact_lock(hashtextextended($1, 0))", f"sandbox:{root['id']}")
            if only_if_empty and await con.fetchval(
                    "SELECT EXISTS (SELECT 1 FROM tenants WHERE parent_id = $1)", parent_id):
                return None
            if len(await _subtree(con, root["id"])) >= max_tenants:
                raise SandboxFull(root["id"])
            try:
                row = await con.fetchrow(
                    "INSERT INTO tenants (id, name, parent_id, api_version, sandbox, created_at) "
                    "SELECT $1, $2, id, COALESCE(api_version, $4), sandbox, clock_timestamp() FROM tenants "
                    "WHERE id = $3 RETURNING id, name, parent_id, created_at, api_version, sandbox, sandbox_of",
                    tenant_id, name, parent_id, versions.current())
            except asyncpg.ForeignKeyViolationError:
                raise KeyError(f"unknown parent tenant {parent_id!r}") from None
        if row is None:
            raise KeyError(f"unknown parent tenant {parent_id!r}")
        return _tenant(row)

    async def get_tenant(self, tenant_id: str) -> Tenant | None:
        row = await self.pool.fetchrow(
            "SELECT id, name, parent_id, created_at, api_version, sandbox, sandbox_of FROM tenants WHERE id = $1",
            tenant_id,
        )
        return None if row is None else _tenant(row)

    async def make_sandbox(self, account_id: str) -> tuple[Tenant, bool]:
        """The account's sandbox, made the first time: (it, whether it was
        made now). Only a live account has one, on its API version; the
        unique `sandbox_of` keeps it to one when two ask at once."""
        account = await self.get_tenant(account_id)
        if account is None:
            raise KeyError(f"unknown tenant {account_id!r}")
        _sandboxable(account)
        try:
            row = await self.pool.fetchrow(
                "INSERT INTO tenants (id, name, parent_id, api_version, sandbox, sandbox_of) "
                "VALUES ($1, $2, NULL, $3, true, $4) ON CONFLICT (sandbox_of) DO NOTHING "
                "RETURNING id, name, parent_id, created_at, api_version, sandbox, sandbox_of",
                f"ten_{uuid.uuid4().hex[:16]}", SANDBOX_NAME, account.api_version, account_id)
        except asyncpg.ForeignKeyViolationError:
            raise KeyError(f"unknown tenant {account_id!r}") from None
        if row is not None:
            return _tenant(row), True
        found = await self.sandbox_for(account_id)
        if found is None:  # deleted between the two statements
            raise KeyError(f"unknown tenant {account_id!r}")
        return found, False

    async def sandbox_for(self, account_id: str) -> Tenant | None:
        row = await self.pool.fetchrow(
            "SELECT id, name, parent_id, created_at, api_version, sandbox, sandbox_of FROM tenants "
            "WHERE sandbox_of = $1", account_id)
        return None if row is None else _tenant(row)

    async def children_of(self, tenant_id: str) -> list[Tenant]:
        rows = await self.pool.fetch(
            "SELECT id, name, parent_id, created_at, api_version, sandbox, sandbox_of FROM tenants "
            "WHERE parent_id = $1 ORDER BY created_at",
            tenant_id,
        )
        return [_tenant(r) for r in rows]

    async def subtree(self, tenant_id: str, depth: int) -> list[Tenant]:
        """A tenant and those below it, `depth` levels down at most: the
        tenant first, then each level by id."""
        rows = await self.pool.fetch(
            "WITH RECURSIVE sub AS (SELECT id, name, parent_id, created_at, api_version, sandbox, sandbox_of, 0 AS depth "
            "FROM tenants WHERE id = $1 "
            "UNION ALL SELECT t.id, t.name, t.parent_id, t.created_at, t.api_version, t.sandbox, t.sandbox_of, sub.depth + 1 FROM tenants t "
            "JOIN sub ON t.parent_id = sub.id WHERE sub.depth < $2) "
            "SELECT id, name, parent_id, created_at, api_version, sandbox, sandbox_of FROM sub ORDER BY depth, id", tenant_id, depth)
        return [_tenant(r) for r in rows]

    async def list_tenants(self) -> list[Tenant]:
        rows = await self.pool.fetch(
            "SELECT id, name, parent_id, created_at, api_version, sandbox, sandbox_of FROM tenants ORDER BY created_at"
        )
        return [_tenant(r) for r in rows]

    # ── api keys ────────────────────────────────────────────────────

    async def issue_key(self, tenant_id: str, *, scope: str) -> tuple[str, ApiKey]:
        if scope not in KEY_SCOPES:
            raise ValueError(f"a key's scope is one of {KEY_SCOPES}, not {scope!r}")
        # The tenant decides the kind of key: a sandbox's are test keys.
        sandbox = await self.pool.fetchval("SELECT sandbox FROM tenants WHERE id = $1", tenant_id)
        full, prefix, hash_hex = apikey.generate(test=bool(sandbox))
        key_id = f"key_{uuid.uuid4().hex[:16]}"
        row = await self.pool.fetchrow(
            "INSERT INTO api_keys (id, tenant_id, prefix, hash_hex, scope) "
            "VALUES ($1, $2, $3, $4, $5) RETURNING created_at",
            key_id, tenant_id, prefix, hash_hex, scope,
        )
        return full, ApiKey(
            id=key_id, tenant_id=tenant_id, prefix=prefix,
            hash_hex=hash_hex, created_at=row["created_at"], scope=scope,
        )

    async def revoke_key(self, key_id: str) -> None:
        result = await self.pool.execute(
            "UPDATE api_keys SET revoked_at = now() "
            "WHERE id = $1 AND revoked_at IS NULL",
            key_id,
        )
        if result.endswith("0"):
            raise KeyError(f"unknown or already-revoked key {key_id!r}")

    async def tenant_for_key(self, full_key: str) -> Tenant | None:
        found = await self.access_for_key(full_key)
        return found[0] if found else None

    async def access_for_key(self, full_key: str) -> tuple[Tenant, str] | None:
        """The key's tenant and what the key may do. Indexed hash lookup —
        no scan over keys, no timing signal."""
        row = await self.pool.fetchrow(
            "SELECT t.id, t.name, t.parent_id, t.created_at, t.api_version, t.sandbox, t.sandbox_of, k.scope "
            "FROM api_keys k JOIN tenants t ON t.id = k.tenant_id "
            "WHERE k.hash_hex = $1 AND k.revoked_at IS NULL",
            apikey.hash_key(full_key),
        )
        return None if row is None else (_tenant(row), row["scope"])

    # ── credentials ─────────────────────────────────────────────────

    async def put_credential(
        self, tenant_id: str, connector: str, field_name: str, value: str
    ) -> None:
        if await self.pool.fetchval("SELECT sandbox FROM tenants WHERE id = $1", tenant_id):
            raise SandboxRefused(NO_RAILS)
        data_key = new_key()
        record = SealedCredential(
            tenant_id=tenant_id, connector=connector, field_name=field_name,
            ciphertext=b"", wrapped_key=b"", key_id=self._master.key_id,
        )
        async with self._scoped(tenant_id) as con:
            await con.execute(
                "INSERT INTO credentials "
                "(tenant_id, connector, field_name, ciphertext, wrapped_key, key_id) "
                "VALUES ($1, $2, $3, $4, $5, $6) "
                "ON CONFLICT (tenant_id, connector, field_name) DO UPDATE SET "
                "ciphertext = EXCLUDED.ciphertext, "
                "wrapped_key = EXCLUDED.wrapped_key, "
                "key_id = EXCLUDED.key_id, updated_at = now()",
                tenant_id, connector, field_name,
                seal(data_key, value.encode(), aad=record.aad),
                self._master.wrap(data_key),
                self._master.key_id,
            )

    async def credentials_for(
        self, tenant_id: str, connector: str, fields: tuple[str, ...]
    ) -> dict[str, str]:
        return (await self.credentials_many(tenant_id, {connector: fields}))[connector]

    async def credentials_many(
        self, tenant_id: str, wanted: dict[str, tuple[str, ...]]
    ) -> dict[str, dict[str, str]]:
        """Several connectors' credentials in one scoped read: what a query
        or reconciliation loads up front. A missing field reads as "", and
        so does every field of a sandbox's, whatever is stored."""
        if await self.pool.fetchval("SELECT sandbox FROM tenants WHERE id = $1", tenant_id):
            return {connector: {name: "" for name in fields} for connector, fields in wanted.items()}
        async with self._scoped(tenant_id) as con:
            rows = await con.fetch(
                "SELECT connector, field_name, ciphertext, wrapped_key, key_id FROM credentials "
                "WHERE tenant_id = $1 AND connector = ANY($2::text[])",
                tenant_id, list(wanted),
            )
        found = {(r["connector"], r["field_name"]): r for r in rows}
        out: dict[str, dict[str, str]] = {}
        for connector, fields in wanted.items():
            out[connector] = {}
            for name in fields:
                row = found.get((connector, name))
                out[connector][name] = "" if row is None else self._open(tenant_id, row)
        return out

    def _open(self, tenant_id: str, row) -> str:
        record = SealedCredential(
            tenant_id=tenant_id, connector=row["connector"], field_name=row["field_name"],
            ciphertext=bytes(row["ciphertext"]),
            wrapped_key=bytes(row["wrapped_key"]),
            key_id=row["key_id"],
        )
        data_key = self._master.unwrap(record.wrapped_key)
        return open_sealed(data_key, record.ciphertext, aad=record.aad).decode()

    async def delete_credential(
        self, tenant_id: str, connector: str, field_name: str
    ) -> None:
        async with self._scoped(tenant_id) as con:
            await con.execute(
                "DELETE FROM credentials "
                "WHERE tenant_id = $1 AND connector = $2 AND field_name = $3",
                tenant_id, connector, field_name,
            )

    # ── usage ───────────────────────────────────────────────────────

    async def record_request(self, tenant_id: str, surface: str) -> None:
        """Increment the current hour's counter.

        Upsert rather than insert-per-request: a row per API call is write
        amplification the moment anyone has traffic, and no plan bills by
        the second.
        """
        async with self._scoped(tenant_id) as con:
            await con.execute(
                "INSERT INTO usage (tenant_id, hour, surface, requests) "
                "VALUES ($1, $2, $3, 1) "
                "ON CONFLICT (tenant_id, hour, surface) DO UPDATE SET "
                "requests = usage.requests + 1",
                tenant_id, hour_bucket(), surface,
            )

    async def usage_since(self, root_id: str, since) -> int:
        """Requests across a tenant and everything it provisioned.

        The subtree is read as the login role (the hierarchy is identity,
        not a tenant's data), then the counters as TENANT_ROLE scoped to
        exactly that subtree, in one transaction.
        """
        async with self.pool.acquire() as con, con.transaction():
            ids = await _subtree(con, root_id)
            await _enter_scope(con, ids)
            # SUM over bigint reads back as a Decimal: an int, as the memory store answers.
            return int(await con.fetchval(
                "SELECT COALESCE(SUM(requests), 0) FROM usage "
                "WHERE tenant_id = ANY($1::text[]) AND hour >= $2",
                ids, since,
            ))

    async def surface_usage_since(self, root_id: str, since, surface: str) -> int:
        """Requests on one surface across a tenant and everything it
        provisioned, read as `usage_since` is."""
        async with self.pool.acquire() as con, con.transaction():
            ids = await _subtree(con, root_id)
            await _enter_scope(con, ids)
            return int(await con.fetchval(
                "SELECT COALESCE(SUM(requests), 0) FROM usage "
                "WHERE tenant_id = ANY($1::text[]) AND hour >= $2 AND surface = $3",
                ids, since, surface,
            ))

    async def usage_buckets(
        self, root_id: str, since
    ) -> list[tuple[str, datetime, str, int]]:
        """The hourly counters behind `usage_since`, per tenant and surface,
        so a dashboard can show where a subtree's allowance went."""
        async with self.pool.acquire() as con, con.transaction():
            ids = await _subtree(con, root_id)
            await _enter_scope(con, ids)
            rows = await con.fetch(
                "SELECT tenant_id, hour, surface, requests FROM usage "
                "WHERE tenant_id = ANY($1::text[]) AND hour >= $2 "
                "ORDER BY tenant_id, hour, surface",
                ids, since,
            )
        return [(r["tenant_id"], r["hour"], r["surface"], r["requests"]) for r in rows]

    # ── reconciliation runs ─────────────────────────────────────────

    async def add_run(
        self, tenant_id: str, *, kind: str, name: str, surface: str, status: str,
        started_at: datetime, finished_at: datetime, summary: dict | None,
        rows: list | None, error: str | None, reads_files: bool = False,
        files: Collection[str] | None = None, now: datetime | None = None,
    ) -> RunRecord:
        """Insert, then prune to the newest RUNS_KEPT for the same tenant,
        kind and name, in one transaction: history is bounded by
        construction, never by a job that might not run.

        `files`: the imports whose rows the run holds. It is stored only
        while every one of them is still there (FilesGone otherwise). The
        rows of those files are locked for the length of this transaction,
        so a delete of one either comes first, and the run is refused, or
        waits and then takes the run with the file. A check already
        reading when its file was deleted can no longer store, after the
        delete, a result that quotes it."""
        run_id = f"run_{uuid.uuid4().hex[:16]}"
        try:
            async with self._scoped(tenant_id) as con:
                if files:
                    await con.execute(_RUNS_FIRST)
                    live = await con.fetch(
                        "SELECT id FROM import_files WHERE tenant_id = $1 AND id = ANY($2::text[]) "
                        "AND expires_at > $3 FOR SHARE", tenant_id, list(set(files)), now or datetime.now(UTC))
                    if len(live) < len(set(files)):
                        raise FilesGone("a file this run read is no longer there")
                row = await con.fetchrow(
                    "INSERT INTO reconciliation_runs (id, tenant_id, kind, name, surface, "
                    "status, started_at, finished_at, summary, rows, error, reads_files) "
                    "VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9::jsonb, $10::jsonb, $11, $12) "
                    f"RETURNING {_RUN_COLS}",
                    run_id, tenant_id, kind, name, surface, status, started_at, finished_at,
                    _dumps(summary), _dumps(rows), error, reads_files,
                )
                # The newest RUNS_KEPT of the new run's own status, by when
                # each read: failed runs never push out a good one.
                await con.execute(
                    "DELETE FROM reconciliation_runs WHERE tenant_id = $1 AND kind = $2 "
                    "AND name = $3 AND status = $5 AND id NOT IN ("
                    " SELECT id FROM reconciliation_runs"
                    " WHERE tenant_id = $1 AND kind = $2 AND name = $3 AND status = $5"
                    " ORDER BY started_at DESC, id DESC LIMIT $4)",
                    tenant_id, kind, name, RUNS_KEPT, status,
                )
        except asyncpg.ForeignKeyViolationError:
            raise KeyError(f"unknown tenant {tenant_id!r}") from None
        return _run(row)

    async def list_runs(
        self, tenant_id: str, name: str | None = None, limit: int = 20
    ) -> list[RunRecord]:
        async with self._scoped(tenant_id) as con:
            rows = await con.fetch(
                f"SELECT {_RUN_COLS_NO_ROWS} FROM reconciliation_runs "
                "WHERE tenant_id = $1 AND ($2::text IS NULL OR name = $2) "
                "ORDER BY finished_at DESC, id DESC LIMIT $3",
                tenant_id, name, limit,
            )
        return [_run(r) for r in rows]

    async def get_run(self, tenant_id: str, run_id: str) -> RunRecord | None:
        async with self._scoped(tenant_id) as con:
            row = await con.fetchrow(
                f"SELECT {_RUN_COLS} FROM reconciliation_runs WHERE tenant_id = $1 AND id = $2",
                tenant_id, run_id,
            )
        return None if row is None else _run(row)

    async def latest_runs(
        self, tenant_ids: list[str], kind: str, name: str
    ) -> dict[str, RunRecord]:
        async with self._scoped(*tenant_ids) as con:
            rows = await con.fetch(
                f"SELECT DISTINCT ON (tenant_id) {_RUN_COLS} FROM reconciliation_runs "
                "WHERE tenant_id = ANY($1::text[]) AND kind = $2 AND name = $3 "
                "ORDER BY tenant_id, finished_at DESC, id DESC",
                list(tenant_ids), kind, name,
            )
        return {r["tenant_id"]: _run(r) for r in rows}

    async def newest_runs(
        self, tenant_ids: list[str], kind: str, name: str, *,
        ok_only: bool = False, with_rows: bool = False,
    ) -> dict[str, RunRecord]:
        """Each tenant's newest run of a check by when it started (when its
        data was read), the newest that finished well with `ok_only`; rows
        only when asked for. As MemoryStore."""
        cols = _RUN_COLS if with_rows else _RUN_COLS_NO_ROWS
        status = " AND status = 'ok'" if ok_only else ""
        async with self._scoped(*tenant_ids) as con:
            rows = await con.fetch(
                f"SELECT DISTINCT ON (tenant_id) {cols} FROM reconciliation_runs "
                f"WHERE tenant_id = ANY($1::text[]) AND kind = $2 AND name = $3{status} "
                "ORDER BY tenant_id, started_at DESC, id DESC",
                list(tenant_ids), kind, name,
            )
        return {r["tenant_id"]: _run(r) for r in rows}

    async def newest_runs_all(
        self, tenant_ids: list[str], *, ok_only: bool = False, with_rows: bool = False,
    ) -> list[RunRecord]:
        """Each (tenant, kind, name)'s newest run by when it read, in one
        statement for every check. As MemoryStore."""
        cols = _RUN_COLS if with_rows else _RUN_COLS_NO_ROWS
        status = " AND status = 'ok'" if ok_only else ""
        async with self._scoped(*tenant_ids) as con:
            rows = await con.fetch(
                f"SELECT DISTINCT ON (tenant_id, kind, name) {cols} FROM reconciliation_runs "
                f"WHERE tenant_id = ANY($1::text[]){status} "
                "ORDER BY tenant_id, kind, name, started_at DESC, id DESC",
                list(tenant_ids),
            )
        if with_rows:
            # Up to a thousand stored rows a run: each run decoded off the
            # event loop on its own, so the loop runs between them. Decoded
            # all at once, one thread held the interpreter for the whole of
            # it, and on two cores every other request waited (0.2 s for
            # fifteen runs).
            return [await asyncio.to_thread(_run, r) for r in rows]
        return [_run(r) for r in rows]

    # ── decisions on open items ─────────────────────────────────────

    async def add_decision(
        self, tenant_id: str, *, kind: str, name: str, key: str, status: str,
        owner: str | None, note: str | None, actor_tenant_id: str, actor_name: str,
        credential: str, run_id: str, reads_files: bool, idempotency_key: str,
        request_hash: str, at: datetime, terms: str = "",
        suggestion_id: str | None = None, from_suggestion: str | None = None,
    ) -> tuple[Decision, bool]:
        """Record one decision; return it and whether it was recorded
        before, by the same Idempotency-Key for the same request (a key
        used for another one raises DecisionConflict).

        The item is locked for the transaction, so its decisions are
        numbered in the order they are made and each knows the status
        before it. The lock is only tried: while another decision on the
        item is being recorded this one is refused (ItemBusy) rather than
        hold a connection waiting. An account records at most ITEM_DECISIONS_MAX on an item
        (HistoryFull) from one account. The stored run it was found in is held while the row
        goes in: a file deletion that takes the run either comes first, and
        nothing is stored (ItemGone), or waits, and its next statement takes
        this decision with the run. A decision made from a suggestion
        answers it in the same transaction: one already answered refuses the
        decision (SuggestionAnswered), so a suggestion is decided from once."""
        async with self._scoped(tenant_id) as con:
            done = await _by_idempotency(con, tenant_id, idempotency_key)
            if done is not None:
                return _replayed(done, request_hash)
            got = await con.fetchval("SELECT pg_try_advisory_xact_lock(hashtextextended($1, 0))",
                                     f"okwan:decision:{tenant_id}:{key}")
            if not got:
                raise ItemBusy("another decision on this item is being recorded")
            done = await _by_idempotency(con, tenant_id, idempotency_key)
            if done is not None:
                return _replayed(done, request_hash)
            held = await con.fetchval(
                "SELECT id FROM reconciliation_runs WHERE id = $2 AND tenant_id = $1 FOR KEY SHARE",
                tenant_id, run_id)
            if held is None:
                raise ItemGone("the stored run this item was found in is no longer there")
            last = await con.fetchrow(
                "SELECT seq, status, terms FROM exception_decisions WHERE tenant_id = $1 AND item_key = $2 "
                "ORDER BY seq DESC LIMIT 1", tenant_id, key)
            mine = await con.fetchval(
                "SELECT count(*) FROM exception_decisions WHERE tenant_id = $1 AND item_key = $2 "
                "AND actor_tenant_id = $3", tenant_id, key, actor_tenant_id)
            if mine >= ITEM_DECISIONS_MAX:
                raise HistoryFull(f"this account already recorded {ITEM_DECISIONS_MAX} decisions on this item")
            before = last is not None and last["status"] in CLOSED_STATUSES and last["terms"] == terms
            try:
                async with con.transaction():
                    row = await con.fetchrow(
                        "INSERT INTO exception_decisions (id, seq, tenant_id, kind, name, item_key, "
                        "status, prior_status, owner, note, actor_tenant_id, actor_name, credential, "
                        "run_id, reads_files, idempotency_key, request_hash, created_at, terms, "
                        "closed_before, suggestion_id, from_suggestion) VALUES ($1, $2, $3, $4, $5, $6, "
                        "$7, $8, $9, $10, $11, $12, $13, $14, $15, $16, $17, $18, $19, $20, $21, $22) "
                        f"RETURNING {_DECISION_COLS}",
                        f"dec_{uuid.uuid4().hex[:16]}", (last["seq"] if last else 0) + 1, tenant_id,
                        kind, name, key, status, last["status"] if last else None, owner, note,
                        actor_tenant_id, actor_name, credential, run_id, reads_files,
                        idempotency_key, request_hash, at, terms, before, suggestion_id,
                        from_suggestion if suggestion_id else None)
                    if suggestion_id is not None:
                        answered = await con.fetchval(
                            "UPDATE exception_suggestions SET answer = $6, answered_by_tenant_id = $7, "
                            "answered_by_name = $8, answered_credential = $9, answered_at = $10, "
                            "decision_id = $11 WHERE tenant_id = $1 AND id = $2 AND item_key = $3 "
                            "AND kind = $4 AND name = $5 AND answer IS NULL RETURNING id",
                            tenant_id, suggestion_id, key, kind, name, from_suggestion, actor_tenant_id,
                            actor_name, credential, at, row["id"])
                        if answered is None:
                            raise SuggestionAnswered("the suggestion was already answered")
            except asyncpg.UniqueViolationError:
                # The same Idempotency-Key, for another item, at the same moment.
                done = await _by_idempotency(con, tenant_id, idempotency_key)
                if done is None:
                    raise
                return _replayed(done, request_hash)
        return _decision(row), False

    async def decision_by_idempotency(self, tenant_id: str, idempotency_key: str) -> Decision | None:
        """The decision a tenant already made under this Idempotency-Key."""
        async with self._scoped(tenant_id) as con:
            return await _by_idempotency(con, tenant_id, idempotency_key)

    async def current_decisions(
        self, items: Collection[tuple[str, str]]
    ) -> dict[tuple[str, str, str, str], Decision]:
        """Each item's newest decision, for these (tenant, key) items, by
        (tenant, kind, name, key): one row an item, read from the index,
        however long its history."""
        wanted = sorted(set(items))
        if not wanted:
            return {}
        tids = sorted({t for t, _ in wanted})
        async with self._scoped(*tids) as con:
            rows = await con.fetch(
                "SELECT d.* FROM unnest($1::text[], $2::text[]) AS k(tid, key) CROSS JOIN LATERAL ("
                f" SELECT {_DECISION_COLS} FROM exception_decisions e"
                " WHERE e.tenant_id = k.tid AND e.item_key = k.key ORDER BY e.seq DESC LIMIT 1) d",
                [t for t, _ in wanted], [k for _, k in wanted])
        return {(d.tenant_id, d.kind, d.name, d.key): d for d in map(_decision, rows)}

    async def decided_on_runs(
        self, tenant_ids: list[str], run_ids: Collection[str]
    ) -> list[tuple[Decision, bool]]:
        """For each item decided against one of these stored runs: its
        newest decision against it, and whether the first decision against
        it found the item closed on the same terms. One row an item."""
        wanted = list(set(run_ids))
        if not wanted or not tenant_ids:
            return []
        async with self._scoped(*tenant_ids) as con:
            rows = await con.fetch(
                f"SELECT DISTINCT ON (tenant_id, item_key) {_DECISION_COLS}, first_value(closed_before) "
                "OVER (PARTITION BY tenant_id, item_key ORDER BY seq) AS first_before "
                "FROM exception_decisions WHERE tenant_id = ANY($1::text[]) AND run_id = ANY($2::text[]) "
                "ORDER BY tenant_id, item_key, seq DESC", list(tenant_ids), wanted)
        return [(_decision(r), r["first_before"]) for r in rows]

    async def decision_history(
        self, tenant_id: str, kind: str, name: str, key: str, limit: int = 200
    ) -> list[Decision]:
        """One item's decisions, newest first."""
        async with self._scoped(tenant_id) as con:
            rows = await con.fetch(
                f"SELECT {_DECISION_COLS} FROM exception_decisions WHERE tenant_id = $1 "
                "AND kind = $2 AND name = $3 AND item_key = $4 ORDER BY seq DESC LIMIT $5",
                tenant_id, kind, name, key, limit)
        return [_decision(r) for r in rows]

    async def closing_decisions(
        self, tenant_id: str, kind: str, name: str, limit: int = 10
    ) -> list[Decision]:
        """The newest decisions that closed an item of one check, any item."""
        async with self._scoped(tenant_id) as con:
            rows = await con.fetch(
                f"SELECT {_DECISION_COLS} FROM exception_decisions WHERE tenant_id = $1 AND kind = $2 "
                "AND name = $3 AND status IN ('explained', 'resolved') ORDER BY created_at DESC, id DESC "
                "LIMIT $4", tenant_id, kind, name, limit)
        return [_decision(r) for r in rows]

    # ── suggestions on open items ───────────────────────────────────

    async def add_suggestion(
        self, tenant_id: str, *, kind: str, name: str, key: str, terms: str, run_id: str,
        reads_files: bool, status: str, note: str, evidence: list, confidence: str, model: str,
        actor_tenant_id: str, actor_name: str, credential: str, at: datetime,
    ) -> Suggestion:
        """Keep one suggestion. Like a decision, it holds the stored run it
        was made from while it goes in: a file deletion that takes the run
        comes first, and nothing is kept (ItemGone), or waits and takes this
        suggestion with it. An account asks for at most ITEM_SUGGESTIONS_MAX
        on an item (SuggestionsFull); the item is locked for the count, tried
        and never waited for (ItemBusy)."""
        async with self._scoped(tenant_id) as con:
            got = await con.fetchval("SELECT pg_try_advisory_xact_lock(hashtextextended($1, 0))",
                                     f"okwan:suggestion:{tenant_id}:{key}")
            if not got:
                raise ItemBusy("another suggestion on this item is being kept")
            held = await con.fetchval(
                "SELECT id FROM reconciliation_runs WHERE id = $2 AND tenant_id = $1 FOR KEY SHARE",
                tenant_id, run_id)
            if held is None:
                raise ItemGone("the stored run this item was found in is no longer there")
            mine = await con.fetchval(
                "SELECT count(*) FROM exception_suggestions WHERE tenant_id = $1 AND item_key = $2 "
                "AND actor_tenant_id = $3", tenant_id, key, actor_tenant_id)
            if mine >= ITEM_SUGGESTIONS_MAX:
                raise SuggestionsFull(
                    f"this account already asked for {ITEM_SUGGESTIONS_MAX} suggestions on this item")
            row = await con.fetchrow(
                "INSERT INTO exception_suggestions (id, tenant_id, kind, name, item_key, terms, run_id, "
                "reads_files, status, note, evidence, confidence, model, actor_tenant_id, actor_name, "
                "credential, created_at) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11::jsonb, "
                f"$12, $13, $14, $15, $16, $17) RETURNING {_SUGGESTION_COLS}",
                f"sug_{uuid.uuid4().hex[:16]}", tenant_id, kind, name, key, terms, run_id, reads_files,
                status, note, _dumps(evidence), confidence, model, actor_tenant_id, actor_name,
                credential, at)
        return _suggestion(row)

    async def open_suggestion(
        self, tenant_id: str, kind: str, name: str, key: str, terms: str, run_id: str
    ) -> Suggestion | None:
        """The newest suggestion on an item, not yet answered, made from the
        same run on the same terms: asking again is answered with it."""
        async with self._scoped(tenant_id) as con:
            row = await con.fetchrow(
                f"SELECT {_SUGGESTION_COLS} FROM exception_suggestions WHERE tenant_id = $1 "
                "AND item_key = $2 AND kind = $3 AND name = $4 AND terms = $5 AND run_id = $6 "
                "AND answer IS NULL ORDER BY created_at DESC, id DESC LIMIT 1",
                tenant_id, key, kind, name, terms, run_id)
        return None if row is None else _suggestion(row)

    async def get_suggestion(self, tenant_id: str, suggestion_id: str) -> Suggestion | None:
        async with self._scoped(tenant_id) as con:
            row = await con.fetchrow(
                f"SELECT {_SUGGESTION_COLS} FROM exception_suggestions WHERE tenant_id = $1 AND id = $2",
                tenant_id, suggestion_id)
        return None if row is None else _suggestion(row)

    async def newest_suggestions(
        self, items: Collection[tuple[str, str]]
    ) -> dict[tuple[str, str, str, str], Suggestion]:
        """Each item's newest suggestion, for these (tenant, key) items, by
        (tenant, kind, name, key): one row an item, read from the index."""
        wanted = sorted(set(items))
        if not wanted:
            return {}
        tids = sorted({t for t, _ in wanted})
        async with self._scoped(*tids) as con:
            rows = await con.fetch(
                "SELECT s.* FROM unnest($1::text[], $2::text[]) AS k(tid, key) CROSS JOIN LATERAL ("
                f" SELECT {_SUGGESTION_COLS} FROM exception_suggestions e"
                " WHERE e.tenant_id = k.tid AND e.item_key = k.key ORDER BY e.created_at DESC, e.id DESC LIMIT 1) s",
                [t for t, _ in wanted], [k for _, k in wanted])
        return {(x.tenant_id, x.kind, x.name, x.key): x for x in map(_suggestion, rows)}

    async def suggestions_of(
        self, tenant_id: str, kind: str, name: str, key: str, limit: int = 100
    ) -> list[Suggestion]:
        """One item's suggestions, newest first."""
        async with self._scoped(tenant_id) as con:
            rows = await con.fetch(
                f"SELECT {_SUGGESTION_COLS} FROM exception_suggestions WHERE tenant_id = $1 "
                "AND item_key = $2 AND kind = $3 AND name = $4 ORDER BY created_at DESC, id DESC LIMIT $5",
                tenant_id, key, kind, name, limit)
        return [_suggestion(r) for r in rows]

    async def reject_suggestion(
        self, tenant_id: str, suggestion_id: str, *, actor_tenant_id: str, actor_name: str,
        credential: str, note: str | None, at: datetime,
    ) -> Suggestion:
        """Turn a suggestion down, once (SuggestionAnswered after)."""
        async with self._scoped(tenant_id) as con:
            row = await con.fetchrow(
                "UPDATE exception_suggestions SET answer = 'rejected', answered_by_tenant_id = $3, "
                "answered_by_name = $4, answered_credential = $5, answered_at = $6, answer_note = $7 "
                f"WHERE tenant_id = $1 AND id = $2 AND answer IS NULL RETURNING {_SUGGESTION_COLS}",
                tenant_id, suggestion_id, actor_tenant_id, actor_name, credential, at, note)
            if row is None:
                there = await con.fetchval(
                    "SELECT id FROM exception_suggestions WHERE tenant_id = $1 AND id = $2",
                    tenant_id, suggestion_id)
                if there is None:
                    raise KeyError(suggestion_id)
                raise SuggestionAnswered("the suggestion was already answered")
        return _suggestion(row)

    async def get_plan(self, tenant_id: str) -> tuple[str, int]:
        async with self._scoped(tenant_id) as con:
            row = await con.fetchrow(
                "SELECT name, monthly_requests FROM plans WHERE tenant_id = $1",
                tenant_id,
            )
        if row is None:
            return DEFAULT_PLAN, PLANS[DEFAULT_PLAN]
        return row["name"], row["monthly_requests"]

    async def set_plan(self, tenant_id: str, name: str) -> None:
        """Set a root tenant's plan. A child's is refused, not stored.

        The tenant row is locked for the check so it cannot gain a parent
        between the check and the write.
        """
        if name not in PLANS:
            raise PlanRefused(f"unknown plan {name!r}; known: {', '.join(PLANS)}")
        async with self.pool.acquire() as con, con.transaction():
            row = await con.fetchrow(
                "SELECT parent_id FROM tenants WHERE id = $1 FOR SHARE", tenant_id
            )
            if row is None:
                raise PlanRefused(f"no such tenant: {tenant_id}")
            if row["parent_id"] is not None:
                raise PlanRefused(f"{tenant_id} is not a root tenant; {NOT_ROOT_PLAN}")
            await _enter_scope(con, [tenant_id])
            await con.execute(
                "INSERT INTO plans (tenant_id, name, monthly_requests) "
                "VALUES ($1, $2, $3) "
                "ON CONFLICT (tenant_id) DO UPDATE SET "
                "name = EXCLUDED.name, "
                "monthly_requests = EXCLUDED.monthly_requests, updated_at = now()",
                tenant_id, name, PLANS[name],
            )

    async def connectors_configured(self, tenant_id: str) -> dict[str, list[str]]:
        async with self._scoped(tenant_id) as con:
            rows = await con.fetch(
                "SELECT connector, field_name FROM credentials WHERE tenant_id = $1 "
                "ORDER BY connector, field_name",
                tenant_id,
            )
        out: dict[str, list[str]] = {}
        for r in rows:
            out.setdefault(r["connector"], []).append(r["field_name"])
        return out

    async def forget_credentials(
        self, tenant_id: str, connector: str, fields: Collection[str] | None = None
    ) -> int:
        """Delete a connection's stored fields (all of them, or `fields`):
        gone, not emptied, so the connector no longer reads as connected."""
        async with self._scoped(tenant_id) as con:
            if fields is None:
                gone = await con.fetch(
                    "DELETE FROM credentials WHERE tenant_id = $1 AND connector = $2 RETURNING field_name",
                    tenant_id, connector)
            else:
                gone = await con.fetch(
                    "DELETE FROM credentials WHERE tenant_id = $1 AND connector = $2 "
                    "AND field_name = ANY($3::text[]) RETURNING field_name",
                    tenant_id, connector, list(fields))
        return len(gone)

    async def note_connected_store(self, tenant_id: str, connector: str, store: str, at: datetime) -> None:
        """A store this tenant connected through Okwan's own app, and when."""
        await self.pool.execute(
            "INSERT INTO connected_stores (tenant_id, connector, store, connected_at) VALUES ($1, $2, $3, $4) "
            "ON CONFLICT (tenant_id, connector, store) DO UPDATE SET connected_at = EXCLUDED.connected_at",
            tenant_id, connector, store, at)

    async def store_connections(self, connector: str, store: str) -> list[tuple[str, datetime]]:
        """Every tenant that connected this store through Okwan's app, with
        when it last did, oldest first."""
        rows = await self.pool.fetch(
            "SELECT tenant_id, connected_at FROM connected_stores WHERE connector = $1 AND store = $2 "
            "ORDER BY connected_at, tenant_id", connector, store)
        return [(r["tenant_id"], r["connected_at"]) for r in rows]

    async def mark_store_redacted(self, tenant_id: str, connector: str, store: str, at: datetime) -> None:
        await self.pool.execute(
            "UPDATE connected_stores SET redacted_at = $4 WHERE tenant_id = $1 AND connector = $2 AND store = $3",
            tenant_id, connector, store, at)

    async def redacted_since(self, tenant_id: str, connector: str, since: datetime) -> bool:
        """Whether a redaction reached this tenant's stores of `connector` at
        or after `since`: a run that started then read what it erased."""
        return bool(await self.pool.fetchval(
            "SELECT EXISTS (SELECT 1 FROM connected_stores WHERE tenant_id = $1 AND connector = $2 "
            "AND redacted_at >= $3)", tenant_id, connector, since))

    async def forget_checks(self, tenant_id: str, names: Collection[str]) -> int:
        """Delete everything these checks made for a tenant, in one
        transaction: its stored runs, the decisions and suggestions on their
        items, and the events made from them (as `delete_import` does for a
        file's checks)."""
        named = list(names)
        async with self._scoped(tenant_id) as con:
            await con.execute(_RUNS_FIRST)
            gone = await con.fetch(
                "DELETE FROM reconciliation_runs WHERE tenant_id = $1 AND name = ANY($2::text[]) RETURNING id",
                tenant_id, named)
            await con.execute("DELETE FROM exception_decisions WHERE tenant_id = $1 AND name = ANY($2::text[])",
                              tenant_id, named)
            await con.execute("DELETE FROM exception_suggestions WHERE tenant_id = $1 AND name = ANY($2::text[])",
                              tenant_id, named)
            await con.execute("DELETE FROM webhook_events WHERE merchant_id = $1 AND check_name = ANY($2::text[])",
                              tenant_id, named)
        return len(gone)

    async def key_owner(self, key_id: str) -> str | None:
        return await self.pool.fetchval(
            "SELECT tenant_id FROM api_keys WHERE id = $1", key_id
        )

    # ── accounts ────────────────────────────────────────────────────

    async def add_signup(
        self, email: str, password_hash: str, token_hash: str, expires_at: datetime
    ) -> None:
        await self.pool.execute(
            "INSERT INTO signups (token_hash, email, password_hash, expires_at) "
            "VALUES ($1, $2, $3, $4)",
            token_hash, email, password_hash, expires_at,
        )

    async def signup_for(self, token_hash: str) -> tuple[str, str] | None:
        row = await self.pool.fetchrow(
            "SELECT email, password_hash FROM signups "
            "WHERE token_hash = $1 AND expires_at > now()",
            token_hash,
        )
        return None if row is None else (row["email"], row["password_hash"])

    async def complete_signup(self, token_hash: str) -> Tenant | None:
        """Consume the token and create the root tenant, or neither.

        Verifications for one address are serialized by an advisory lock
        on the address, taken before any row is touched. Without it, two
        tokens for one address deadlock: each deletes its own signup row,
        then the winner's sweep of the address's other signups waits on the
        loser's row while the loser waits on the winner's account insert.
        Under the lock, the loser finds its token already swept and gets
        None. The DELETE ... RETURNING guards one token used twice, and the
        accounts primary key remains the last word on one tenant per address.
        """
        try:
            return await self._complete_signup(token_hash)
        except _Lost:
            # The insert raced a verification for the same address; the
            # transaction rolled back, so no orphan tenant remains.
            return None

    async def _complete_signup(self, token_hash: str) -> Tenant | None:
        async with self.pool.acquire() as con, con.transaction():
            email = await con.fetchval(
                "SELECT email FROM signups WHERE token_hash = $1", token_hash
            )
            if email is None:
                return None
            await con.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended($1, 0))", email
            )
            row = await con.fetchrow(
                "DELETE FROM signups WHERE token_hash = $1 AND expires_at > now() "
                "RETURNING email, password_hash",
                token_hash,
            )
            if row is None:
                return None
            email = row["email"]
            if await con.fetchval("SELECT 1 FROM accounts WHERE email = $1", email):
                return None
            tenant = _tenant(await con.fetchrow(
                "INSERT INTO tenants (id, name, parent_id, api_version) VALUES ($1, $2, NULL, $3) "
                "RETURNING id, name, parent_id, created_at, api_version, sandbox, sandbox_of",
                f"ten_{uuid.uuid4().hex[:16]}", email, versions.current(),
            ))
            try:
                await con.execute(
                    "INSERT INTO accounts (email, tenant_id, password_hash) "
                    "VALUES ($1, $2, $3)",
                    email, tenant.id, row["password_hash"],
                )
            except asyncpg.UniqueViolationError:
                raise _Lost() from None
            await con.execute("DELETE FROM signups WHERE email = $1", email)
            return tenant

    async def account_exists(self, email: str) -> bool:
        return bool(await self.pool.fetchval(
            "SELECT 1 FROM accounts WHERE email = $1", email
        ))

    async def account_login(self, email: str) -> tuple[str, str] | None:
        row = await self.pool.fetchrow(
            "SELECT tenant_id, password_hash FROM accounts WHERE email = $1", email
        )
        return None if row is None else (row["tenant_id"], row["password_hash"])

    async def add_account(self, tenant_id: str, email: str, password_hash: str) -> None:
        """Attach a login to an existing root tenant.

        The checks give the operator a specific reason; the accounts keys
        (email, and tenant_id UNIQUE) are what hold under a race, and a
        violation is mapped back to the same reasons.
        """
        async with self.pool.acquire() as con, con.transaction():
            row = await con.fetchrow(
                "SELECT parent_id FROM tenants WHERE id = $1 FOR UPDATE", tenant_id
            )
            if row is None:
                raise AccountRefused(f"no such tenant: {tenant_id}")
            if row["parent_id"] is not None:
                raise AccountRefused(f"{tenant_id} is not a root tenant")
            if await con.fetchval("SELECT 1 FROM accounts WHERE tenant_id = $1", tenant_id):
                raise AccountRefused(f"{tenant_id} already has an account")
            try:
                await con.execute(
                    "INSERT INTO accounts (email, tenant_id, password_hash) "
                    "VALUES ($1, $2, $3)",
                    email, tenant_id, password_hash,
                )
            except asyncpg.UniqueViolationError as e:
                if e.constraint_name == "accounts_pkey":
                    raise AccountRefused(f"{email} is already taken") from None
                raise AccountRefused(f"{tenant_id} already has an account") from None

    async def delete_tenant(self, tenant_id: str) -> list[str]:
        """Delete a tenant, every tenant under it and everything they hold,
        in one transaction. Every tenant table cascades from `tenants`; a
        signup for the same address is not tenant data, so it goes by
        address. The operator log keeps its entries: they name ids, not
        contents. The ids deleted; empty when there was no such tenant."""
        async with self.pool.acquire() as con, con.transaction():
            ids = [r["id"] for r in await con.fetch(
                "WITH RECURSIVE sub AS (SELECT id FROM tenants WHERE id = $1 "
                "UNION ALL SELECT t.id FROM tenants t JOIN sub ON t.parent_id = sub.id OR t.sandbox_of = sub.id) "
                "SELECT id FROM sub", tenant_id)]
            if not ids:
                return []
            emails = [r["email"] for r in await con.fetch(
                "SELECT email FROM accounts WHERE tenant_id = ANY($1::text[])", ids)]
            await con.execute("DELETE FROM signups WHERE email = ANY($1::text[])", emails)
            await con.execute("DELETE FROM tenants WHERE id = $1", tenant_id)
        return sorted(ids)

    async def save_billing(
        self, tenant_id: str, *, customer_id: str, subscription_id: str, status: str,
        cancel_at_period_end: bool, current_period_end: datetime | None,
    ) -> None:
        """Record or update a paying account's Stripe link, as the login
        role (billing is an identity table). An empty id keeps the one
        already known. The customer is remembered as the account's
        (`link_customer`) in the same step."""
        async with self.pool.acquire() as con, con.transaction():
            await con.execute(
                "INSERT INTO billing (tenant_id, customer_id, subscription_id, status, "
                "cancel_at_period_end, current_period_end) VALUES ($1, NULLIF($2, ''), NULLIF($3, ''), $4, $5, $6) "
                "ON CONFLICT (tenant_id) DO UPDATE SET "
                "customer_id = COALESCE(EXCLUDED.customer_id, billing.customer_id), "
                "subscription_id = COALESCE(EXCLUDED.subscription_id, billing.subscription_id), "
                "status = EXCLUDED.status, cancel_at_period_end = EXCLUDED.cancel_at_period_end, "
                "current_period_end = COALESCE(EXCLUDED.current_period_end, billing.current_period_end), "
                "updated_at = now()",
                tenant_id, customer_id, subscription_id, status, cancel_at_period_end, current_period_end,
            )
            if customer_id:
                await con.execute(_LINK_CUSTOMER, customer_id, tenant_id)

    async def link_customer(self, customer_id: str, tenant_id: str) -> None:
        """Remember a Stripe customer as an account's: every one that pays
        for Pro for it, not only the one `billing` keeps. The first account
        a customer is linked to keeps it, and the link outlives the
        account. No account, no link."""
        if customer_id:
            await self.pool.execute(_LINK_CUSTOMER, customer_id, tenant_id)

    async def okwan_customer(self, customer_id: str) -> tuple[bool, str | None]:
        """Whether a Stripe customer is one of Okwan's, and its account if
        the account still exists."""
        row = await self.pool.fetchrow("SELECT tenant_id FROM billing_customers WHERE customer_id = $1", customer_id)
        return (True, row["tenant_id"]) if row else (False, None)

    async def billing_for(self, tenant_id: str) -> dict | None:
        row = await self.pool.fetchrow(
            "SELECT tenant_id, customer_id, subscription_id, status, cancel_at_period_end, "
            "current_period_end, updated_at FROM billing WHERE tenant_id = $1", tenant_id)
        return dict(row) if row else None

    async def open_checkout(self, tenant_id: str, session_id: str, *, policy_version: str,
                            at: datetime, ip: str) -> None:
        """One Stripe Checkout session Okwan opened, and what it showed:
        the policy's version, when, and from which address. Written once;
        a second write for the same session changes nothing. The account's
        unpaid sessions older than `UNPAID_CHECKOUT_KEPT` go: Stripe ended
        them long before, so none can still be paid."""
        async with self.pool.acquire() as con, con.transaction():
            await con.execute(
                "DELETE FROM billing_checkouts WHERE tenant_id = $1 AND paid_at IS NULL AND opened_at < $2",
                tenant_id, at - UNPAID_CHECKOUT_KEPT)
            await con.execute(
                "INSERT INTO billing_checkouts (session_id, tenant_id, policy_version, opened_at, ip) "
                "VALUES ($1, $2, $3, $4, $5) ON CONFLICT (session_id) DO NOTHING",
                session_id, tenant_id, policy_version, at, ip)

    async def checkout_paid(self, tenant_id: str, session_id: str, *, at: datetime, subscription_id: str,
                            terms_accepted_at: datetime | None) -> bool | None:
        """Stripe reported this session paid. Marks the row Okwan wrote
        when it opened that session for that account, the first time only:
        a repeated event changes nothing. True when this marked it, False
        when it was marked before, None when there is no such row."""
        done = await self.pool.execute(
            "UPDATE billing_checkouts SET paid_at = $3, subscription_id = $4, terms_accepted_at = $5 "
            "WHERE session_id = $2 AND tenant_id = $1 AND paid_at IS NULL",
            tenant_id, session_id, at, subscription_id, terms_accepted_at)
        if done.endswith(" 1"):
            return True
        known = await self.pool.fetchval(
            "SELECT 1 FROM billing_checkouts WHERE session_id = $2 AND tenant_id = $1", tenant_id, session_id)
        return False if known else None

    async def sweep_checkouts(self, now: datetime | None = None) -> int:
        """Forget every account's unpaid checkout sessions more than a week
        old: Stripe ended them long before, and what they hold (a time and
        an address) is kept no longer than the privacy policy says. As the
        login role, across accounts, like the other hourly sweeps."""
        done = await self.pool.execute(
            "DELETE FROM billing_checkouts WHERE paid_at IS NULL AND opened_at < $1",
            (now or datetime.now(UTC)) - UNPAID_CHECKOUT_KEPT)
        return int(done.rsplit(" ", 1)[1])

    async def drop_checkout(self, tenant_id: str, session_id: str) -> None:
        """Forget an unpaid session Stripe has ended: it can never take a
        payment, so it is a record of nothing. A paid one is never dropped."""
        await self.pool.execute(
            "DELETE FROM billing_checkouts WHERE session_id = $2 AND tenant_id = $1 AND paid_at IS NULL",
            tenant_id, session_id)

    async def checkouts_for(self, tenant_id: str) -> list[dict]:
        """The account's checkout sessions, newest first: the paid ones and
        the newest unpaid ones, each up to CHECKOUTS_LISTED. Read apart, so
        no number of unpaid sessions can push a paid one out of the list."""
        cols = ("session_id, tenant_id, policy_version, opened_at, ip, paid_at, subscription_id, "
                "terms_accepted_at")
        rows = await self.pool.fetch(
            f"(SELECT {cols} FROM billing_checkouts WHERE tenant_id = $1 AND paid_at IS NOT NULL "
            "ORDER BY opened_at DESC, session_id LIMIT $2) UNION ALL "
            f"(SELECT {cols} FROM billing_checkouts WHERE tenant_id = $1 AND paid_at IS NULL "
            "ORDER BY opened_at DESC, session_id LIMIT $2) ORDER BY opened_at DESC, session_id",
            tenant_id, CHECKOUTS_LISTED)
        return [dict(r) for r in rows]

    async def note_payment(self, charge_id: str, *, customer_id: str, amount_minor: int, currency: str,
                           paid_at: datetime) -> None:
        """A payment Stripe reported succeeding. Written once. It is one of
        Okwan's when its customer is one of Okwan's (`billing_customers`),
        whether or not that account still exists; otherwise it waits
        unmatched (`settle_payments`)."""
        await self.pool.execute(
            "INSERT INTO billing_payments (charge_id, tenant_id, customer_id, okwan, amount_minor, currency, paid_at) "
            "SELECT $1, c.tenant_id, NULLIF($2, ''), c.customer_id IS NOT NULL, $3, $4, $5 "
            "FROM (SELECT 1) one LEFT JOIN billing_customers c ON c.customer_id = $2 "
            "ON CONFLICT (charge_id) DO NOTHING",
            charge_id, customer_id, amount_minor, currency, paid_at)

    async def payment(self, charge_id: str) -> dict | None:
        row = await self.pool.fetchrow("SELECT charge_id, tenant_id, customer_id, okwan, amount_minor, currency, paid_at FROM billing_payments WHERE charge_id = $1", charge_id)
        return dict(row) if row else None

    async def settle_payments(self, now: datetime | None = None) -> int:
        """Match what can now be matched and forget what never was: an
        unmatched payment whose customer has since been linked to an
        account becomes that account's, with any dispute on it; one still
        unmatched after a week is another product's, and goes. As the login
        role, across accounts, like the other sweeps."""
        async with self.pool.acquire() as con, con.transaction():
            done = await con.execute(
                "UPDATE billing_payments p SET tenant_id = c.tenant_id, okwan = true FROM billing_customers c "
                "WHERE NOT p.okwan AND p.customer_id IS NOT NULL AND c.customer_id = p.customer_id")
            await con.execute(
                "UPDATE billing_disputes d SET tenant_id = COALESCE(d.tenant_id, p.tenant_id), okwan = true "
                "FROM billing_payments p WHERE p.charge_id = d.charge_id AND p.okwan AND NOT d.okwan")
            await con.execute(
                "DELETE FROM billing_payments WHERE NOT okwan AND paid_at < $1",
                (now or datetime.now(UTC)) - UNMATCHED_PAYMENT_KEPT)
        return int(done.rsplit(" ", 1)[1])

    async def payments_for(self, tenant_id: str, limit: int = 24) -> list[dict]:
        rows = await self.pool.fetch(
            "SELECT charge_id, tenant_id, customer_id, okwan, amount_minor, currency, paid_at FROM billing_payments WHERE tenant_id = $1 AND okwan "
            "ORDER BY paid_at DESC, charge_id LIMIT $2", tenant_id, limit)
        return [dict(r) for r in rows]

    async def save_dispute(self, dispute_id: str, *, kind: str, charge_id: str, tenant_id: str | None, okwan: bool,
                           amount_minor: int | None, currency: str | None, reason: str | None, status: str,
                           due_by: datetime | None, has_evidence: bool, submitted: bool, opened_at: datetime,
                           closed_at: datetime | None, event_at: datetime) -> bool:
        """Apply one Stripe event about a dispute, in one statement: the
        first heard of, or a newer one. An older one changes nothing
        (Stripe does not promise order), and of two made in the same
        second an ended state is never replaced by an open one. When it
        became a dispute is kept the first time its state says it is one:
        the day it was opened, or, for an inquiry the bank escalated, the
        time of the event that said so. Whether it was applied."""
        row = await self.pool.fetchrow(
            "INSERT INTO billing_disputes (dispute_id, kind, charge_id, tenant_id, okwan, amount_minor, currency, "
            "reason, status, due_by, has_evidence, submitted, opened_at, closed_at, event_at, disputed_at) "
            "VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14, $15, "
            "CASE WHEN $2 = 'dispute' AND NOT starts_with($9, 'warning_') THEN $13::timestamptz END) "
            "ON CONFLICT (dispute_id) DO UPDATE SET "
            "tenant_id = COALESCE(billing_disputes.tenant_id, EXCLUDED.tenant_id), "
            "okwan = billing_disputes.okwan OR EXCLUDED.okwan, "
            "amount_minor = COALESCE(EXCLUDED.amount_minor, billing_disputes.amount_minor), "
            "currency = COALESCE(EXCLUDED.currency, billing_disputes.currency), "
            "reason = COALESCE(EXCLUDED.reason, billing_disputes.reason), status = EXCLUDED.status, "
            "due_by = EXCLUDED.due_by, has_evidence = EXCLUDED.has_evidence, "
            "submitted = EXCLUDED.submitted, "
            "disputed_at = COALESCE(billing_disputes.disputed_at, CASE WHEN billing_disputes.kind = 'dispute' "
            "AND NOT starts_with(EXCLUDED.status, 'warning_') THEN EXCLUDED.event_at END), "
            "closed_at = EXCLUDED.closed_at, event_at = EXCLUDED.event_at "
            "WHERE EXCLUDED.event_at > billing_disputes.event_at OR (EXCLUDED.event_at = billing_disputes.event_at "
            "AND NOT (billing_disputes.status = ANY($16::text[]) AND NOT EXCLUDED.status = ANY($16::text[]))) "
            "RETURNING 1",
            dispute_id, kind, charge_id, tenant_id, okwan, amount_minor, currency, reason, status, due_by,
            has_evidence, submitted, opened_at, closed_at, event_at, sorted(DISPUTE_ENDED))
        return row is not None

    async def dispute(self, dispute_id: str) -> dict | None:
        row = await self.pool.fetchrow(f"SELECT {_DISPUTE} FROM billing_disputes WHERE dispute_id = $1", dispute_id)
        return dict(row) if row else None

    async def disputes(self, limit: int = 200) -> list[dict]:
        """What waits for an answer first, the nearest date at the top;
        then the rest, newest first. An old open dispute is never cut off
        by newer closed ones."""
        rows = await self.pool.fetch(
            f"SELECT {_DISPUTE} FROM billing_disputes ORDER BY "
            "(status = ANY($2::text[])) DESC, "
            "CASE WHEN status = ANY($2::text[]) THEN due_by END ASC NULLS LAST, "
            "opened_at DESC, dispute_id LIMIT $1", limit, sorted(DISPUTE_NEEDS))
        return [dict(r) for r in rows]

    async def disputes_to_settle(self, now: datetime, within: timedelta, every: timedelta,
                                 limit: int = 500) -> list[dict]:
        """Disputes the operator has something to hear about: one that is
        not as they were last told (its stage, how it ended, whether it is
        matched to an Okwan payment), and one the bank is waiting on whose
        date is near and was not mailed about in the last day. Waiting is
        Stripe's state and nothing else: an answer sent at an earlier
        stage does not end it."""
        rows = await self.pool.fetch(
            f"SELECT {_DISPUTE} FROM billing_disputes WHERE told IS DISTINCT FROM {_HEARD} "
            "OR (status = ANY($2::text[]) AND due_by >= $3 AND due_by <= $3 + $4::interval "
            "    AND (reminded_at IS NULL OR reminded_at <= $3 - $5::interval)) "
            "ORDER BY due_by ASC NULLS LAST, dispute_id LIMIT $6",
            sorted(DISPUTE_ENDED), sorted(DISPUTE_NEEDS), now, within, every, limit)
        return [dict(r) for r in rows]

    async def claim_dispute_notice(self, dispute_id: str, *, told_was: str | None, reminded_was: datetime | None,
                                   at: datetime) -> bool:
        """Take the right to mail about a dispute, before mailing, if the
        row is still as the caller read it and nobody holds the right: of
        two rounds or two events at once, one mails. The right is a time,
        not a result: it is cleared when the send reports back
        (`end_dispute_notice`), and one never cleared, because the process
        stopped inside the send or the database went away, is free again
        after DISPUTE_NOTICE_HELD. The operator is told twice sooner than
        not at all."""
        row = await self.pool.fetchrow(
            "UPDATE billing_disputes SET claimed_at = $4::timestamptz WHERE dispute_id = $1 "
            "AND told IS NOT DISTINCT FROM $2 AND reminded_at IS NOT DISTINCT FROM $3 "
            "AND (claimed_at IS NULL OR claimed_at <= $4::timestamptz - $5::interval) RETURNING 1",
            dispute_id, told_was, reminded_was, at, DISPUTE_NOTICE_HELD)
        return row is not None

    async def end_dispute_notice(self, dispute_id: str, *, claimed_at: datetime, sent: bool, told: str | None,
                                 reminded_at: datetime | None) -> None:
        """Give the right back. A mail that was accepted is recorded with
        it: what the operator has now heard, and when. One that was not
        leaves the row as it was, for the next round."""
        if sent:
            await self.pool.execute(
                "UPDATE billing_disputes SET told = $3, reminded_at = $4, claimed_at = NULL "
                "WHERE dispute_id = $1 AND claimed_at = $2", dispute_id, claimed_at, told, reminded_at)
        else:
            await self.pool.execute(
                "UPDATE billing_disputes SET claimed_at = NULL WHERE dispute_id = $1 AND claimed_at = $2",
                dispute_id, claimed_at)

    async def dispute_counts(self, since: datetime, until: datetime) -> dict:
        """What the rate is made of, counted and not listed: Okwan's
        payments in a window, what became a dispute in it, and the
        inquiries and fraud warnings opened in it."""
        row = await self.pool.fetchrow(
            "SELECT (SELECT count(*) FROM billing_payments WHERE okwan AND paid_at >= $1 AND paid_at < $2) AS payments, "
            "count(*) FILTER (WHERE okwan AND kind = 'dispute' AND disputed_at >= $1 AND disputed_at < $2) AS disputes, "
            "count(*) FILTER (WHERE okwan AND kind = 'dispute' AND disputed_at IS NULL AND opened_at >= $1) AS inquiries, "
            "count(*) FILTER (WHERE okwan AND kind = 'warning' AND opened_at >= $1) AS warnings, "
            "count(*) FILTER (WHERE NOT okwan AND COALESCE(disputed_at, opened_at) >= $1 "
            "AND COALESCE(disputed_at, opened_at) < $2) AS unmatched "
            "FROM billing_disputes WHERE opened_at < $2", since, until)
        return {k: int(v) for k, v in dict(row).items()}

    async def customer_access(self, root_id: str, since: datetime, limit: int) -> tuple[int, list[dict]]:
        """An account's own requests since a time, oldest first, and how
        many there are in all: its subtree's access rows without Okwan's
        scheduled reads. Every one of them, whatever was recorded as its
        address: a request is use of the service with or without one, and
        leaving rows out would let the record say there was less use than
        there was. Filtered and counted in the query, so no number of
        later or scheduled rows can push the first ones out."""
        own = "tenant_id = ANY($1::text[]) AND at >= $2 AND surface NOT LIKE 'schedule:%'"
        async with self.pool.acquire() as con, con.transaction():
            ids = await _subtree(con, root_id)
            await _enter_scope(con, ids)
            total = await con.fetchval(f"SELECT count(*) FROM access_log WHERE {own}", ids, since)
            rows = await con.fetch(
                f"SELECT at, ip, surface FROM access_log WHERE {own} ORDER BY at ASC, surface, ip LIMIT $3",
                ids, since, limit)
        return int(total), [dict(r) for r in rows]

    async def tenant_for_billing_customer(self, customer_id: str) -> str | None:
        return await self.pool.fetchval("SELECT tenant_id FROM billing WHERE customer_id = $1", customer_id)

    async def reset_password(self, email: str, password_hash: str) -> str:
        """Replace a login's password and end every session it holds.

        One transaction: a session opened with the old password must not
        outlive the change. A tenant has at most one login, so the
        tenant's sessions are exactly this login's.
        """
        async with self.pool.acquire() as con, con.transaction():
            tenant_id = await con.fetchval(
                "UPDATE accounts SET password_hash = $2 WHERE email = $1 "
                "RETURNING tenant_id",
                email, password_hash,
            )
            if tenant_id is None:
                raise AccountRefused(f"no account for {email}")
            await con.execute("DELETE FROM sessions WHERE tenant_id = $1", tenant_id)
        return tenant_id

    async def create_session(
        self, tenant_id: str, token_hash: str, expires_at: datetime
    ) -> None:
        await self.pool.execute(
            "INSERT INTO sessions (token_hash, tenant_id, expires_at) "
            "VALUES ($1, $2, $3)",
            token_hash, tenant_id, expires_at,
        )

    async def tenant_for_session(self, token_hash: str) -> Tenant | None:
        """The session's tenant while it is live: before its absolute expiry
        and used within SESSION_IDLE. Using it moves the idle clock, written
        at most once per SESSION_TOUCH, in the same statement."""
        row = await self.pool.fetchrow(
            "WITH live AS ("
            "  SELECT tenant_id FROM sessions WHERE token_hash = $1"
            "  AND expires_at > now() AND last_seen_at > now() - $2::interval"
            "), touch AS ("
            "  UPDATE sessions SET last_seen_at = now() WHERE token_hash = $1"
            "  AND last_seen_at < now() - $3::interval AND EXISTS (SELECT 1 FROM live)"
            ") "
            "SELECT t.id, t.name, t.parent_id, t.created_at, t.api_version, t.sandbox, t.sandbox_of "
            "FROM live JOIN tenants t ON t.id = live.tenant_id",
            token_hash, accounts.SESSION_IDLE, accounts.SESSION_TOUCH,
        )
        return None if row is None else _tenant(row)

    async def delete_session(self, token_hash: str) -> None:
        await self.pool.execute(
            "DELETE FROM sessions WHERE token_hash = $1", token_hash
        )


    # ── support ─────────────────────────────────────────────────────

    async def keys_for(self, tenant_id: str) -> list[ApiKey]:
        """A tenant's keys, newest first, as the login role: api_keys is an
        identity table. The hash is never selected."""
        rows = await self.pool.fetch(
            "SELECT id, tenant_id, prefix, created_at, revoked_at FROM api_keys "
            "WHERE tenant_id = $1 ORDER BY created_at DESC",
            tenant_id,
        )
        return [ApiKey(id=r["id"], tenant_id=r["tenant_id"], prefix=r["prefix"], hash_hex="",
                       created_at=r["created_at"], revoked_at=r["revoked_at"]) for r in rows]

    async def get_conversation(
        self, tenant_id: str, conversation_id: str
    ) -> SupportConversation | None:
        async with self._scoped(tenant_id) as con:
            row = await con.fetchrow(
                "SELECT id, tenant_id, messages, turns, created_at, updated_at "
                "FROM support_conversations WHERE tenant_id = $1 AND id = $2",
                tenant_id, conversation_id,
            )
        return None if row is None else _conversation(row)

    async def save_conversation(
        self, tenant_id: str, conversation_id: str | None, messages: list, turns: int
    ) -> str:
        """Insert or replace one conversation, then drop the tenant's
        conversations untouched for SUPPORT_KEPT_DAYS, in one transaction."""
        cid = conversation_id or f"sup_{uuid.uuid4().hex[:16]}"
        try:
            async with self._scoped(tenant_id) as con:
                updated = await con.execute(
                    "INSERT INTO support_conversations (id, tenant_id, messages, turns) "
                    "VALUES ($1, $2, $3::jsonb, $4) "
                    "ON CONFLICT (id) DO UPDATE SET messages = EXCLUDED.messages, "
                    "turns = EXCLUDED.turns, updated_at = now() "
                    "WHERE support_conversations.tenant_id = EXCLUDED.tenant_id",
                    cid, tenant_id, _dumps(messages), turns,
                )
                if updated.endswith(" 0"):
                    raise KeyError(f"unknown conversation {conversation_id!r}")
                await con.execute(
                    "DELETE FROM support_conversations WHERE tenant_id = $1 "
                    "AND updated_at < now() - make_interval(days => $2)",
                    tenant_id, SUPPORT_KEPT_DAYS,
                )
        except asyncpg.ForeignKeyViolationError:
            raise KeyError(f"unknown tenant {tenant_id!r}") from None
        return cid

    async def add_ticket(
        self, tenant_id: str, *, conversation_id: str | None, severity: str,
        category: str, summary: str, notified: bool, ticket_id: str | None = None,
        brief: dict | None = None,
    ) -> SupportTicket:
        try:
            async with self._scoped(tenant_id) as con:
                row = await con.fetchrow(
                    "INSERT INTO support_tickets (id, tenant_id, conversation_id, severity, "
                    "category, summary, notified, brief) "
                    "VALUES ($1, $2, $3, $4, $5, $6, $7, $8::jsonb) "
                    f"RETURNING {_TICKET_COLS}",
                    ticket_id or f"tkt_{uuid.uuid4().hex[:16]}", tenant_id, conversation_id, severity,
                    category, summary, notified, _dumps(brief),
                )
        except asyncpg.ForeignKeyViolationError:
            raise KeyError(f"unknown tenant {tenant_id!r}") from None
        return _ticket(row)

    async def list_tickets(self, limit: int = 50, status: str | None = None) -> list[SupportTicket]:
        """Every tenant's tickets, newest first: for the operator only, as
        the login role. Reached only by the operator CLI and the operator
        console, never by a customer route."""
        rows = await self.pool.fetch(
            f"SELECT {_TICKET_COLS} FROM support_tickets "
            "WHERE ($2::text IS NULL OR status = $2) ORDER BY created_at DESC LIMIT $1",
            limit, status,
        )
        return [_ticket(r) for r in rows]

    async def get_ticket(self, ticket_id: str) -> SupportTicket | None:
        """One ticket from any tenant: for the operator only, as the login role."""
        row = await self.pool.fetchrow(
            f"SELECT {_TICKET_COLS} FROM support_tickets WHERE id = $1", ticket_id)
        return None if row is None else _ticket(row)

    async def set_ticket_status(self, tenant_id: str, ticket_id: str, status: str) -> None:
        async with self._scoped(tenant_id) as con:
            done = await con.execute(
                "UPDATE support_tickets SET status = $3, "
                "resolved_at = CASE WHEN $3 = 'resolved' THEN now() ELSE NULL END "
                "WHERE tenant_id = $1 AND id = $2",
                tenant_id, ticket_id, status,
            )
        if done.endswith(" 0"):
            raise KeyError(f"unknown ticket {ticket_id!r}")

    async def add_reply(
        self, tenant_id: str, ticket_id: str, operator: str, body: str, sent: bool
    ) -> dict:
        async with self._scoped(tenant_id) as con:
            row = await con.fetchrow(
                "INSERT INTO support_replies (id, tenant_id, ticket_id, operator, body, sent) "
                "VALUES ($1, $2, $3, $4, $5, $6) "
                "RETURNING id, tenant_id, ticket_id, operator, body, sent, created_at",
                f"rpl_{uuid.uuid4().hex[:16]}", tenant_id, ticket_id, operator, body, sent,
            )
        return dict(row)

    async def replies_for(self, tenant_id: str, ticket_id: str) -> list[dict]:
        async with self._scoped(tenant_id) as con:
            rows = await con.fetch(
                "SELECT id, tenant_id, ticket_id, operator, body, sent, created_at "
                "FROM support_replies WHERE tenant_id = $1 AND ticket_id = $2 "
                "ORDER BY created_at",
                tenant_id, ticket_id,
            )
        return [dict(r) for r in rows]

    async def put_operator_factor(self, email: str, secret: str) -> None:
        data_key = new_key()
        record = SealedCredential(tenant_id="operator", connector="totp", field_name=email,
                                  ciphertext=b"", wrapped_key=b"", key_id=self._master.key_id)
        await self.pool.execute(
            "INSERT INTO operator_factors (email, ciphertext, wrapped_key, key_id) "
            "VALUES ($1, $2, $3, $4) ON CONFLICT (email) DO UPDATE SET "
            "ciphertext = EXCLUDED.ciphertext, wrapped_key = EXCLUDED.wrapped_key, "
            "key_id = EXCLUDED.key_id, created_at = now()",
            email, seal(data_key, secret.encode(), aad=record.aad),
            self._master.wrap(data_key), self._master.key_id,
        )

    async def operator_factor(self, email: str) -> str | None:
        row = await self.pool.fetchrow(
            "SELECT ciphertext, wrapped_key, key_id FROM operator_factors WHERE email = $1", email)
        if row is None:
            return None
        record = SealedCredential(tenant_id="operator", connector="totp", field_name=email,
                                  ciphertext=bytes(row["ciphertext"]),
                                  wrapped_key=bytes(row["wrapped_key"]), key_id=row["key_id"])
        data_key = self._master.unwrap(record.wrapped_key)
        return open_sealed(data_key, record.ciphertext, aad=record.aad).decode()

    async def set_session_operator(self, token_hash: str, until: datetime | None) -> None:
        await self.pool.execute(
            "UPDATE sessions SET operator_until = $2 WHERE token_hash = $1", token_hash, until)

    async def session_operator_until(self, token_hash: str) -> datetime | None:
        return await self.pool.fetchval(
            "SELECT operator_until FROM sessions WHERE token_hash = $1 AND expires_at > now()",
            token_hash,
        )

    async def log_operator(
        self, operator: str, action: str, target: str | None, detail: dict | None
    ) -> None:
        await self.pool.execute(
            "INSERT INTO operator_actions (operator, action, target, detail) "
            "VALUES ($1, $2, $3, $4::jsonb)",
            operator, action, target, _dumps(detail),
        )

    async def operator_log(self, limit: int = 100) -> list[dict]:
        rows = await self.pool.fetch(
            "SELECT at, operator, action, target, detail FROM operator_actions "
            "ORDER BY id DESC LIMIT $1", limit)
        return [{**dict(r), "detail": _loads(r["detail"])} for r in rows]

    async def account_email(self, tenant_id: str) -> str | None:
        """The sign-in address of the tenant's login, or of the nearest
        ancestor's: a merchant has no login, its account does; and a
        sandbox's is the live account's that owns it (its root's
        `sandbox_of`). Identity tables, so the login role."""
        return await self.pool.fetchval(
            """
            WITH RECURSIVE up AS (
                SELECT id, parent_id, sandbox_of, 0 AS depth FROM tenants WHERE id = $1
                UNION ALL
                SELECT t.id, t.parent_id, t.sandbox_of, up.depth + 1 FROM tenants t
                JOIN up ON t.id = COALESCE(up.parent_id, up.sandbox_of)
            )
            SELECT a.email FROM up JOIN accounts a ON a.tenant_id = up.id
            ORDER BY up.depth LIMIT 1
            """,
            tenant_id,
        )

    # ── imported files ──────────────────────────────────────────────

    async def add_import(
        self, tenant_id: str, *, kind: str, filename: str, format: str, layout: str,
        mapping: dict, sha256: str, rows: list[tuple[int, date, dict]], skipped: list[int],
        card_columns: list[str], first_date: date | None, last_date: date | None,
        now: datetime | None = None,
    ) -> ImportFile:
        """Store a mapped file and its rows in one transaction, after pruning
        the tenant's expired files. Rows go in by INSERT … SELECT FROM
        unnest in chunks: COPY does not run under row-level security."""
        now = now or datetime.now(UTC)
        file_id = f"imp_{uuid.uuid4().hex[:16]}"
        expires = add_months(now, IMPORT_KEPT_MONTHS)
        try:
            async with self._scoped(tenant_id) as con:
                await con.execute(_RUNS_FIRST)
                expired = await con.fetch(
                    "DELETE FROM import_files WHERE tenant_id = $1 AND expires_at <= $2 "
                    "RETURNING id", tenant_id, now)
                if expired:
                    await con.execute(_DROP_FILE_RUNS, tenant_id, list(self.file_checks()))
                    await con.execute(_DROP_FILE_DECISIONS, tenant_id, list(self.file_checks()))
                    await con.execute(_DROP_FILE_SUGGESTIONS, tenant_id, list(self.file_checks()))
                same = await con.fetchval(
                    "SELECT id FROM import_files WHERE tenant_id = $1 AND kind = $2 AND sha256 = $3",
                    tenant_id, kind, sha256)
                if same is not None:
                    raise DuplicateImport(same)
                row = await con.fetchrow(
                    "INSERT INTO import_files (id, tenant_id, kind, filename, format, layout, "
                    "mapping, sha256, row_count, skipped, skipped_rows, card_columns, first_date, "
                    "last_date, created_at, expires_at) VALUES ($1, $2, $3, $4, $5, $6, $7::jsonb, "
                    "$8, $9, $10, $11::jsonb, $12::jsonb, $13, $14, $15, $16) "
                    f"RETURNING {_IMPORT_COLS}",
                    file_id, tenant_id, kind, filename, format, layout, _dumps(mapping), sha256,
                    len(rows), len(skipped), _dumps(skipped[:SKIPPED_ROWS_KEPT]),
                    _dumps(card_columns), first_date, last_date, now, expires,
                )
                for start in range(0, len(rows), _IMPORT_CHUNK):
                    chunk = rows[start:start + _IMPORT_CHUNK]
                    await con.execute(
                        "INSERT INTO import_rows (file_id, tenant_id, kind, n, row_date, data) "
                        "SELECT $1, $2, $3, u.n, u.d, u.j::jsonb "
                        "FROM unnest($4::int[], $5::date[], $6::text[]) AS u(n, d, j)",
                        file_id, tenant_id, kind, [n for n, _, _ in chunk],
                        [d for _, d, _ in chunk], [json.dumps(data) for _, _, data in chunk],
                    )
        except asyncpg.UniqueViolationError:
            raise DuplicateImport(None) from None
        except asyncpg.ForeignKeyViolationError:
            raise KeyError(f"unknown tenant {tenant_id!r}") from None
        return _import(row)

    async def list_imports(
        self, tenant_id: str, kind: str | None = None, now: datetime | None = None
    ) -> list[ImportFile]:
        async with self._scoped(tenant_id) as con:
            rows = await con.fetch(
                f"SELECT {_IMPORT_COLS} FROM import_files WHERE tenant_id = $1 "
                "AND ($2::text IS NULL OR kind = $2) AND expires_at > $3 "
                "ORDER BY created_at DESC, id DESC",
                tenant_id, kind, now or datetime.now(UTC))
        return [_import(r) for r in rows]

    async def get_import(
        self, tenant_id: str, file_id: str, now: datetime | None = None
    ) -> ImportFile | None:
        async with self._scoped(tenant_id) as con:
            row = await con.fetchrow(
                f"SELECT {_IMPORT_COLS} FROM import_files WHERE tenant_id = $1 AND id = $2 "
                "AND expires_at > $3", tenant_id, file_id, now or datetime.now(UTC))
        return None if row is None else _import(row)

    async def delete_import(self, tenant_id: str, file_id: str) -> bool:
        """The file and, by cascade, every row it produced; and in the same
        transaction the account's stored runs that read files, which hold
        references, amounts and dates taken from them."""
        async with self._scoped(tenant_id) as con:
            await con.execute(_RUNS_FIRST)
            gone = await con.fetchval(
                "DELETE FROM import_files WHERE tenant_id = $1 AND id = $2 RETURNING id",
                tenant_id, file_id)
            if gone is not None:
                await con.execute(_DROP_FILE_RUNS, tenant_id, list(self.file_checks()))
                await con.execute(_DROP_FILE_DECISIONS, tenant_id, list(self.file_checks()))
                await con.execute(_DROP_FILE_SUGGESTIONS, tenant_id, list(self.file_checks()))
                await con.execute(_DROP_FILE_EVENTS, tenant_id, list(self.file_checks()))
        return gone is not None

    async def drop_expired_imports(self, tenant_id: str, now: datetime | None = None) -> int:
        """Delete one tenant's expired files, their rows, and the stored runs,
        decisions and suggestions that may quote them, in one transaction,
        as an upload does first: what reads a stored result for a third party
        calls this before it reads, rather than wait for the sweep."""
        async with self._scoped(tenant_id) as con:
            await con.execute(_RUNS_FIRST)
            expired = await con.fetch(
                "DELETE FROM import_files WHERE tenant_id = $1 AND expires_at <= $2 RETURNING id",
                tenant_id, now or datetime.now(UTC))
            if expired:
                await con.execute(_DROP_FILE_RUNS, tenant_id, list(self.file_checks()))
                await con.execute(_DROP_FILE_DECISIONS, tenant_id, list(self.file_checks()))
                await con.execute(_DROP_FILE_SUGGESTIONS, tenant_id, list(self.file_checks()))
                await con.execute(_DROP_FILE_EVENTS, tenant_id, list(self.file_checks()))
        return len(expired)

    async def imports_live(
        self, tenant_id: str, file_ids: Collection[str], now: datetime | None = None
    ) -> bool:
        """Whether every one of these is an import of the tenant's that is
        still there and not expired."""
        wanted = list(set(file_ids))
        if not wanted:
            return True
        async with self._scoped(tenant_id) as con:
            live = await con.fetchval(
                "SELECT count(*) FROM import_files WHERE tenant_id = $1 AND id = ANY($2::text[]) "
                "AND expires_at > $3", tenant_id, wanted, now or datetime.now(UTC))
        return live == len(wanted)

    async def import_rows(
        self, tenant_id: str, kind: str, *, since: date | None = None,
        until: date | None = None, after: tuple[date, str, int] | None = None,
        limit: int = 500, now: datetime | None = None, direction: str | None = None,
    ) -> list[dict]:
        """Mapped rows of one kind, oldest first, from files not expired.
        `after` is the (row date, file id, row) of the last row already read;
        `direction` "in" or "out" keeps rows whose amount is above or below 0."""
        a_date, a_file, a_n = after if after else (None, None, None)
        async with self._scoped(tenant_id) as con:
            rows = await con.fetch(
                "SELECT r.file_id, r.n, r.data, f.layout FROM import_rows r "
                "JOIN import_files f ON f.id = r.file_id AND f.tenant_id = r.tenant_id "
                "WHERE r.tenant_id = $1 AND r.kind = $2 AND f.expires_at > $3 "
                "AND ($4::date IS NULL OR r.row_date >= $4) "
                "AND ($5::date IS NULL OR r.row_date <= $5) "
                "AND ($6::date IS NULL OR (r.row_date, r.file_id, r.n) > ($6, $7::text, $8::int)) "
                "AND ($10::text IS NULL OR ($10 = 'in' AND (r.data->>'amount_minor')::bigint > 0) "
                "     OR ($10 = 'out' AND (r.data->>'amount_minor')::bigint < 0)) "
                "ORDER BY r.row_date, r.file_id, r.n LIMIT $9",
                tenant_id, kind, now or datetime.now(UTC), since, until, a_date, a_file, a_n, limit,
                direction)
        return [{**_loads(r["data"]), "file_id": r["file_id"], "row": r["n"], "layout": r["layout"]}
                for r in rows]

    async def import_summary(
        self, tenant_id: str, now: datetime | None = None
    ) -> dict[str, dict]:
        """Per kind, what the tenant's live files cover: how many files and
        rows, and the first and last day of them."""
        async with self._scoped(tenant_id) as con:
            rows = await con.fetch(
                "SELECT kind, count(*) AS files, sum(row_count) AS rows, min(first_date) AS first, "
                "max(last_date) AS last FROM import_files WHERE tenant_id = $1 AND expires_at > $2 "
                "GROUP BY kind", tenant_id, now or datetime.now(UTC))
        return {r["kind"]: {"files": r["files"], "rows": int(r["rows"] or 0),
                            "first_date": r["first"], "last_date": r["last"]} for r in rows}

    async def save_layout(self, tenant_id: str, name: str, mapping: dict) -> dict:
        """Create or replace a saved mapping by name."""
        try:
            async with self._scoped(tenant_id) as con:
                count = await con.fetchval(
                    "SELECT count(*) FROM import_layouts WHERE tenant_id = $1 AND name <> $2",
                    tenant_id, name)
                if count >= LAYOUTS_KEPT:
                    raise ValueError(f"at most {LAYOUTS_KEPT} saved mappings; delete one first")
                row = await con.fetchrow(
                    "INSERT INTO import_layouts (tenant_id, name, kind, mapping) "
                    "VALUES ($1, $2, $3, $4::jsonb) ON CONFLICT (tenant_id, name) DO UPDATE "
                    "SET kind = EXCLUDED.kind, mapping = EXCLUDED.mapping, updated_at = now() "
                    f"RETURNING {_LAYOUT_COLS}",
                    tenant_id, name, mapping["kind"], _dumps(mapping))
        except asyncpg.ForeignKeyViolationError:
            raise KeyError(f"unknown tenant {tenant_id!r}") from None
        return _layout(row)

    async def list_layouts(self, tenant_id: str) -> list[dict]:
        async with self._scoped(tenant_id) as con:
            rows = await con.fetch(
                f"SELECT {_LAYOUT_COLS} FROM import_layouts WHERE tenant_id = $1 ORDER BY name",
                tenant_id)
        return [_layout(r) for r in rows]

    async def get_layout(self, tenant_id: str, name: str) -> dict | None:
        async with self._scoped(tenant_id) as con:
            row = await con.fetchrow(
                f"SELECT {_LAYOUT_COLS} FROM import_layouts WHERE tenant_id = $1 AND name = $2",
                tenant_id, name)
        return None if row is None else _layout(row)

    async def delete_layout(self, tenant_id: str, name: str) -> bool:
        async with self._scoped(tenant_id) as con:
            gone = await con.fetchval(
                "DELETE FROM import_layouts WHERE tenant_id = $1 AND name = $2 RETURNING name",
                tenant_id, name)
        return gone is not None

    async def sweep_imports(self, now: datetime | None = None) -> int:
        """Delete every tenant's expired files, by cascade their rows, and
        those tenants' stored runs that read files.

        Statements in one transaction, in this order: the first waits for
        any run being stored against a file it is about to delete, and the
        second, which starts after it, sees that run and takes it; the third
        takes the decisions on those checks' items, after any being recorded
        against a run the second deleted. As one statement they would share
        a snapshot, and such a run or decision would be missed.

        Across tenants on purpose, so as the login role, like deleting a
        tenant: it reads nothing back and touches only what has expired.
        """
        async with self.pool.acquire() as con, con.transaction():
            await con.execute(_RUNS_FIRST)
            gone = await con.fetch(
                "DELETE FROM import_files WHERE expires_at <= $1 RETURNING tenant_id",
                now or datetime.now(UTC))
            if gone:
                tenants, names = list({r["tenant_id"] for r in gone}), list(self.file_checks())
                await con.execute(
                    "DELETE FROM reconciliation_runs WHERE tenant_id = ANY($1::text[]) "
                    "AND (reads_files OR name = ANY($2::text[]))", tenants, names)
                await con.execute(
                    "DELETE FROM exception_decisions WHERE tenant_id = ANY($1::text[]) "
                    "AND (reads_files OR name = ANY($2::text[]))", tenants, names)
                await con.execute(
                    "DELETE FROM exception_suggestions WHERE tenant_id = ANY($1::text[]) "
                    "AND (reads_files OR name = ANY($2::text[]))", tenants, names)
                await con.execute(
                    "DELETE FROM webhook_events WHERE merchant_id = ANY($1::text[]) "
                    "AND (reads_files OR check_name = ANY($2::text[]))", tenants, names)
        return len(gone)

    # ── access log ──────────────────────────────────────────────────

    async def record_access(
        self, tenant_id: str, *, credential: str, ip: str, network: str, surface: str,
        target: str = "", at: datetime | None = None,
    ) -> Seen:
        """Write one access row, and say what was known before it.

        Both lookups are one index probe each: the oldest row of this
        credential, and any row of it from this network within the window.
        """
        at = at or datetime.now(UTC)
        async with self._scoped(tenant_id) as con:
            before = await con.fetchrow(
                "SELECT (SELECT min(at) FROM access_log WHERE tenant_id = $1 AND credential = $2) "
                "AS first_seen, EXISTS (SELECT 1 FROM access_log WHERE tenant_id = $1 "
                "AND credential = $2 AND network = $3 AND at > $4) AS known",
                tenant_id, credential, network, at - access_rules.NETWORK_MEMORY)
            await con.execute(
                "INSERT INTO access_log (tenant_id, at, credential, ip, network, surface, target) "
                "VALUES ($1, $2, $3, $4, $5, $6, $7)",
                tenant_id, at, credential, ip, network, surface, target)
        return Seen(known_network=before["known"], first_seen=before["first_seen"])

    async def access_entries(self, root_id: str, since: datetime, limit: int = 200) -> list[dict]:
        """A tenant's and its merchants' newest access rows, scoped to
        exactly that subtree, as `usage_buckets` reads the meter."""
        async with self.pool.acquire() as con, con.transaction():
            ids = await _subtree(con, root_id)
            await _enter_scope(con, ids)
            rows = await con.fetch(
                "SELECT tenant_id, at, credential, ip, network, surface, target FROM access_log "
                "WHERE tenant_id = ANY($1::text[]) AND at >= $2 ORDER BY at DESC LIMIT $3",
                ids, since, limit)
        return [dict(r) for r in rows]

    async def add_access_alert(
        self, tenant_id: str, *, kind: str, credential: str, detail: dict, at: datetime | None = None,
    ) -> dict:
        alert = {"id": f"alr_{uuid.uuid4().hex[:16]}", "tenant_id": tenant_id,
                 "at": at or datetime.now(UTC), "kind": kind, "credential": credential,
                 "detail": dict(detail), "mailed": False}
        async with self._scoped(tenant_id) as con:
            await con.execute(
                "INSERT INTO access_alerts (id, tenant_id, at, kind, credential, detail) "
                "VALUES ($1, $2, $3, $4, $5, $6::jsonb)",
                alert["id"], tenant_id, alert["at"], kind, credential, json.dumps(detail))
        return alert

    async def set_alert_mailed(self, tenant_id: str, alert_id: str) -> None:
        async with self._scoped(tenant_id) as con:
            await con.execute(
                "UPDATE access_alerts SET mailed = true WHERE tenant_id = $1 AND id = $2",
                tenant_id, alert_id)

    async def access_alerts(self, root_id: str, since: datetime) -> list[dict]:
        async with self.pool.acquire() as con, con.transaction():
            ids = await _subtree(con, root_id)
            await _enter_scope(con, ids)
            rows = await con.fetch(
                "SELECT id, tenant_id, at, kind, credential, detail, mailed FROM access_alerts "
                "WHERE tenant_id = ANY($1::text[]) AND at >= $2 ORDER BY at DESC",
                ids, since)
        return [{**dict(r), "detail": _loads(r["detail"])} for r in rows]

    async def volume_spikes(
        self, now: datetime | None = None, *, floor: int = access_rules.VOLUME_FLOOR,
        factor: int = access_rules.VOLUME_FACTOR,
    ) -> list[dict]:
        """Keys that read unusually much in the last hour, across tenants.

        The tenant list is identity, read as the login role; the access
        rows are read as TENANT_ROLE scoped to a batch of those tenants at
        a time, so row-level security holds for a check that spans them.
        A key with a volume alert in the quiet window is left out.
        """
        now = now or datetime.now(UTC)
        hour = timedelta(hours=1)
        ids = [r["id"] for r in await self.pool.fetch("SELECT id FROM tenants ORDER BY id")]
        out: list[dict] = []
        for i in range(0, len(ids), 500):
            batch = ids[i:i + 500]
            async with self._scoped(*batch) as con:
                rows = await con.fetch(
                    """
                    WITH recent AS (
                        SELECT tenant_id, credential, count(*) AS n FROM access_log
                        WHERE tenant_id = ANY($1::text[]) AND at > $2 AND at <= $3
                          AND starts_with(credential, $4)
                        GROUP BY tenant_id, credential
                    ), hours AS (
                        SELECT tenant_id, credential, count(*) AS n FROM access_log
                        WHERE tenant_id = ANY($1::text[]) AND at > $5 AND at <= $2
                          AND starts_with(credential, $4)
                        GROUP BY tenant_id, credential, date_trunc('hour', at)
                    ), prior AS (
                        SELECT tenant_id, credential, max(n) AS busiest FROM hours
                        GROUP BY tenant_id, credential
                    )
                    SELECT r.tenant_id, r.credential, r.n AS requests,
                           COALESCE(p.busiest, 0) AS busiest
                    FROM recent r LEFT JOIN prior p USING (tenant_id, credential)
                    WHERE r.n >= $6 AND r.n > $7 * COALESCE(p.busiest, 0)
                      AND NOT EXISTS (
                          SELECT 1 FROM access_alerts a
                          WHERE a.tenant_id = r.tenant_id AND a.credential = r.credential
                            AND a.kind = 'volume' AND a.at > $8)
                    ORDER BY r.tenant_id, r.credential
                    """,
                    batch, now - hour, now, access_rules.KEY_MARK,
                    now - hour - access_rules.VOLUME_WEEK, floor, factor,
                    now - access_rules.VOLUME_QUIET)
            out.extend(dict(r) for r in rows)
        return out

    # ── the daily check's settings ────────────────────────────────────

    async def get_notify(self, tenant_id: str) -> dict:
        """An account's choices about the daily check; both on when it has
        made none. `unsubscribe_token` is None until a mail needs one."""
        async with self._scoped(tenant_id) as con:
            row = await con.fetchrow(
                "SELECT daily_checks, finding_emails, unsubscribe_token, mailed_at, aging_days, large_amount "
                "FROM notify_settings WHERE tenant_id = $1", tenant_id)
        return dict(row) if row else dict(NOTIFY_DEFAULTS)

    async def set_notify(
        self, tenant_id: str, *, daily_checks: bool | None = None, finding_emails: bool | None = None,
        aging_days: int | None = None, large_amount: int | None = None,
    ) -> dict:
        """Change any of the choices; what is not given keeps its value."""
        try:
            async with self._scoped(tenant_id) as con:
                row = await con.fetchrow(
                    "INSERT INTO notify_settings (tenant_id, daily_checks, finding_emails, aging_days, large_amount) "
                    "VALUES ($1, COALESCE($2, true), COALESCE($3, true), COALESCE($4::integer, $6::integer), "
                    "COALESCE($5::bigint, $7::bigint)) "
                    "ON CONFLICT (tenant_id) DO UPDATE SET "
                    "daily_checks = COALESCE($2, notify_settings.daily_checks), "
                    "finding_emails = COALESCE($3, notify_settings.finding_emails), "
                    "aging_days = COALESCE($4::integer, notify_settings.aging_days), "
                    "large_amount = COALESCE($5::bigint, notify_settings.large_amount), updated_at = now() "
                    "RETURNING daily_checks, finding_emails, unsubscribe_token, mailed_at, aging_days, large_amount",
                    tenant_id, daily_checks, finding_emails, aging_days, large_amount,
                    NOTIFY_DEFAULTS["aging_days"], NOTIFY_DEFAULTS["large_amount"])
        except asyncpg.ForeignKeyViolationError:
            raise KeyError(f"unknown tenant {tenant_id!r}") from None
        return dict(row)

    async def notify_token(self, tenant_id: str) -> str:
        """The account's unsubscribe token, made on first use and kept, so
        the link in every mail it was ever sent goes on working."""
        try:
            async with self._scoped(tenant_id) as con:
                return await con.fetchval(
                    "INSERT INTO notify_settings (tenant_id, unsubscribe_token) VALUES ($1, $2) "
                    "ON CONFLICT (tenant_id) DO UPDATE SET unsubscribe_token = "
                    "COALESCE(notify_settings.unsubscribe_token, EXCLUDED.unsubscribe_token) "
                    "RETURNING unsubscribe_token",
                    tenant_id, new_unsubscribe_token(tenant_id))
        except asyncpg.ForeignKeyViolationError:
            raise KeyError(f"unknown tenant {tenant_id!r}") from None

    async def notify_mailed(self, tenant_id: str, at: datetime | None) -> None:
        """When the account was last mailed findings: at most one a day.
        None puts back "never", for a mail that did not go."""
        try:
            async with self._scoped(tenant_id) as con:
                await con.execute(
                    "INSERT INTO notify_settings (tenant_id, mailed_at) VALUES ($1, $2) "
                    "ON CONFLICT (tenant_id) DO UPDATE SET mailed_at = EXCLUDED.mailed_at",
                    tenant_id, at)
        except asyncpg.ForeignKeyViolationError:
            raise KeyError(f"unknown tenant {tenant_id!r}") from None

    # ── what the daily mail has told ──────────────────────────────────

    async def mail_told(self, tenant_ids: list[str]) -> dict[str, dict]:
        """What the daily mail has told each of these merchants' account:
        when it last named the merchant, and through when for each check."""
        if not tenant_ids:
            return {}
        async with self._scoped(*tenant_ids) as con:
            rows = await con.fetch(
                "SELECT tenant_id, told FROM mail_told WHERE tenant_id = ANY($1::text[])", list(tenant_ids))
        return {r["tenant_id"]: (_loads(r["told"]) or {}) for r in rows}

    async def set_mail_told(self, tenant_id: str, record: dict) -> None:
        """What the account has now been told of the merchant, in place of
        what it had."""
        try:
            async with self._scoped(tenant_id) as con:
                await con.execute(
                    "INSERT INTO mail_told (tenant_id, told, updated_at) VALUES ($1, $2::jsonb, now()) "
                    "ON CONFLICT (tenant_id) DO UPDATE SET told = EXCLUDED.told, updated_at = now()",
                    tenant_id, _dumps(record))
        except asyncpg.ForeignKeyViolationError:
            raise KeyError(f"unknown tenant {tenant_id!r}") from None

    # ── the daily check's own record ──────────────────────────────────

    async def daily_checks(self, tenant_ids: list[str]) -> dict[str, DailyCheck]:
        """The scheduler's record for each of these merchants that has one."""
        if not tenant_ids:
            return {}
        async with self._scoped(*tenant_ids) as con:
            rows = await con.fetch(
                "SELECT tenant_id, checked_at FROM daily_checks "
                "WHERE tenant_id = ANY($1::text[])", list(tenant_ids))
        return {r["tenant_id"]: DailyCheck(tenant_id=r["tenant_id"], checked_at=r["checked_at"]) for r in rows}

    async def claim_daily_check(self, tenant_id: str, at: datetime) -> None:
        """Say the merchant's check for today is taken, before it runs: a
        check that then fails, or cannot be stored, is still not due again
        until tomorrow."""
        try:
            async with self._scoped(tenant_id) as con:
                await con.execute(
                    "INSERT INTO daily_checks (tenant_id, checked_at) VALUES ($1, $2) "
                    "ON CONFLICT (tenant_id) DO UPDATE SET checked_at = EXCLUDED.checked_at",
                    tenant_id, at)
        except asyncpg.ForeignKeyViolationError:
            raise KeyError(f"unknown tenant {tenant_id!r}") from None

    async def sweep_access(self, now: datetime | None = None) -> int:
        """Delete access rows past RETENTION and alerts past ALERT_RETENTION.

        Across tenants, as the login role, like `sweep_imports`: it reads
        nothing back and touches only what has aged out.
        """
        now = now or datetime.now(UTC)
        status = await self.pool.execute(
            "DELETE FROM access_log WHERE at < $1", now - access_rules.RETENTION)
        await self.pool.execute(
            "DELETE FROM access_alerts WHERE at < $1", now - access_rules.ALERT_RETENTION)
        return int(status.split()[-1])

    # ── webhooks ────────────────────────────────────────────────────

    def _webhook_secret(self, row) -> str:
        record = SealedCredential(tenant_id=row["tenant_id"], connector="webhook", field_name=row["id"],
                                  ciphertext=bytes(row["ciphertext"]), wrapped_key=bytes(row["wrapped_key"]),
                                  key_id=row["key_id"])
        data_key = self._master.unwrap(record.wrapped_key)
        return open_sealed(data_key, record.ciphertext, aad=record.aad).decode()

    async def add_webhook_endpoint(
        self, tenant_id: str, *, url: str, secret: str, created_by: str, at: datetime, api_version: str,
    ) -> WebhookEndpoint:
        """A new address, its secret sealed for this account and this address
        alone, sent its events in `api_version`. At most WEBHOOK_ENDPOINTS_MAX
        an account, counted under a lock on the account's addresses so two at
        once cannot both pass."""
        if versions.in_effect(api_version) is None:
            raise ValueError(f"not a version: {api_version!r}")
        endpoint_id = f"whe_{uuid.uuid4().hex[:16]}"
        data_key = new_key()
        record = SealedCredential(tenant_id=tenant_id, connector="webhook", field_name=endpoint_id,
                                  ciphertext=b"", wrapped_key=b"", key_id=self._master.key_id)
        try:
            async with self._scoped(tenant_id) as con:
                await con.execute("SELECT pg_advisory_xact_lock(hashtext('webhook_endpoints:' || $1))", tenant_id)
                count = await con.fetchval("SELECT count(*) FROM webhook_endpoints WHERE tenant_id = $1", tenant_id)
                if count >= WEBHOOK_ENDPOINTS_MAX:
                    raise EndpointsFull(tenant_id)
                row = await con.fetchrow(
                    "INSERT INTO webhook_endpoints AS p (id, tenant_id, url, ciphertext, wrapped_key, key_id, hint, "
                    "created_at, created_by, api_version) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10) "
                    f"RETURNING {_ENDPOINT_COLS}, 0 AS pending",
                    endpoint_id, tenant_id, url, seal(data_key, secret.encode(), aad=record.aad),
                    self._master.wrap(data_key), self._master.key_id, secret[:10], at, created_by, api_version)
        except asyncpg.ForeignKeyViolationError:
            raise KeyError(f"unknown tenant {tenant_id!r}") from None
        return _endpoint(row)

    async def webhook_endpoints(self, tenant_ids: list[str], *, enabled_only: bool = False) -> list[WebhookEndpoint]:
        if not tenant_ids:
            return []
        async with self._scoped(*tenant_ids) as con:
            rows = await con.fetch(
                f"SELECT {_ENDPOINT_COLS}, (SELECT count(*) FROM webhook_deliveries d "
                "WHERE d.endpoint_id = p.id AND d.state = 'pending') AS pending "
                "FROM webhook_endpoints p WHERE p.tenant_id = ANY($1::text[]) "
                "AND (NOT $2 OR p.disabled_at IS NULL) ORDER BY p.created_at, p.id",
                list(tenant_ids), enabled_only)
        return [_endpoint(r) for r in rows]

    async def delete_webhook_endpoint(self, tenant_id: str, endpoint_id: str) -> bool:
        async with self._scoped(tenant_id) as con:
            gone = await con.fetchval(
                "DELETE FROM webhook_endpoints WHERE tenant_id = $1 AND id = $2 RETURNING id", tenant_id, endpoint_id)
        return gone is not None

    async def enable_webhook_endpoint(self, tenant_id: str, endpoint_id: str) -> WebhookEndpoint | None:
        async with self._scoped(tenant_id) as con:
            row = await con.fetchrow(
                "UPDATE webhook_endpoints p SET disabled_at = NULL, disabled_why = NULL, failing_since = NULL "
                f"WHERE p.tenant_id = $1 AND p.id = $2 RETURNING {_ENDPOINT_COLS}, 0 AS pending",
                tenant_id, endpoint_id)
        return None if row is None else _endpoint(row)

    async def disable_webhook_endpoint(self, tenant_id: str, endpoint_id: str, at: datetime, why: str) -> bool:
        async with self._scoped(tenant_id) as con:
            done = await con.fetchval(
                "UPDATE webhook_endpoints SET disabled_at = $3, disabled_why = $4 "
                "WHERE tenant_id = $1 AND id = $2 AND disabled_at IS NULL RETURNING id",
                tenant_id, endpoint_id, at, why)
            if done is not None:
                await con.execute(
                    "UPDATE webhook_deliveries SET state = 'failed', next_at = NULL, claimed_until = NULL "
                    "WHERE tenant_id = $1 AND endpoint_id = $2 AND state = 'pending'", tenant_id, endpoint_id)
        return done is not None

    async def webhook_secret(self, tenant_id: str, endpoint_id: str) -> tuple[str, str, str] | None:
        """The address, its secret and the version it is sent in."""
        async with self._scoped(tenant_id) as con:
            row = await con.fetchrow(
                "SELECT id, tenant_id, url, ciphertext, wrapped_key, key_id, api_version FROM webhook_endpoints "
                "WHERE tenant_id = $1 AND id = $2", tenant_id, endpoint_id)
        return None if row is None else (row["url"], self._webhook_secret(row), row["api_version"])

    async def add_webhook_events(self, merchant_id: str, run_id: str | None, events: list[dict],
                                 at: datetime) -> int:
        """Store events about one merchant, each for the account it is sent
        to, and a delivery of each to every address of that account that is
        on. Made from a stored run (`run_id`), they are stored only while it
        is: the run is held until they are, so a file deletion that takes
        the run waits, and then takes them too."""
        if not events:
            return 0
        receivers = sorted({e["tenant_id"] for e in events})
        ids = [e["id"] for e in events]
        async with self._scoped(merchant_id, *receivers) as con:
            if run_id is not None:
                held = await con.fetchval(
                    "SELECT id FROM reconciliation_runs WHERE id = $1 AND tenant_id = $2 FOR KEY SHARE",
                    run_id, merchant_id)
                if held is None:
                    return 0
            await con.execute(
                "INSERT INTO webhook_events (id, tenant_id, merchant_id, type, kind, check_name, item_key, "
                "run_id, reads_files, created_at, body) "
                "SELECT i, t, $3::text, ty, k, c, ik, $4::text, rf, $5::timestamptz, b FROM unnest($1::text[], $2::text[], $6::text[], "
                "$7::text[], $8::text[], $9::text[], $10::boolean[], $11::text[]) AS x(i, t, ty, k, c, ik, rf, b)",
                ids, [e["tenant_id"] for e in events], merchant_id, run_id, at,
                [e["type"] for e in events], [e.get("kind") for e in events],
                [e.get("check_name") for e in events], [e.get("item_key") for e in events],
                [bool(e.get("reads_files")) for e in events], [e["body"] for e in events])
            await con.execute(
                "INSERT INTO webhook_deliveries (endpoint_id, event_id, tenant_id, event_at, next_at) "
                "SELECT p.id, e.id, e.tenant_id, e.created_at, e.created_at FROM webhook_events e "
                "JOIN webhook_endpoints p ON p.tenant_id = e.tenant_id AND p.disabled_at IS NULL "
                "WHERE e.id = ANY($1::text[])", ids)
        return len(events)

    async def webhook_due(self, now: datetime, limit: int = 100) -> list[str]:
        """The accounts with a delivery due. Across accounts on purpose, as the
        login role, like the sweeps: it reads which accounts, nothing of them;
        each account's deliveries are then claimed in its own scope."""
        rows = await self.pool.fetch(
            "SELECT tenant_id FROM webhook_deliveries WHERE state = 'pending' AND next_at <= $1 "
            "AND (claimed_until IS NULL OR claimed_until < $1) GROUP BY tenant_id "
            "ORDER BY min(next_at) LIMIT $2", now, limit)
        return [r["tenant_id"] for r in rows]

    async def claim_webhooks(self, tenant_id: str, now: datetime, until: datetime, limit: int, *,
                             per_address: int | None = None, skip: Collection[str] = ()) -> list[WebhookClaim]:
        """Up to `limit` of an account's due deliveries, oldest due first, at
        most `per_address` an address and none for an address in `skip`,
        held by this round until `until`; one another round holds is skipped."""
        async with self._scoped(tenant_id) as con:
            rows = await con.fetch(
                "WITH ranked AS (SELECT d.endpoint_id, d.event_id, row_number() OVER ("
                " PARTITION BY d.endpoint_id ORDER BY d.next_at, d.event_at, d.event_id) AS n "
                "FROM webhook_deliveries d JOIN webhook_endpoints p ON p.id = d.endpoint_id AND p.disabled_at IS NULL "
                "WHERE d.tenant_id = $1 AND d.state = 'pending' AND d.next_at <= $2 "
                "AND (d.claimed_until IS NULL OR d.claimed_until < $2) AND NOT (d.endpoint_id = ANY($5::text[]))), "
                "due AS (SELECT d.endpoint_id, d.event_id FROM webhook_deliveries d "
                "JOIN ranked r ON r.endpoint_id = d.endpoint_id AND r.event_id = d.event_id "
                "WHERE r.n <= $6 AND (d.claimed_until IS NULL OR d.claimed_until < $2) "
                "ORDER BY d.next_at, d.event_at, d.event_id LIMIT $4 FOR UPDATE OF d SKIP LOCKED) "
                "UPDATE webhook_deliveries d SET claimed_until = $3 FROM due "
                "WHERE d.endpoint_id = due.endpoint_id AND d.event_id = due.event_id "
                "RETURNING d.endpoint_id, d.event_id, d.attempts, d.event_at, d.next_at",
                tenant_id, now, until, limit, list(skip), per_address or limit)
            if not rows:
                return []
            bodies = {r["id"]: r["body"] for r in await con.fetch(
                "SELECT id, body FROM webhook_events WHERE id = ANY($1::text[])", [r["event_id"] for r in rows])}
            ends = {r["id"]: r for r in await con.fetch(
                "SELECT id, tenant_id, url, ciphertext, wrapped_key, key_id, api_version FROM webhook_endpoints "
                "WHERE id = ANY($1::text[])", list({r["endpoint_id"] for r in rows}))}
        secrets = {k: self._webhook_secret(v) for k, v in ends.items()}
        rows = sorted(rows, key=lambda r: (r["next_at"], r["event_at"], r["event_id"]))
        return [WebhookClaim(endpoint_id=r["endpoint_id"], event_id=r["event_id"], tenant_id=tenant_id,
                             url=ends[r["endpoint_id"]]["url"], secret=secrets[r["endpoint_id"]],
                             body=bodies[r["event_id"]], attempts=r["attempts"], event_at=r["event_at"],
                             api_version=ends[r["endpoint_id"]]["api_version"])
                for r in rows if r["event_id"] in bodies and r["endpoint_id"] in ends]

    async def release_webhooks(self, tenant_id: str, deliveries: list[tuple[str, str]]) -> None:
        """Give back deliveries a round took and will not send: due again at
        the next round, as they were."""
        if not deliveries:
            return
        async with self._scoped(tenant_id) as con:
            await con.execute(
                "UPDATE webhook_deliveries d SET claimed_until = NULL FROM unnest($2::text[], $3::text[]) AS x(e, v) "
                "WHERE d.tenant_id = $1 AND d.endpoint_id = x.e AND d.event_id = x.v AND d.state = 'pending'",
                tenant_id, [e for e, _ in deliveries], [v for _, v in deliveries])

    async def webhook_delivered(self, tenant_id: str, endpoint_id: str, event_id: str, *,
                                at: datetime, status: int) -> None:
        async with self._scoped(tenant_id) as con:
            await con.execute(
                "UPDATE webhook_deliveries SET state = 'delivered', attempts = attempts + 1, next_at = NULL, "
                "claimed_until = NULL, last_at = $4, last_status = $5, last_error = NULL "
                "WHERE tenant_id = $1 AND endpoint_id = $2 AND event_id = $3", tenant_id, endpoint_id, event_id,
                at, status)
            await con.execute(
                "UPDATE webhook_endpoints SET last_ok_at = $3, failing_since = NULL "
                "WHERE tenant_id = $1 AND id = $2", tenant_id, endpoint_id, at)

    async def webhook_failed(
        self, tenant_id: str, endpoint_id: str, event_id: str, *, at: datetime, status: int | None,
        error: str | None, next_at: datetime | None, hold_until: datetime | None,
    ) -> datetime | None:
        """One failed attempt: tried again at `next_at`, or given up when it is
        None. The address is failing since its first failure after its last
        success; `hold_until` holds its other deliveries back too, when the
        failure was the address's and not this event's."""
        async with self._scoped(tenant_id) as con:
            done = await con.fetchval(
                "UPDATE webhook_deliveries SET state = CASE WHEN $4::timestamptz IS NULL THEN 'failed' "
                "ELSE 'pending' END, attempts = attempts + 1, next_at = $4, claimed_until = NULL, last_at = $5, "
                "last_status = $6, last_error = $7 WHERE tenant_id = $1 AND endpoint_id = $2 AND event_id = $3 "
                "RETURNING event_id", tenant_id, endpoint_id, event_id, next_at, at, status, error)
            if done is None:
                return None
            since = await con.fetchval(
                "UPDATE webhook_endpoints SET failing_since = COALESCE(failing_since, $3) "
                "WHERE tenant_id = $1 AND id = $2 RETURNING failing_since", tenant_id, endpoint_id, at)
            if hold_until is not None:
                await con.execute(
                    "UPDATE webhook_deliveries SET next_at = GREATEST(next_at, $4), claimed_until = NULL "
                    "WHERE tenant_id = $1 AND endpoint_id = $2 AND event_id <> $3 AND state = 'pending'",
                    tenant_id, endpoint_id, event_id, hold_until)
        return since

    async def webhook_events(self, tenant_id: str, *, after: str | None, since: datetime,
                             limit: int, types: Collection[str] | None = None) -> list[WebhookEvent]:
        """The account's events, oldest first, from `since` and after the
        event `after` (one of its own; another's lists nothing)."""
        async with self._scoped(tenant_id) as con:
            cursor = None
            if after is not None:
                cursor = await con.fetchrow(
                    "SELECT created_at, id FROM webhook_events WHERE tenant_id = $1 AND id = $2", tenant_id, after)
                if cursor is None:
                    return []
            rows = await con.fetch(
                "SELECT id, tenant_id, merchant_id, type, created_at, body FROM webhook_events "
                "WHERE tenant_id = $1 AND created_at >= $2 AND ($3::timestamptz IS NULL OR (created_at, id) > ($3, $4)) "
                "AND ($5::text[] IS NULL OR type = ANY($5::text[])) ORDER BY created_at, id LIMIT $6",
                tenant_id, since, cursor["created_at"] if cursor else None, cursor["id"] if cursor else None,
                None if types is None else list(types), limit)
            sent = await con.fetch(
                "SELECT event_id, endpoint_id, state, attempts, last_status, last_at, next_at "
                "FROM webhook_deliveries WHERE tenant_id = $1 AND event_id = ANY($2::text[]) "
                "ORDER BY endpoint_id", tenant_id, [r["id"] for r in rows])
        by_event: dict[str, list[dict]] = {}
        for d in sent:
            by_event.setdefault(d["event_id"], []).append(
                {k: d[k] for k in ("endpoint_id", "state", "attempts", "last_status", "last_at", "next_at")})
        return [WebhookEvent(id=r["id"], tenant_id=r["tenant_id"], merchant_id=r["merchant_id"], type=r["type"],
                             created_at=r["created_at"], body=r["body"], deliveries=tuple(by_event.get(r["id"], ())))
                for r in rows]

    async def sweep_webhooks(self, before: datetime) -> int:
        """Delete every account's events older than `before`, and by cascade
        their deliveries. Across accounts, as the login role, like the other
        sweeps: it reads nothing back."""
        status = await self.pool.execute("DELETE FROM webhook_events WHERE created_at < $1", before)
        return int(status.split()[-1])


async def _subtree(con, root_id: str) -> list[str]:
    """A tenant and everything below it. Recursive rather than a join on
    parent_id: the hierarchy is two levels today but this should not be
    the thing that breaks when a reseller tier appears."""
    rows = await con.fetch(
        """
        WITH RECURSIVE subtree AS (
            SELECT id FROM tenants WHERE id = $1
            UNION ALL
            SELECT t.id FROM tenants t JOIN subtree s ON t.parent_id = s.id
        )
        SELECT id FROM subtree
        """,
        root_id,
    )
    return [r["id"] for r in rows]


# ── support: row shapes ─────────────────────────────────────────────

def _conversation(row) -> SupportConversation:
    return SupportConversation(
        id=row["id"], tenant_id=row["tenant_id"], messages=_loads(row["messages"]) or [],
        turns=row["turns"], created_at=row["created_at"], updated_at=row["updated_at"],
    )


def _ticket(row) -> SupportTicket:
    return SupportTicket(
        id=row["id"], tenant_id=row["tenant_id"], conversation_id=row["conversation_id"],
        severity=row["severity"], category=row["category"], summary=row["summary"],
        notified=row["notified"], created_at=row["created_at"], brief=_loads(row["brief"]),
        status=row["status"], resolved_at=row["resolved_at"],
    )


_TICKET_COLS = ("id, tenant_id, conversation_id, severity, category, summary, notified, "
                "created_at, brief, status, resolved_at")


# ── reconciliation runs: row shapes ─────────────────────────────────

_RUN_COLS = ("id, tenant_id, kind, name, surface, status, started_at, finished_at, "
             "summary, rows, error, reads_files")
_RUN_COLS_NO_ROWS = ("id, tenant_id, kind, name, surface, status, started_at, "
                     "finished_at, summary, NULL::jsonb AS rows, error, reads_files")
#: A stored run that read imported files goes when any file of its account
#: does (deleted or expired), in the transaction that removes the file and
#: in a statement after the one that removes it. $2: the names of the
#: checks that read files, for a run stored without the mark.
#: Every transaction that touches both stored runs and imported files takes
#: the runs table first, as the schema run does at a start. Taken in the
#: other order, a delete, a run being stored against the file and an
#: instance starting at that moment waited on each other in a ring, and
#: Postgres ended one of them. The lock is the one any write to the table
#: takes, so it holds nobody up.
_RUNS_FIRST = "LOCK TABLE reconciliation_runs IN ROW EXCLUSIVE MODE"
_DROP_FILE_RUNS = ("DELETE FROM reconciliation_runs WHERE tenant_id = $1 "
                   "AND (reads_files OR name = ANY($2::text[]))")
#: And, in the statement after it, the decisions on those checks' items,
#: whose notes may quote the same files. A decision being recorded holds its
#: run, so the statement above waits for it and this one, which starts after,
#: sees it.
_DROP_FILE_DECISIONS = ("DELETE FROM exception_decisions WHERE tenant_id = $1 "
                        "AND (reads_files OR name = ANY($2::text[]))")
#: And the suggestions on them, whose evidence quotes the same files. One
#: being kept holds its run, as a decision does.
_DROP_FILE_SUGGESTIONS = ("DELETE FROM exception_suggestions WHERE tenant_id = $1 "
                          "AND (reads_files OR name = ANY($2::text[]))")
#: And the webhook events made from them, whichever account they were sent
#: to (an event is visible to its merchant's scope as well as its
#: account's). One being stored holds its run, as a decision does.
_DROP_FILE_EVENTS = ("DELETE FROM webhook_events WHERE merchant_id = $1 "
                     "AND (reads_files OR check_name = ANY($2::text[]))")


_ENDPOINT_COLS = ("p.id, p.tenant_id, p.url, p.hint, p.created_at, p.created_by, p.api_version, p.disabled_at, "
                  "p.disabled_why, p.failing_since, p.last_ok_at")


def _endpoint(row) -> WebhookEndpoint:
    return WebhookEndpoint(
        id=row["id"], tenant_id=row["tenant_id"], url=row["url"], hint=row["hint"], created_at=row["created_at"],
        created_by=row["created_by"], api_version=row["api_version"], disabled_at=row["disabled_at"],
        disabled_why=row["disabled_why"], failing_since=row["failing_since"], last_ok_at=row["last_ok_at"],
        pending=int(row["pending"] or 0))


def _dumps(value) -> str | None:
    return None if value is None else json.dumps(_storable(value), default=str)


def _storable(value):
    """The same value with the two things jsonb refuses in a string taken
    out: U+0000 and a surrogate with no pair. Both can arrive in a rail's own
    text (an order reference), and one of them in one row would otherwise
    stop the whole run from being stored."""
    if isinstance(value, str):
        if "\x00" in value:
            value = value.replace("\x00", "\ufffd")
        try:
            value.encode("utf-8")
        except UnicodeEncodeError:
            value = value.encode("utf-8", "replace").decode("utf-8")
        return value
    if isinstance(value, dict):
        return {_storable(k) if isinstance(k, str) else k: _storable(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [_storable(v) for v in value]
    return value


def _loads(value):
    """asyncpg hands jsonb back as text unless a codec is registered."""
    if value is None or not isinstance(value, str):
        return value
    return json.loads(value)


_DECISION_COLS = ("id, seq, tenant_id, kind, name, item_key, status, prior_status, owner, note, "
                  "actor_tenant_id, actor_name, credential, run_id, reads_files, idempotency_key, "
                  "request_hash, created_at, terms, closed_before, suggestion_id, from_suggestion")


def _decision(row) -> Decision:
    return Decision(
        id=row["id"], seq=row["seq"], tenant_id=row["tenant_id"], kind=row["kind"], name=row["name"],
        key=row["item_key"], status=row["status"], prior_status=row["prior_status"],
        owner=row["owner"], note=row["note"], actor_tenant_id=row["actor_tenant_id"],
        actor_name=row["actor_name"], credential=row["credential"], run_id=row["run_id"],
        reads_files=row["reads_files"], idempotency_key=row["idempotency_key"],
        request_hash=row["request_hash"], created_at=row["created_at"], terms=row["terms"],
        closed_before=row["closed_before"], suggestion_id=row["suggestion_id"],
        from_suggestion=row["from_suggestion"],
    )


_SUGGESTION_COLS = ("id, tenant_id, kind, name, item_key, terms, run_id, reads_files, status, note, "
                    "evidence, confidence, model, actor_tenant_id, actor_name, credential, created_at, "
                    "answer, answered_by_tenant_id, answered_by_name, answered_credential, answered_at, "
                    "answer_note, decision_id")


def _suggestion(row) -> Suggestion:
    return Suggestion(
        id=row["id"], tenant_id=row["tenant_id"], kind=row["kind"], name=row["name"],
        key=row["item_key"], terms=row["terms"], run_id=row["run_id"], reads_files=row["reads_files"],
        status=row["status"], note=row["note"], evidence=_loads(row["evidence"]) or [],
        confidence=row["confidence"], model=row["model"], actor_tenant_id=row["actor_tenant_id"],
        actor_name=row["actor_name"], credential=row["credential"], created_at=row["created_at"],
        answer=row["answer"], answered_by_tenant_id=row["answered_by_tenant_id"],
        answered_by_name=row["answered_by_name"], answered_credential=row["answered_credential"],
        answered_at=row["answered_at"], answer_note=row["answer_note"], decision_id=row["decision_id"],
    )


async def _by_idempotency(con, tenant_id: str, idempotency_key: str) -> Decision | None:
    """On a connection already scoped to the tenant: the decision made under
    this Idempotency-Key."""
    row = await con.fetchrow(
        f"SELECT {_DECISION_COLS} FROM exception_decisions "
        "WHERE tenant_id = $1 AND idempotency_key = $2", tenant_id, idempotency_key)
    return None if row is None else _decision(row)


def _replayed(done: Decision, request_hash: str) -> tuple[Decision, bool]:
    """A decision already made under the Idempotency-Key: the same one when
    the request is the same, refused when it is another."""
    if done.request_hash != request_hash:
        raise DecisionConflict("this Idempotency-Key was used for a different decision")
    return done, True


def _run(row) -> RunRecord:
    return RunRecord(
        id=row["id"], tenant_id=row["tenant_id"], kind=row["kind"], name=row["name"],
        surface=row["surface"], status=row["status"], started_at=row["started_at"],
        finished_at=row["finished_at"], summary=_loads(row["summary"]),
        rows=_loads(row["rows"]), error=row["error"], reads_files=row["reads_files"],
    )


# ── imported files: row shapes ──────────────────────────────────────

_IMPORT_COLS = ("id, tenant_id, kind, filename, format, layout, mapping, sha256, row_count, "
                "skipped, skipped_rows, card_columns, first_date, last_date, created_at, expires_at")
#: Rows per INSERT: six arrays of this length stay well inside one message.
_IMPORT_CHUNK = 5000


def _import(row) -> ImportFile:
    return ImportFile(
        id=row["id"], tenant_id=row["tenant_id"], kind=row["kind"], filename=row["filename"],
        format=row["format"], layout=row["layout"], mapping=_loads(row["mapping"]) or {},
        sha256=row["sha256"], row_count=row["row_count"], skipped=row["skipped"],
        skipped_rows=_loads(row["skipped_rows"]) or [], card_columns=_loads(row["card_columns"]) or [],
        first_date=row["first_date"], last_date=row["last_date"], created_at=row["created_at"],
        expires_at=row["expires_at"],
    )


_LAYOUT_COLS = "name, kind, mapping, created_at, updated_at"


def _layout(row) -> dict:
    return {"name": row["name"], "kind": row["kind"], "mapping": _loads(row["mapping"]) or {},
            "created_at": row["created_at"], "updated_at": row["updated_at"]}

