"""Okwan API gateway — REST interface auto-generated from connectors.

Route shape: POST /v1/{connector}/{resource}/{operation}

Callers authenticate with an Okwan API key. Upstream credentials are
read from the vault server-side and never appear in a request: an ISV
supplies them once at onboarding rather than transmitting a live secret
key on every call. No connector may register a bespoke route —
everything flows from the SDK definition.
"""
from __future__ import annotations

import asyncio
import gc
import inspect
import os
from contextlib import asynccontextmanager
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel

import okwan_avalara.connector  # noqa: F401  (registers the connector)
import okwan_clover.connector  # noqa: F401  (registers the connector)
import okwan_gusto.connector  # registers the connector; handed the store below
import okwan_paystack.connector  # noqa: F401  (registers the connector)
import okwan_paypal.connector  # noqa: F401  (registers the connector)
import okwan_postgres.connector  # noqa: F401  (registers the connector)
import okwan_shopify.connector  # registers the connector; handed the store below
import okwan_square.connector  # noqa: F401  (registers the connector)
import okwan_stripe.connector  # noqa: F401  (registers the connector)
import okwan_whatsapp.connector  # noqa: F401  (registers the connector)
import okwan_files.connector  # registers the connector; handed the store below
from okwan_core import (
    CredentialError,
    OkwanError,
    UpstreamError,
    all_connectors,
)
from okwan_core import versions as _versions
from okwan_core.connector import Connector, Operation, Resource
import okwan_recon.declarations  # noqa: F401  (registers reconciliations)
import okwan_query.declarations  # noqa: F401  (registers declared tables)
from okwan_api.admin import build_router as build_admin_router
from okwan_api.billing import build_router as build_billing_router
from okwan_api.exceptions import build_router as build_exceptions_router
from okwan_api.imports import build_router as build_imports_router
from okwan_api.connect import build_router as build_connect_router
from okwan_api.shopify_webhooks import build_router as build_shopify_webhooks_router
from okwan_api.imports import sweeper as imports_sweeper
from okwan_api.access import sweeper as access_sweeper
from okwan_api.notify import build_router as build_notify_router
from okwan_api.open_items import build_router as build_open_items_router
from okwan_api.schedule import sweeper as schedule_sweeper
from okwan_api.billing import sweeper as billing_sweeper
from okwan_api.disputes import sweeper as disputes_sweeper
from okwan_api.sandbox import build_router as build_sandbox_router
from okwan_api.sandbox import sweeper as sandbox_sweeper
from okwan_api.webhooks import build_router as build_webhooks_router
from okwan_api.webhooks import document as document_webhooks
from okwan_api.webhooks import sweeper as webhooks_sweeper
from okwan_api.auth import get_store as _get_store
from okwan_api.sample import build_router as build_sample_router
from okwan_api.signup import build_router as build_signup_router
from okwan_api.ops import build_router as build_ops_router
from okwan_api.suggestions import build_router as build_suggestions_router
from okwan_api.support import build_router as build_support_router
from okwan_api.auth import (
    check_quota, close_store, key_version, load_credentials, meter, open_store,
)
from okwan_query.catalog import tables_for
from okwan_query.mcp_http import build_server as build_mcp_server
from okwan_query.rest import build_router as build_query_router
from okwan_recon.emitters.rest import build_router

def _transport_security():
    """DNS-rebinding protection for the MCP endpoint.

    There is no wildcard host value, so the boolean is the off switch.
    Disabled when no hosts are named: behind Render the Host header is
    terminated by the platform proxy before uvicorn sees it, and the
    check would reject every request while guarding nothing. Set
    OKWAN_ALLOWED_HOSTS once a domain is registered.
    """
    from mcp.server.transport_security import TransportSecuritySettings

    hosts = [
        h.strip()
        for h in os.environ.get("OKWAN_ALLOWED_HOSTS", "").split(",")
        if h.strip()
    ]
    if not hosts:
        return TransportSecuritySettings(enable_dns_rebinding_protection=False)
    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=hosts,
        allowed_origins=[f"https://{h}" for h in hosts],
    )


_mcp = build_mcp_server()


