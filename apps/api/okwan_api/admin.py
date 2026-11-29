"""Tenant provisioning for platforms.

An ISV holds one account and provisions a tenant per merchant. These
routes are the API version of what the CLI does, scoped by the same
boundary: a tenant may act on itself and its descendants, nothing else.

Root tenants are created by self-serve signup (`signup.py`), gated on
a verified email. They were CLI-only until §9 2026-10-02: an endpoint
that mints root accounts was an open door with no user. Once there are
users, the open door is the point, and hand-run onboarding is what stood
between the product and the first ISV.

Every route here accepts an API key or a dashboard session. Anything
outside the caller's subtree answers 404, never 403.

Two routes here read rails beyond a connection test: the reconciliation
runs, so the dashboard can show a merchant's finding (§9 2026-10-03).
They run *as the target tenant*: its vault, its plan gate, its meter.
The data routes (`/v1/reconciliations/*`, SQL, connector REST, hosted
MCP) stay key-only.
"""
from __future__ import annotations

import unicodedata
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from okwan_core import OkwanError, UpstreamError, all_connectors
from okwan_core import get as get_connector
from okwan_core.renewal import writing
from okwan_recon.across import OUTCOMES, run_across
from okwan_recon.emitters.mcp import paged
from okwan_recon.emitters.rest import mapped, rest_page, vault_resolver
from okwan_recon.engine import STATUSES, ref_paths
from okwan_recon.paging import DEFAULT_ROWS, MAX_ROWS
from okwan_recon.registry import get as get_reconciliation
from okwan_recon.registry import get_across
from okwan_recon.runner import run
from okwan_vault import READ, SandboxRefused
from okwan_vault.authz import MAX_DEPTH, Forbidden, ancestors, require_administer
from okwan_vault.usage import month_start
from pydantic import BaseModel, Field, field_validator

from .auth import admin_actor, check_quota, get_store, meter, quota_for
from .ratelimit import TEST_IP, TEST_TENANT, client_ip, enforce
from .runs import record_run, run_clock, run_dict, twice_currency
from .scrub import scrub as _scrub
from .scrub import secrets_of as _secrets_of

#: The two invisible characters a name may hold: the joiners that Persian,
#: Indic scripts and emoji sequences are written with, and only between two
#: characters of such a script.
_JOINERS = frozenset("\u200c\u200d")
TOO_DEEP = (f"Merchants can be nested {MAX_DEPTH} levels below an account and no deeper: below that, the "
            "account could not open them and its plan would not cover them.")


def _selector(n: int) -> bool:
    """A variation selector: how the character before it is drawn."""
    return 0xFE00 <= n <= 0xFE0F or 0xE0100 <= n <= 0xE01EF


class CreateTenantIn(BaseModel):
    name: str = Field(min_length=1, max_length=200,
                      description="Merchant or workspace name: one line of text")

    @field_validator("name")
    @classmethod
    def _one_line(cls, value: str) -> str:
        """A name is shown in the dashboard, in logs and in the account's
        mail, so it is one line of visible text: no line break, no control
        character, and no invisible one (a zero-width space, a character that
        reorders the text around it) other than a joiner inside a word of a
        script that is written with one."""
        from .exceptions import _IGNORABLE  # drawn as nothing: the rule a note is held to

        value = value.strip()
        for i, c in enumerate(value):
            kind = unicodedata.category(c)
            if kind in {"Cc", "Cs", "Zl", "Zp"} or (kind == "Cf" and c not in _JOINERS):
                raise ValueError("a name is one line of text, with no line breaks, control or invisible characters")
            # A variation selector is let through only where it picks how the
            # symbol before it is drawn (a coffee cup as an emoji); every other character drawn as
            # nothing (a Hangul filler, a blank braille cell) is refused.
            if ord(c) in _IGNORABLE and not (_selector(ord(c)) and i and unicodedata.category(value[i - 1])[0] == "S"):
                raise ValueError("a name is one line of text, with no line breaks, control or invisible characters")
            if c in _JOINERS:
                around = value[i - 1:i] + value[i + 1:i + 2]
                if len(around) < 2 or any(ord(n) < 128 or unicodedata.category(n)[0] in "CZ" for n in around):
                    raise ValueError("a name is one line of text, with no line breaks, control or invisible characters")
        if not any(unicodedata.category(c)[0] in "LNPS" and ord(c) not in _IGNORABLE for c in value):
            raise ValueError("a name needs at least one visible character")
        return value


