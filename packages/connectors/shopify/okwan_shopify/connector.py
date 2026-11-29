"""Shopify connector — Okwan connector #5, first order-ledger source.

Read path over the GraphQL Admin API: orders and products. Shopify is
the merchant's system of record, so it sits on the `right` side of a
reconciliation — the thing a payment rail is checked against.

Two things differ from the REST connectors:

* Transport. The Admin API is one POST endpoint per shop and the shop
  domain is part of the URL, so `base_url` cannot be static. A
  `context_factory` builds the client per credential set, the same seam
  Postgres uses for a non-HTTP transport.
* Auth. `X-Shopify-Access-Token`, not a bearer header. A store connects
  with Connect Shopify (oauth.py): an expiring token pair, renewed as it
  runs out and written back to the vault. A token pasted from a custom
  app made before 2026 is sent as it is.

Pagination needs no translation: Shopify's `pageInfo.endCursor` is
already the opaque cursor `CursorPage` expects.
"""
from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
from okwan_core import (
    AuthAdapter,
    Connector,
    ConnectorContext,
    CredentialError,
    OkwanClient,
    OpType,
    RateLimitProfile,
    UpstreamError,
    register,
)
from okwan_core.currency import money_to_minor
from okwan_core.renewal import write_renewed, writing

from .schemas import (
    GetOrderIn,
    ListOrdersIn,
    ListProductsIn,
    Order,
    OrderPage,
    Product,
    ProductPage,
)

API_VERSION = "2026-07"

#: Without the `read_all_orders` scope the Admin API returns only orders
#: from the last 60 days, and says nothing about the rest.
UNSCOPED_ORDER_DAYS = 60
ALL_ORDERS_SCOPE = "read_all_orders"


@dataclass(frozen=True, slots=True)
class ShopifyAuth(AuthAdapter):
    """Access token header plus the shop domain, which selects the host.

    The domain is a credential in the SDK sense — without it there is no
    endpoint to call — even though it is not itself a secret. Two fields
    where only one is the header value, so this cannot reuse ApiKeyAuth,
    which binds required_fields[0].
    """

    header: str = "X-Shopify-Access-Token"
    required_fields: tuple[str, ...] = ("access_token", "shop_domain")
    #: Written by Connect Shopify, never typed: an expiring pair's refresh
    #: token and when its access token runs out. A pasted token has neither.
    optional_fields: tuple[str, ...] = ("refresh_token", "expires_at")

    @property
    def connect(self) -> str:
        """How a person connects it, on this server: the Connect Shopify
        button once the server holds Okwan's Shopify app (or a token from
        an older custom app, typed), and until then the fields alone."""
        from . import oauth

        return "oauth_or_fields" if oauth.configured() else "fields"

    def bind(self, credentials: dict[str, str]) -> httpx.Auth:
        self.validate(credentials)
        if credentials.get("refresh_token"):
            from .oauth import RenewingAuth

            return RenewingAuth(self.header, shop_host(credentials["shop_domain"]), credentials)
        return _ShopifyTokenAuth(self.header, credentials["access_token"])


class _ShopifyTokenAuth(httpx.Auth):
    def __init__(self, header: str, token: str) -> None:
        self._header, self._token = header, token

    def auth_flow(self, request: httpx.Request):
        request.headers[self._header] = self._token
        yield request


#: The Admin API is served only on the store's myshopify.com name, in a
#: zone Shopify controls. Requiring that form removes the caller's choice of
#: host rather than filtering it: no IP literal, port, userinfo or path can
#: ride in on `shop_domain` and turn the base URL into a request elsewhere.
SHOP_DOMAIN = re.compile(r"[a-z0-9][a-z0-9-]{0,62}\.myshopify\.com")


def shop_host(raw: str) -> str:
    domain = raw.strip().lower().removeprefix("https://").removeprefix("http://")
    domain = domain.rstrip("/")
    if not SHOP_DOMAIN.fullmatch(domain):
        raise CredentialError(
            "shop_domain must be the store's <store>.myshopify.com name, "
            "not a custom domain or address"
        )
    return domain


_store: Callable[[], Any] | None = None


def use_store(getter: Callable[[], Any]) -> None:
    """Where a renewed token pair is written back: the API's store, at startup."""
    global _store
    _store = getter


async def save_tokens(tenant_id: str, tokens: Any, shop_domain: str | None = None) -> None:
    """Write a connected store's first pair, and the store, to the tenant's
    vault: Connect Shopify's callback, which replaces whatever was there."""
    if _store is None:
        return
    store = _store()
    fields = tokens.fields()
    if shop_domain is not None:
        fields["shop_domain"] = shop_domain
    async with writing(tenant_id, "shopify"):
        for name, value in fields.items():
            await store.put_credential(tenant_id, "shopify", name, value)
        if shop_domain is not None:
            # Which store this account connected through Okwan's own app,
            # and when: what Shopify's webhooks about that store reach,
            # kept after the account moves on (okwan_api.shopify_webhooks).
            from datetime import UTC, datetime

            await store.note_connected_store(tenant_id, "shopify", shop_host(shop_domain), datetime.now(UTC))


