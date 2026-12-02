"""Resolve a ResourceRef to rows by driving the connector SDK.

Pages through the SDK's CursorPage envelope, which every connector
speaks regardless of how its upstream actually pages. Credentials are
resolved per connector by an injected resolver: the tenant's vault on
every hosted surface (REST, hosted MCP, SQL), environment variables for
the local stdio servers and CLI. No hosted path reads a credential from
a request.
"""
from __future__ import annotations

import os
from collections.abc import Callable
from typing import Any

from okwan_core import get as get_connector

from .coverage import Coverage
from .declaration import ResourceRef

Row = dict[str, Any]
CredentialResolver = Callable[[str, tuple[str, ...]], dict[str, str]]

PAGE_SIZE = 100


def env_credentials(connector_name: str, fields: tuple[str, ...]) -> dict[str, str]:
    """Default resolver: OKWAN_{CONNECTOR}_{FIELD} environment variables.

    Same convention the MCP generator uses, so secrets never travel
    through tool arguments or agent context.
    """
    prefix = f"OKWAN_{connector_name.upper()}_"
    return {f: os.environ.get(f"{prefix}{f.upper()}", "") for f in fields}


def _is_page(result: Any) -> bool:
    """CursorPage: pageable, carries a cursor."""
    return hasattr(result, "items") and hasattr(result, "next_cursor")


def _unwrap_container(result: Any) -> list[Row] | None:
    """Non-paged list containers: RowSet.rows, TableList.items, ...

    Returns None when the result is a single record rather than a
    collection, so the caller can append it directly.
    """
    for attr in ("rows", "items"):
        value = getattr(result, attr, None)
        if isinstance(value, list):
            return [
                v.model_dump(mode="json") if hasattr(v, "model_dump") else dict(v)
                for v in value
            ]
    return None


async def fetch_rows(
    ref: ResourceRef,
    resolver: CredentialResolver = env_credentials,
    max_records: int = 500,
    overrides: dict[str, Any] | None = None,
) -> list[Row]:
    rows, _ = await fetch_side(ref, resolver, max_records, overrides)
    return rows


async def fetch_side(
    ref: ResourceRef,
    resolver: CredentialResolver = env_credentials,
    max_records: int = 500,
    overrides: dict[str, Any] | None = None,
) -> tuple[list[Row], Coverage]:
    """Rows plus what was read to get them: the span the connector
    walked, and whether the cap cut the walk short.

    A sandbox's resolver (`sample`, okwan_vault.resolver_for) reads
    Shopify, PayPal and Stripe as a sample store's week and never calls
    them: a customer tries every check, table and tool on it without a
    key. Every other connector reads as it always does, a sandbox's
    uploaded files included, and finds no credential."""
    if getattr(resolver, "sample", False):
        from . import sample

        if ref.connector in sample.CONNECTORS:
            return sample.side(ref, max_records, overrides)
    connector = get_connector(ref.connector)
    op = connector.resources[ref.resource].operations[ref.operation]
    fields = op.input_model.model_fields

    ctx = connector.context(resolver(connector.name, connector.auth.stored_fields),
                            tenant_id=getattr(resolver, "tenant_id", None))
    rows: list[Row] = []
    cursor: str | None = None
    last_page: Any = None
    more = False
    try:
        while True:
            payload: dict[str, Any] = {**ref.params, **(overrides or {})}
            payload = {k: v for k, v in payload.items() if k in fields}
            if "limit" in fields:
                payload["limit"] = min(PAGE_SIZE, max_records - len(rows))
            if "cursor" in fields and cursor is not None:
                payload["cursor"] = cursor

            result = await op.handler(ctx, op.input_model.model_validate(payload))

            if not _is_page(result):
                container = _unwrap_container(result)
                if container is None:
                    rows.append(result.model_dump(mode="json"))
                else:
                    rows.extend(container)
                # A container cannot say whether upstream held more, so
                # reaching the cap is treated as having been cut by it.
                more = len(rows) >= max_records
                break

            last_page = result
            rows.extend(item.model_dump(mode="json") for item in result.items)
            cursor = result.next_cursor
            more = bool(cursor and result.has_more)
            if not more or len(rows) >= max_records:
                break
    finally:
        await ctx.client.aclose()

    truncated = len(rows) > max_records or (len(rows) >= max_records and more)
    coverage = Coverage(
        source=ref.qualified,
        records=min(len(rows), max_records),
        cap=max_records,
        truncated=truncated,
        span_start=getattr(last_page, "span_start", None),
        span_end=getattr(last_page, "span_end", None),
        horizon=getattr(last_page, "horizon", None),
    )
    return rows[:max_records], coverage