@asynccontextmanager
async def lifespan(_: FastAPI):
    """Open the vault, then run the MCP session manager.

    Mounting an ASGI app does not run its lifespan, so the streamable
    HTTP transport's task group has to be entered here or every MCP
    request fails before reaching a handler. The hourly sweeps run
    alongside, for the life of the process: expired imports, the access
    log's volume check and retention, and the daily check of every
    connected merchant (schedule.py).
    """
    await open_store()
    # Everything made while starting (the app, its routes, the connectors'
    # declarations, the drivers) lives as long as the process. Frozen, a full
    # collection no longer walks it: on Python 3.12 one took 130-140 ms and
    # held every request while it ran (tests/test_daily_mail_attacks.py).
    gc.collect()
    gc.freeze()
    sweeps = [asyncio.create_task(imports_sweeper()), asyncio.create_task(access_sweeper()),
              asyncio.create_task(schedule_sweeper()), asyncio.create_task(billing_sweeper()),
              asyncio.create_task(disputes_sweeper()), asyncio.create_task(webhooks_sweeper()),
              asyncio.create_task(sandbox_sweeper())]
    try:
        async with _mcp.session_manager.run():
            yield
    finally:
        for sweep in sweeps:
            sweep.cancel()
        await close_store()


app = FastAPI(
    title="Okwan API",
    # The document describes the newest version (okwan_core.versions).
    version=_versions.current(),
    description="The data connectivity layer built for AI agents.",
    lifespan=lifespan,
    # The reference at /docs is Okwan's own page (okwan_api/docs.py).
    docs_url=None,
    redoc_url=None,
)


class ConnectorInfo(BaseModel):
    name: str
    version: str
    description: str
    resources: dict[str, list[str]]
    #: What the vault needs for this connector, from its auth adapter.
    credential_fields: list[str]
    #: The list call a credential test runs, or None when none can run blind.
    probe: str | None
    #: The SQL tables this connector generates (connector.resource), the
    #: same set the query layer serves and the hosted MCP describes.
    sql_tables: list[str]
    #: How a person connects it: "fields" typed into the dashboard,
    #: "oauth", a Connect button that sends them to the system to approve,
    #: or "oauth_or_fields", either (Shopify: Connect Shopify, or a token
    #: from a custom app made before 2026, typed).
    connect: str = "fields"
    #: Operations that are not read-only ("messages.send_text"). A
    #: reconciliation may not be declared over one; connector REST mounts
    #: them like any other, so a catalog must say which they are.
    writes: list[str]


def _probe_name(c: Connector) -> str | None:
    probe = c.probe()
    return None if probe is None else f"{c.name}.{probe[0].name}.{probe[1].name}"


@app.get("/v1/connectors", response_model=list[ConnectorInfo], tags=["catalog"],
         dependencies=[Depends(key_version)])
async def list_connectors() -> list[ConnectorInfo]:
    return [
        ConnectorInfo(
            name=c.name,
            version=c.version,
            description=c.description,
            resources={r.name: sorted(r.operations) for r in c.resources.values()},
            credential_fields=list(c.auth.required_fields),
            probe=_probe_name(c),
            sql_tables=[f"{t.connector}.{t.resource}" for t in tables_for(c)],
            writes=[f"{r.name}.{op.name}" for r, op in c.iter_operations() if not op.is_read_only],
            connect=getattr(c.auth, "connect", "fields"),
        )
        for c in all_connectors()
    ]


async def _credentials(connector: Connector, tenant) -> dict[str, str]:
    """Vault lookup for the authenticated tenant. Never from the request."""
    return await load_credentials(
        tenant, connector.name, connector.auth.stored_fields
    )