class IssueKeyIn(BaseModel):
    scope: Literal["read", "admin"] = Field(
        "read", description="`read` (the default) reads data through REST, SQL and MCP; `admin` also manages "
                            "merchants, keys, connections and imports. Give an AI client a read key.")


class CredentialIn(BaseModel):
    connector: str = Field(description="Connector name, e.g. 'stripe'")
    field: str = Field(description="Credential field, e.g. 'secret_key'")
    value: str = Field(min_length=1, description="Written to the vault, never returned")


async def _guard(actor, target_id: str) -> None:
    try:
        await require_administer(get_store(), actor.id, target_id)
    except Forbidden as exc:
        # 404 rather than 403: a tenant outside the caller's subtree should
        # not be distinguishable from one that does not exist, or the API
        # becomes an oracle for enumerating other customers' tenant ids.
        raise HTTPException(404, f"no such tenant: {target_id}") from exc


def _public(tenant) -> dict[str, Any]:
    return {
        "id": tenant.id,
        "name": tenant.name,
        "parent_id": tenant.parent_id,
        "created_at": tenant.created_at.isoformat(),
        "sandbox": tenant.sandbox,
    }


def build_router() -> APIRouter:
    router = APIRouter(prefix="/v1/tenants", tags=["tenants"])

    @router.get("")
    async def list_tenants(actor=Depends(admin_actor)) -> dict[str, Any]:
        """The caller's own record and the tenants it has provisioned."""
        children = await get_store().children_of(actor.id)
        return {"self": _public(actor), "children": [_public(c) for c in children]}

    @router.post("", status_code=201)
    async def create_tenant(
        body: CreateTenantIn, request: Request, actor=Depends(admin_actor)
    ) -> dict[str, Any]:
        """Provision a tenant beneath the caller."""
        # Deeper than this the account above could not open the tenant
        # (authz.ancestors) and its usage would not reach the account's plan
        # (usage.billing_root): refused here, so no such tenant exists.
        if len(await ancestors(get_store(), actor.id)) >= MAX_DEPTH:
            raise HTTPException(400, TOO_DEEP)
        if actor.sandbox:
            from .sandbox import making_in, room_for_one

            await making_in(request, actor)
            await room_for_one(actor)
        tenant = await get_store().create_tenant(body.name, parent_id=actor.id)
        if tenant.sandbox:
            # A merchant made in the sandbox starts with the sample week.
            from .sandbox import seeded

            await seeded(tenant.id)
        return _public(tenant)

    @router.post("/{tenant_id}/keys", status_code=201)
    async def issue_key(
        tenant_id: str, request: Request, body: IssueKeyIn | None = None, actor=Depends(admin_actor)
    ) -> dict[str, Any]:
        """Issue an API key for a tenant in the caller's subtree.

        Read-only unless `scope` is `admin`: a read key reads data through
        REST, SQL and MCP; only an admin key also manages merchants, keys,
        connections and imports. The secret is returned exactly once; only
        its hash is stored.
        """
        await _guard(actor, tenant_id)
        if actor.sandbox:
            # A test key minting test keys is held to the sandbox's limit.
            from .sandbox import making_in

            await making_in(request, actor)
        scope = body.scope if body else READ
        full, record = await get_store().issue_key(tenant_id, scope=scope)
        return {
            "key_id": record.id,
            "prefix": record.prefix,
            "scope": record.scope,
            "secret": full,
            "note": "shown once — store it now",
        }

    @router.delete("/keys/{key_id}", status_code=204)
    async def revoke_key(key_id: str, actor=Depends(admin_actor)) -> None:
        """Revoke a key. Effective immediately on the next request."""
        store = get_store()
        owner = await store.key_owner(key_id)
        missing = HTTPException(404, f"no such key: {key_id}")
        if owner is None:
            raise missing
        try:
            await _guard(actor, owner)
            await store.revoke_key(key_id)
        except (HTTPException, KeyError) as exc:
            # Someone else's key reads exactly like a key that never existed.
            raise missing from exc

    @router.put("/{tenant_id}/credentials", status_code=204)
    async def put_credential(
        tenant_id: str, body: CredentialIn, actor=Depends(admin_actor)
    ) -> None:
        """Store an upstream credential for a tenant in the caller's subtree.

        Validated against the connector's declared fields, so a typo fails
        here rather than surfacing later as an unexplained auth error.
        """
        await _guard(actor, tenant_id)
        connector = _connector(body.connector, status=400)
        if getattr(connector.auth, "connect", "fields") == "oauth":
            # Its fields are written by its own Connect flow (connect.py),
            # never typed: a pasted token would skip the company check.
            raise HTTPException(400, f"{body.connector} connects with its Connect button, not typed credentials")
        if body.field not in connector.auth.required_fields:
            raise HTTPException(
                400,
                f"{body.connector} takes "
                f"{', '.join(connector.auth.required_fields)}",
            )
        try:
            # Under the connection's write lock, so a renewal in flight sees
            # the typed field and writes nothing over it (okwan_core.renewal).
            async with writing(tenant_id, body.connector):
                await get_store().put_credential(
                    tenant_id, body.connector, body.field, body.value
                )
                # A typed field replaces what a Connect flow wrote: left in
                # place, its refresh token would renew over the pasted token.
                if connector.auth.optional_fields:
                    await get_store().forget_credentials(tenant_id, body.connector,
                                                         connector.auth.optional_fields)
        except SandboxRefused as exc:
            raise HTTPException(403, str(exc)) from None
        # A reused reconciliation result was read with the old credential.
        from .recon_reuse import cache

        cache.forget(tenant_id)

    @router.get("/{tenant_id}/credentials")
    async def list_credentials(
        tenant_id: str, actor=Depends(admin_actor)
    ) -> dict[str, Any]:
        """Which connectors are configured. Names only — never values."""
        await _guard(actor, tenant_id)
        configured = await get_store().connectors_configured(tenant_id)
        return {"tenant_id": tenant_id, "configured": configured}

    @router.get("/{tenant_id}/usage")
    async def usage(
        tenant_id: str,
        days: int = Query(30, ge=1, le=92),
        granularity: str = Query("hour", pattern="^(hour|day)$"),
        actor=Depends(admin_actor),
    ) -> dict[str, Any]:
        """Where a tenant's requests went: the plan it is held to, the month
        so far, and the counters behind that total for the window.

        The plan and the month's total belong to the paying account, so a
        merchant sees the allowance it shares (the 402 it would get already
        says as much). The buckets are the target's own subtree only: a
        merchant never sees a sibling's traffic. Not metered: reading the
        meter must not move it.

        `days` is calendar days ending today, UTC, so a 7-day window is
        seven dates and a chart of seven columns, not 168 hours ending
        now. `granularity=day` sums each day's hours into one bucket per
        tenant and surface, which is all a chart needs and bounds the
        response for a long window over many merchants.
        """
        await _guard(actor, tenant_id)
        store = get_store()
        target = await store.get_tenant(tenant_id)
        if target is None:
            raise HTTPException(404, f"no such tenant: {tenant_id}")
        quota = await quota_for(target)
        today = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
        since = today - timedelta(days=days - 1)
        buckets = await store.usage_buckets(tenant_id, since)
        if granularity == "day":
            buckets = _by_day(buckets)
        return {
            "tenant_id": tenant_id,
            "plan": {
                "name": quota.plan,
                "limit": quota.limit,
                "used": quota.used,
                "remaining": quota.remaining,
                "unmetered": quota.unmetered,
                "month_start": month_start().isoformat(),
            },
            "window": {"since": since.isoformat(), "days": days, "granularity": granularity},
            "buckets": [
                {"tenant_id": tid, "hour": hour.isoformat(), "surface": surface,
                 "requests": n}
                for tid, hour, surface, n in buckets
            ],
        }

    @router.get("/{tenant_id}/access")
    async def access_log(
        tenant_id: str,
        days: int = Query(7, ge=1, le=90),
        limit: int = Query(200, ge=1, le=1000),
        actor=Depends(admin_actor),
    ) -> dict[str, Any]:
        """Every read of a tenant's data and its merchants', newest first,
        and the alerts those reads raised.

        Each entry says when, which API key (by the public prefix the
        dashboard shows) or "session" for the dashboard, the caller's
        address and network, the surface, and what was read: a route, or a
        hosted MCP tool and the reconciliation it ran. Never query text,
        parameters or results. Kept 90 days. Like the usage route, the
        target's own subtree only, and not metered: reading the log reads
        no rail.
        """
        await _guard(actor, tenant_id)
        store = get_store()
        since = datetime.now(UTC) - timedelta(days=days)
        entries = await store.access_entries(tenant_id, since, limit)
        alerts = await store.access_alerts(tenant_id, since)
        return {
            "tenant_id": tenant_id,
            "window": {"since": since.isoformat(), "days": days, "limit": limit},
            "entries": [{**e, "at": e["at"].isoformat()} for e in entries],
            "alerts": [{**a, "at": a["at"].isoformat()} for a in alerts],
        }

    @router.post("/{tenant_id}/connectors/{connector_name}/test")
    async def test_connector(
        tenant_id: str, connector_name: str, request: Request,
        actor=Depends(admin_actor),
    ) -> dict[str, Any]:
        """Prove the stored credentials work: one real list call, limit=1.

        Reads from the vault, not the request, so a pass also proves the
        write landed and the round trip opens. The result says whether
        rows came back and never carries a credential, even inside an
        upstream error message.
        """
        await _guard(actor, tenant_id)
        connector = _connector(connector_name, status=404)
        # After the guard: a tenant outside the subtree is a 404, never a 429.
        enforce(request, (TEST_IP, client_ip(request)), (TEST_TENANT, tenant_id))
        return await _probe(tenant_id, connector)

    # ── stored runs: reading a result is free ───────────────────────

    @router.get("/{tenant_id}/runs/latest")
    async def latest_runs(
        tenant_id: str,
        kind: str = Query("across", pattern="^(across|pair)$"),
        name: str = "rails",
        actor=Depends(admin_actor),
    ) -> dict[str, Any]:
        """The newest stored run per tenant, for the target and its direct
        children, with rows: what Overview and Findings read instead of
        running anything. Not metered."""
        await _guard(actor, tenant_id)
        store = get_store()
        if await store.get_tenant(tenant_id) is None:
            raise HTTPException(404, f"no such tenant: {tenant_id}")
        ids = [tenant_id] + [c.id for c in await store.children_of(tenant_id)]
        runs = await store.latest_runs(ids, kind, name)
        return {"data": {tid: run_dict(r, with_rows=True) for tid, r in runs.items()}}

    @router.get("/{tenant_id}/runs")
    async def list_runs(
        tenant_id: str,
        name: str | None = None,
        limit: int = Query(20, ge=1, le=50),
        actor=Depends(admin_actor),
    ) -> dict[str, Any]:
        """Run history, newest first, without rows. Not metered."""
        await _guard(actor, tenant_id)
        store = get_store()
        if await store.get_tenant(tenant_id) is None:
            raise HTTPException(404, f"no such tenant: {tenant_id}")
        out = []
        for r in await store.list_runs(tenant_id, name, limit):
            # A listing carries no rows; the one figure a list prices (what was
            # collected twice) needs the currency, read from the full record
            # only for runs that have such orders.
            if r.status == "ok" and (r.summary or {}).get("collected_twice"):
                full = await store.get_run(tenant_id, r.id)
                r = full or r
            out.append(run_dict(r, with_rows=False))
        return {"data": out}

    @router.get("/{tenant_id}/runs/{run_id}")
    async def get_run(tenant_id: str, run_id: str, actor=Depends(admin_actor)) -> dict[str, Any]:
        """One stored run with its rows. A run outside the subtree, like a
        tenant outside it, does not exist. Not metered."""
        await _guard(actor, tenant_id)
        rec = await get_store().get_run(tenant_id, run_id)
        if rec is None:
            raise HTTPException(404, f"no such run: {run_id}")
        return run_dict(rec, with_rows=True)

    @router.post("/{tenant_id}/reconciliations/across/{name}")
    async def reconcile_across_as(
        tenant_id: str,
        name: str,
        limit: int = Query(DEFAULT_ROWS, ge=1, le=MAX_ROWS),
        outcome: str = Query("all", pattern=f"^(all|{'|'.join(OUTCOMES)})$"),
        cursor: str | None = None,
        actor=Depends(admin_actor),
    ) -> dict[str, Any]:
        """Run an across-rails fold as a tenant in the caller's subtree.

        Same result and errors as `GET /v1/reconciliations/across/{name}`
        with that tenant's key. POST because it runs, and is metered.
        """
        target = await _run_as(actor, tenant_id)
        try:
            spec = get_across(name)
        except KeyError:
            raise HTTPException(404, f"unknown across-rails fold '{name}'") from None
        resolver = await vault_resolver(target)
        started = run_clock()
        try:
            result = await _mapped_scrubbed(run_across(spec, resolver), resolver)
        except HTTPException as exc:
            await record_run(target, spec, "dashboard", started, error=exc.detail, resolver=resolver)
            raise
        run_id = await record_run(target, spec, "dashboard", started, result=result)
        await meter(target, "dashboard:across")
        # The dashboard gets the trimmed rows: the same shape it reads back
        # from a stored run, and nothing a page does not render.
        rows = result.trimmed_rows(spec.ledger_currency)
        page = rest_page(paged(result.summary, rows, "outcome", outcome, limit, cursor))
        return {"run_id": run_id, "twice_currency": twice_currency(rows, result.summary), **page}

    @router.post("/{tenant_id}/reconciliations/{name}")
    async def reconcile_as(
        tenant_id: str,
        name: str,
        limit: int = Query(DEFAULT_ROWS, ge=1, le=MAX_ROWS),
        status: str = Query("all", pattern=f"^(all|{'|'.join(STATUSES)})$"),
        cursor: str | None = None,
        actor=Depends(admin_actor),
    ) -> dict[str, Any]:
        """Run a two-sided reconciliation as a tenant in the caller's
        subtree. Same result and errors as `GET /v1/reconciliations/{name}`."""
        target = await _run_as(actor, tenant_id)
        try:
            spec = get_reconciliation(name)
        except KeyError:
            raise HTTPException(404, f"unknown reconciliation '{name}'") from None
        resolver = await vault_resolver(target)
        started = run_clock()
        try:
            result = await _mapped_scrubbed(run(spec, resolver), resolver)
        except HTTPException as exc:
            await record_run(target, spec, "dashboard", started, error=exc.detail, resolver=resolver)
            raise
        run_id = await record_run(target, spec, "dashboard", started, result=result)
        await meter(target, "dashboard:reconcile")
        page = rest_page(paged(
            result.summary, result.trimmed_rows(*ref_paths(spec)), "status", status, limit, cursor,
        ))
        return {"run_id": run_id, **page}

    return router