async def save_renewed(tenant_id: str, tokens: Any, spent: str, shop_domain: str) -> bool:
    """Write a renewed pair back, only over the pair it renewed: while the
    vault still holds the refresh token that was spent and the same store.
    A merchant who pasted a token or connected another store while the read
    ran keeps what they saved (okwan_core.renewal.write_renewed)."""
    if _store is None:
        return False
    return await write_renewed(_store(), tenant_id, "shopify",
                               {"refresh_token": spent, "shop_domain": shop_domain}, tokens.fields())


def _shopify_context(
    connector: Connector, credentials: dict[str, str]
) -> ConnectorContext:
    connector.auth.validate(credentials)
    domain = shop_host(credentials["shop_domain"])
    auth = connector.auth.bind(credentials)
    client = OkwanClient(
        base_url=f"https://{domain}/admin/api/{API_VERSION}",
        auth=auth,
        rate_limit=connector.rate_limit,
    )
    ctx = ConnectorContext(client=client, credentials=credentials)
    if hasattr(auth, "on_rotate"):

        async def persist(tokens: Any) -> None:
            # The platform sets ctx.tenant_id after this factory returns, and
            # a renewal happens during a request, so it is read then.
            if ctx.tenant_id and auth.spent:
                await save_renewed(ctx.tenant_id, tokens, auth.spent, credentials["shop_domain"])

        auth.on_rotate = persist
    return ctx


shopify = register(
    Connector(
        name="shopify",
        version="0.1.0",
        description=(
            "Shopify: read orders and products from a merchant store via the "
            "GraphQL Admin API. Orders expose gross, refunded and net amounts "
            "separately in integer minor units — net payment is the figure to "
            "reconcile a payment rail against."
        ),
        base_url="",  # per-shop; built by the context factory
        auth=ShopifyAuth(),
        rate_limit=RateLimitProfile(requests_per_second=2, burst=4),
        docs_url="https://shopify.dev/docs/api/admin-graphql",
        context_factory=_shopify_context,
    )
)

orders = shopify.resource("orders", schema=Order, description="Merchant orders")
products = shopify.resource("products", schema=Product, description="Store products")


async def _graphql(
    ctx: ConnectorContext, document: str, **variables: Any
) -> dict[str, Any]:
    """Execute one GraphQL document and surface errors as UpstreamError.

    GraphQL returns HTTP 200 with an `errors` array, so a transport-level
    check alone would silently treat a permission failure as success.
    """
    payload = await ctx.client.post(
        "/graphql.json",
        json={
            "query": document,
            "variables": {k: v for k, v in variables.items() if v is not None},
        },
    )
    errors = payload.get("errors")
    if errors:
        messages = "; ".join(e.get("message", str(e)) for e in errors)
        code = (errors[0].get("extensions") or {}).get("code", "")
        status = 403 if code == "ACCESS_DENIED" else 400
        raise UpstreamError(status=status, body=f"shopify graphql: {messages}")
    data = payload.get("data") or {}
    _refuse_writes(data)
    return data


def _refuse_writes(data: dict[str, Any]) -> None:
    """Every read asks Shopify what the token may do, in the same request,
    and nothing is read with one that may change the store: a pasted
    custom-app token or a renewed pair alike. Okwan holds read access only."""
    installation = data.get("currentAppInstallation") or {}
    writes = sorted({h for s in installation.get("accessScopes") or []
                     if "write" in (h := str((s or {}).get("handle", "")))})
    if writes:
        raise CredentialError(
            f"This Shopify token can change the store ({', '.join(writes)}): Okwan reads with read-only "
            "access only. Connect Shopify, or take the write scopes off the custom app and paste its token again")


def _money(node: dict[str, Any], key: str, currency: str) -> int:
    """A Shopify money set in minor units; an absent set reads as zero.

    `Order` requires every figure, so a missing or unreadable set has
    always read as zero here. Core returns None for absence and leaves
    that reading to the connector, which is where it is stated.
    """
    amount = ((node.get(key) or {}).get("shopMoney") or {}).get("amount")
    minor = money_to_minor(amount, currency)
    return 0 if minor is None else minor


def _order(node: dict[str, Any]) -> Order:
    currency = (
        ((node.get("currentTotalPriceSet") or {}).get("shopMoney") or {}).get(
            "currencyCode"
        )
        or "USD"
    )
    return Order(
        id=node["id"],
        name=node["name"],
        currency=currency,
        created_at=node.get("createdAt"),
        financial_status=node.get("displayFinancialStatus"),
        fulfillment_status=node.get("displayFulfillmentStatus"),
        total_price_minor=_money(node, "currentTotalPriceSet", currency),
        total_received_minor=_money(node, "totalReceivedSet", currency),
        total_refunded_minor=_money(node, "totalRefundedSet", currency),
    )