def _mount(connector: Connector, resource: Resource, op: Operation) -> None:
    path = f"/v1/{connector.name}/{resource.name}/{op.name}"

    async def endpoint(body: BaseModel, tenant=Depends(check_quota)) -> Any:
        credentials = await _credentials(connector, tenant)
        try:
            connector.auth.validate(credentials)
            ctx = connector.context(credentials, tenant_id=tenant.id)
            try:
                result = await op.handler(ctx, body)
            finally:
                await ctx.client.aclose()
            await meter(tenant, f"rest:{connector.name}")
            return result
        except CredentialError as exc:
            raise HTTPException(status_code=401, detail=str(exc)) from exc
        except UpstreamError as exc:
            raise HTTPException(status_code=exc.status, detail=exc.body) from exc
        except OkwanError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    # FastAPI introspects the signature; give it the real input model.
    endpoint.__signature__ = inspect.Signature(  # type: ignore[attr-defined]
        [
            inspect.Parameter(
                "body",
                inspect.Parameter.POSITIONAL_OR_KEYWORD,
                annotation=op.input_model,
            ),
            inspect.Parameter(
                "tenant",
                inspect.Parameter.POSITIONAL_OR_KEYWORD,
                default=Depends(check_quota),
            ),
        ]
    )
    endpoint.__name__ = f"{connector.name}_{resource.name}_{op.name}"

    app.post(
        path,
        response_model=op.output_model,
        summary=op.description,
        tags=[connector.name],
        operation_id=endpoint.__name__,
    )(endpoint)


for _connector in all_connectors():
    for _resource, _op in _connector.iter_operations():
        _mount(_connector, _resource, _op)

# Imported files are read from the same store the vault uses.
okwan_files.connector.use_store(_get_store)
okwan_gusto.connector.use_store(_get_store)
okwan_shopify.connector.use_store(_get_store)


# Reconciliations span connectors, so they mount as one router rather
# than per-connector routes. Registrations must be imported first.
app.include_router(build_router())
app.include_router(build_query_router())
app.include_router(build_admin_router())
app.include_router(build_exceptions_router())
app.include_router(build_open_items_router())
app.include_router(build_suggestions_router())
app.include_router(build_signup_router())
app.include_router(build_support_router())
app.include_router(build_ops_router())
app.include_router(build_billing_router())
app.include_router(build_imports_router())
app.include_router(build_connect_router())
app.include_router(build_shopify_webhooks_router())
app.include_router(build_sample_router())
app.include_router(build_notify_router())
app.include_router(build_webhooks_router())
app.include_router(build_sandbox_router())
document_webhooks(app)


@app.exception_handler(RequestValidationError)
async def _validation_error(_: Request, exc: RequestValidationError) -> JSONResponse:
    """422 without echoing the input.

    FastAPI's default puts each failing value back in the response, and on
    the credential, signup and sign-in routes that value is a secret or a
    password. Location and reason are enough to fix a request.
    """
    errors = [
        {k: v for k, v in e.items() if k in ("loc", "msg", "type")}
        for e in exc.errors()
    ]
    return JSONResponse(status_code=422, content={"detail": errors})

# Hosted MCP. Mounted rather than run as a separate service so agents
# authenticate through the same vault the REST routes use — one tenant
# model, not two.
app.mount(
    "/mcp",
    _mcp.streamable_http_app(
        streamable_http_path="/",
        transport_security=_transport_security(),
    ),
)


@app.get("/healthz", tags=["system"])
async def healthz() -> dict[str, Any]:
    """Liveness plus vault reachability.

    Returns 503 when the credential store cannot be reached, so an
    instance that cannot serve any authenticated request is replaced
    rather than left answering 401 to everything.
    """
    from okwan_api.auth import get_store

    store = get_store()
    vault = "memory"
    pool = getattr(store, "_pool", None)
    if pool is not None:
        try:
            await pool.fetchval("SELECT 1")
            vault = "postgres"
        except Exception as exc:
            raise HTTPException(503, f"vault unreachable: {exc}") from exc

    return {
        "status": "ok",
        "vault": vault,
        "connectors": len(all_connectors()),
    }


# Last, so the document it builds sees every route above.
from okwan_api.docs import install as _install_docs

_install_docs(app)

# Inside the edge: every /v1/ answer says which API version answered, and a
# header naming no version is refused before a route runs.
from okwan_api.versions import Versions

app.add_middleware(Versions)

# Outermost: the size cap and protective headers cover every route and
# the MCP mount, and an oversized body is refused before anything parses it.
from okwan_api.edge import Edge

app.add_middleware(Edge)