def _by_day(buckets):
    """Hourly (tenant, hour, surface, n) rows summed per UTC day, the day
    carried as its first hour, in the same (tenant, time, surface) order."""
    out: dict[tuple[str, datetime, str], int] = {}
    for tid, hour, surface, n in buckets:
        day = hour.replace(hour=0, minute=0, second=0, microsecond=0)
        out[(tid, day, surface)] = out.get((tid, day, surface), 0) + n
    return [(tid, day, surface, n) for (tid, day, surface), n in sorted(out.items())]


async def _mapped_scrubbed(awaitable, resolver):
    """`mapped()`, and then the same redaction the connection test applies:
    a rail may quote the key it rejected, and the dashboard shows this
    detail to an operator who must never see a merchant's stored value."""
    try:
        return await mapped(awaitable)
    except HTTPException as exc:
        raise HTTPException(exc.status_code,
                            _scrub(str(exc.detail), _secrets_of(resolver))) from None


async def _run_as(actor, tenant_id: str):
    """The tenant a run acts as, after the subtree guard (404) and then
    the plan gate (402) — the guard first, so a foreign id never learns
    anything about another account's quota."""
    await _guard(actor, tenant_id)
    target = await get_store().get_tenant(tenant_id)
    if target is None:
        raise HTTPException(404, f"no such tenant: {tenant_id}")
    return await check_quota(target)