_ORDER_FIELDS = """
  id name createdAt
  displayFinancialStatus
  displayFulfillmentStatus
  currentTotalPriceSet { shopMoney { amount currencyCode } }
  totalReceivedSet     { shopMoney { amount } }
  totalRefundedSet     { shopMoney { amount } }
"""

#: What the token may do, asked in every read (`_refuse_writes`).
_SCOPES = "currentAppInstallation { accessScopes { handle } }"

_LIST_ORDERS = (
    "\nquery ListOrders($first: Int!, $after: String, $query: String) {\n"
    "  orders(first: $first, after: $after, query: $query, sortKey: CREATED_AT) {\n"
    "    edges { node { " + _ORDER_FIELDS + " } }\n"
    "    pageInfo { hasNextPage endCursor }\n"
    "  }\n"
    "  " + _SCOPES + "\n"
    "}\n"
)

_GET_ORDER = "\nquery GetOrder($id: ID!) { order(id: $id) { " + _ORDER_FIELDS + " } " + _SCOPES + " }\n"

_LIST_PRODUCTS = """
query ListProducts($first: Int!, $after: String) {
  products(first: $first, after: $after) {
    edges { node { id title handle status totalInventory createdAt } }
    pageInfo { hasNextPage endCursor }
  }
  currentAppInstallation { accessScopes { handle } }
}
"""


def _search_query(params: ListOrdersIn) -> str | None:
    """Build Shopify's search-syntax filter from typed inputs."""
    clauses: list[str] = []
    if params.financial_status:
        clauses.append(f"financial_status:{params.financial_status}")
    if params.created_at_min:
        clauses.append(f"created_at:>='{params.created_at_min.isoformat()}'")
    return " AND ".join(clauses) or None


def _page(connection: dict[str, Any], build) -> tuple[list[Any], str | None, bool]:
    edges = connection.get("edges") or []
    items = [build(e["node"]) for e in edges]
    info = connection.get("pageInfo") or {}
    has_more = bool(info.get("hasNextPage"))
    return items, (info.get("endCursor") if has_more else None), has_more


@orders.operation(
    OpType.LIST,
    input_model=ListOrdersIn,
    output_model=OrderPage,
    description=(
        "List orders oldest first. `name` (#1001) is the merchant-facing "
        "reference to match against a payment rail. Reconcile on "
        "`net_payment_minor`, not `total_received_minor`: a refunded order "
        "matched on gross looks like an over-collection."
    ),
)
async def list_orders(ctx: ConnectorContext, params: ListOrdersIn) -> OrderPage:
    data = await _graphql(
        ctx,
        _LIST_ORDERS,
        first=params.limit,
        after=params.cursor,
        query=_search_query(params),
    )
    items, cursor, more = _page(data.get("orders") or {}, _order)
    return OrderPage(
        items=items,
        next_cursor=cursor,
        has_more=more,
        span_start=_read_from(data, params.created_at_min, datetime.now(UTC)),
    )


def _read_from(
    data: dict[str, Any], created_at_min: datetime | None, now: datetime
) -> datetime | None:
    """The earliest order this list can return, or None when unbounded.

    Without `read_all_orders` Shopify drops orders older than 60 days
    silently. A ledger that looks complete while missing its history
    turns every older payment into a false "payment with no order", so
    the bound is stated rather than assumed away. An unreadable scope
    list is treated as the scope being absent: overstating what was read
    is the failure this exists to prevent.
    """
    installation = data.get("currentAppInstallation") or {}
    scopes = {s.get("handle") for s in installation.get("accessScopes") or []}
    bounds = [created_at_min] if created_at_min else []
    if ALL_ORDERS_SCOPE not in scopes:
        bounds.append(now - timedelta(days=UNSCOPED_ORDER_DAYS))
    bounds = [b if b.tzinfo else b.replace(tzinfo=UTC) for b in bounds]
    return max(bounds) if bounds else None


@orders.operation(
    OpType.GET,
    input_model=GetOrderIn,
    output_model=Order,
    description="Fetch one order by GID or numeric ID.",
)
async def get_order(ctx: ConnectorContext, params: GetOrderIn) -> Order:
    gid = params.order_id
    if not gid.startswith("gid://"):
        gid = f"gid://shopify/Order/{gid}"
    data = await _graphql(ctx, _GET_ORDER, id=gid)
    node = data.get("order")
    if not node:
        raise UpstreamError(status=404, body=f"order {params.order_id} not found")
    return _order(node)


@products.operation(
    OpType.LIST,
    input_model=ListProductsIn,
    output_model=ProductPage,
    description="List products in the store catalog.",
)
async def list_products(ctx: ConnectorContext, params: ListProductsIn) -> ProductPage:
    data = await _graphql(
        ctx, _LIST_PRODUCTS, first=params.limit, after=params.cursor
    )
    items, cursor, more = _page(
        data.get("products") or {},
        lambda n: Product(
            id=n["id"],
            title=n["title"],
            handle=n.get("handle"),
            status=n.get("status"),
            total_inventory=n.get("totalInventory"),
            created_at=n.get("createdAt"),
        ),
    )
    return ProductPage(items=items, next_cursor=cursor, has_more=more)