def _connector(name: str, status: int):
    try:
        return get_connector(name)
    except KeyError:
        known = ", ".join(sorted(c.name for c in all_connectors()))
        raise HTTPException(status, f"unknown connector; known: {known}") from None


async def _probe(tenant_id: str, connector) -> dict[str, Any]:
    out: dict[str, Any] = {"connector": connector.name}
    probe = connector.probe()
    if probe is None:
        return {**out, "status": "untestable",
                "detail": "every list operation needs an argument only you know, "
                          "so there is no blind read to test with"}
    resource, op, params = probe
    out["operation"] = f"{connector.name}.{resource.name}.{op.name}"

    fields = connector.auth.required_fields
    creds = await get_store().credentials_for(tenant_id, connector.name, connector.auth.stored_fields)
    missing = [f for f in fields if not creds.get(f)]
    if missing:
        return {**out, "status": "missing", "missing": missing,
                "detail": f"not stored yet: {', '.join(missing)}"}
    secrets = [v for v in creds.values() if v]
    try:
        ctx = connector.context(creds, tenant_id=tenant_id)
        try:
            result = await op.handler(ctx, params)
        finally:
            await ctx.client.aclose()
    except UpstreamError as exc:
        return {**out, "status": "failed", "upstream_status": exc.status,
                "detail": _scrub(str(exc), secrets)}
    except OkwanError as exc:
        return {**out, "status": "failed", "detail": _scrub(str(exc), secrets)}
    except Exception as exc:  # noqa: BLE001 — transport errors are a result here
        return {**out, "status": "failed",
                "detail": _scrub(f"{type(exc).__name__}: {exc}", secrets)}
    finally:
        del creds, secrets
    await meter_test(tenant_id, connector.name)
    rows = len(getattr(result, "items", None) or [])
    start, end = getattr(result, "span_start", None), getattr(result, "span_end", None)
    if start is not None and end is not None:
        # A windowed rail (PayPal reads 30 days by default) can be empty
        # because the window is, not because the account is. Say which.
        out["span"] = {"start": start.isoformat(), "end": end.isoformat()}
    if rows:
        detail = "real rows came back"
    elif "span" in out:
        detail = (f"the credentials work; no rows between {start:%Y-%m-%d} "
                  f"and {end:%Y-%m-%d}, the window this list reads by default")
    else:
        detail = "the credentials work, but this list returned no rows"
    return {**out, "status": "rows" if rows else "empty", "rows": rows, "detail": detail}


async def meter_test(tenant_id: str, connector: str) -> None:
    tenant = await get_store().get_tenant(tenant_id)
    if tenant is not None:
        await meter(tenant, f"test:{connector}")


