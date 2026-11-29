"""What Shopify tells Okwan about a store: its privacy requests, and that
the store removed Okwan's app.

Shopify sends every app with access to a store's orders three privacy
webhooks, and an app may not be offered to stores it does not own without
answering them; Okwan also takes `app/uninstalled`. All four come to one
address, signed: `X-Shopify-Hmac-Sha256` is the base64 HMAC-SHA256 of the
raw body with the app's client secret (okwan_shopify.oauth.verify_webhook).
Anything else is refused with 401, as Shopify's review expects.

Shopify signs the body and nothing else, so the topic and store headers are
not trusted alone: the store is read from the signed body, and the topic
must agree with the body's shape (a customer's data request does not read
as a store's redaction because its header says so).

What each does, for every Okwan account connected to that store:

* `app/uninstalled`: the store's tokens are deleted, since Shopify has
  revoked them. Its name stays, so the store's later redaction still finds
  the account; the connection reads as not connected.
* `shop/redact` (48 hours after the store removed the app): the store's
  connection and everything Okwan made from its data are deleted: the
  stored results of every check that reads Shopify, the decisions and
  suggestions on their items, and the events made from them.
* `customers/redact`: Okwan keeps no customer (a stored result names an
  order by its number, with its dates and amounts, never a customer's
  name, email, phone, address or id), but it cannot tell which stored
  results hold the listed orders without asking the store, since results
  keep order numbers and Shopify sends its own ids. So everything Okwan
  made from the store's data is deleted, as for `shop/redact`, and the
  connection is kept: the next check reads the store again, after Shopify
  has redacted the customer.
* `customers/data_request`: Okwan holds no customer details to send, but
  the request is the store's to have answered within 30 days, so a ticket
  goes to Okwan's support inbox (and its mail) with the store, the
  request's id and the orders it names. The customer's email and phone in
  the request are never kept.

A webhook is answered only once the work is done: a failure answers 500,
and Shopify sends it again. One Shopify sends twice (it can) is done twice,
which changes nothing; one this process has already handled is not raised
as a second ticket.
"""
from __future__ import annotations

import json
import logging
import time
import uuid
from datetime import UTC, datetime
from typing import Any

from cryptography.exceptions import InvalidTag
from fastapi import APIRouter, HTTPException, Request
from okwan_core.errors import CredentialError
from okwan_core.renewal import writing
from okwan_shopify import oauth as shopify_oauth
from okwan_shopify.connector import shop_host

from .auth import get_store
from .runs import checks_reading

logger = logging.getLogger(__name__)

TOPICS = ("app/uninstalled", "shop/redact", "customers/redact", "customers/data_request")
#: The fields a Connect Shopify pair or a pasted token holds, but the store's name.
TOKEN_FIELDS = ("access_token", "refresh_token", "expires_at")

#: Webhook ids this process has handled, and when: a delivery Shopify sends
#: again is not a second ticket. Bounded; a restart forgets them.
_handled: dict[str, float] = {}
_HANDLED_FOR = 2 * 86400
_MAX_HANDLED = 10_000


def _store_named(topic: str, body: dict[str, Any]) -> str | None:
    """The store a signed body is about, when its shape is the topic's:
    a privacy request names `shop_domain`, and one about a customer carries
    the customer and the orders; `app/uninstalled` is the store itself."""
    if topic == "app/uninstalled":
        named = body.get("myshopify_domain")
        if "shop_domain" in body or "customer" in body:
            return None
    else:
        named = body.get("shop_domain")
        about_customer = isinstance(body.get("customer"), dict)
        if topic == "shop/redact" and (about_customer or "orders_to_redact" in body or "data_request" in body):
            return None
        if topic == "customers/redact" and not (about_customer and isinstance(body.get("orders_to_redact"), list)):
            return None
        if topic == "customers/data_request" and not (
                about_customer and isinstance(body.get("orders_requested"), list)
                and isinstance(body.get("data_request"), dict)):
            return None
    if not isinstance(named, str):
        return None
    try:
        return shop_host(named)
    except CredentialError:
        return None


async def connected_to(shop: str) -> list[Any]:
    """Every live account and merchant whose Shopify connection names this
    store. The store's name is held encrypted with the connection, so each
    tenant holding one is read; a sandbox holds none.

    A connection that cannot be opened (sealed under a key this server does
    not hold) is logged for a person to handle and passed over, so one such
    connection does not stop every store's webhook; anything else (the
    database unreachable) fails the webhook, which Shopify then sends again."""
    store = get_store()
    found = []
    for tenant in await store.list_tenants():
        if tenant.sandbox or "shop_domain" not in (await store.connectors_configured(tenant.id)).get("shopify", []):
            continue
        try:
            named = (await store.credentials_for(tenant.id, "shopify", ("shop_domain",))).get("shop_domain", "")
        except (InvalidTag, ValueError):
            logger.error("Shopify webhook for %s: %s's Shopify connection cannot be opened with this server's key; "
                         "check by hand whether it is that store's", shop, tenant.id)
            continue
        try:
            if named and shop_host(named) == shop:
                found.append(tenant)
        except CredentialError:
            continue
    return found


async def _forget_results(tenant_id: str) -> int:
    """Everything Okwan made from the store's data for one tenant."""
    from .recon_reuse import cache

    gone = await get_store().forget_checks(tenant_id, checks_reading("shopify"))
    cache.forget(tenant_id)
    return gone


async def _forget_connection(tenant_id: str, fields: tuple[str, ...] | None) -> None:
    from .recon_reuse import cache

    async with writing(tenant_id, "shopify"):
        await get_store().forget_credentials(tenant_id, "shopify", fields)
    cache.forget(tenant_id)


async def _ticket(tenant, shop: str, body: dict[str, Any]) -> None:
    """A data request, for a person at Okwan to answer the store: the store,
    the request's id and the orders it names; never the customer's email or
    phone, which Okwan does not keep."""
    from .support import Escalation, _notify

    request_id = str((body.get("data_request") or {}).get("id", ""))[:40]
    orders = [str(o)[:30] for o in body.get("orders_requested") or []][:100]
    listed = ", ".join(orders) if orders else "none named"
    ticket_id = f"tkt_{uuid.uuid4().hex[:16]}"
    store = get_store()
    issue = f"Shopify data request {request_id} from {shop}: answer the store within 30 days"
    findings = (f"Shopify asked, for a customer of {shop}, what Okwan holds about them. Orders named: {listed}. "
                "Okwan keeps no customer: for an order it keeps its number, dates and amounts in stored check "
                "results, never the customer's name, email, phone, address or id.")
    draft = (f"Shopify passed on a request, from a customer of {shop}, for the data Okwan holds about them "
             f"(request {request_id}). Okwan holds no details of that customer: for the orders named it keeps "
             "only their order number, dates and amounts in reconciliation results, and nothing that identifies "
             "the customer. There is nothing to send them from Okwan.")
    e = Escalation(
        ticket_id=ticket_id, severity="sev3", category="other", tenant_id=tenant.id, account=tenant.name,
        contact=await store.account_email(tenant.id), conversation_id=None, customer=[], at=datetime.now(UTC),
        issue=issue, findings=findings, likely_cause="A privacy request a store's customer made through Shopify.",
        resolution="Confirm to the account that Okwan holds no customer details, within 30 days of the request.",
        draft_reply=draft)
    notified = await _notify(e)
    await store.add_ticket(tenant.id, conversation_id=None, severity="sev3", category="other", summary=issue,
                           notified=notified, ticket_id=ticket_id,
                           brief={"findings": findings, "likely_cause": e.likely_cause,
                                  "resolution": e.resolution, "draft_reply": draft})


async def handle(topic: str, shop: str, body: dict[str, Any]) -> int:
    """Do what a topic asks for every tenant connected to the store; how
    many tenants that was."""
    tenants = await connected_to(shop)
    for tenant in tenants:
        if topic == "app/uninstalled":
            await _forget_connection(tenant.id, TOKEN_FIELDS)
        elif topic == "shop/redact":
            await _forget_results(tenant.id)
            await _forget_connection(tenant.id, None)
        elif topic == "customers/redact":
            await _forget_results(tenant.id)
        elif topic == "customers/data_request":
            await _ticket(tenant, shop, body)
    return len(tenants)


def _seen(webhook_id: str) -> bool:
    now = time.monotonic()
    when = _handled.get(webhook_id)
    return when is not None and now - when < _HANDLED_FOR


def _remember(webhook_id: str) -> None:
    now = time.monotonic()
    if len(_handled) >= _MAX_HANDLED:
        for key in [k for k, v in _handled.items() if now - v >= _HANDLED_FOR] or list(_handled)[: _MAX_HANDLED // 2]:
            _handled.pop(key, None)
    _handled[webhook_id] = now


def build_router() -> APIRouter:
    # Shopify's, not a customer's: out of the API reference, as Stripe's is.
    router = APIRouter(prefix="/v1/connectors/shopify", include_in_schema=False)

    @router.post("/webhooks")
    async def webhooks(request: Request) -> dict[str, Any]:
        body = await request.body()
        if not shopify_oauth.verify_webhook(body, request.headers.get("x-shopify-hmac-sha256", "")):
            raise HTTPException(401, "signature check failed")
        topic = request.headers.get("x-shopify-topic", "").strip().lower()
        webhook_id = request.headers.get("x-shopify-webhook-id", "").strip()[:100]
        try:
            payload = json.loads(body)
        except (ValueError, RecursionError):
            payload = None
        # Signed by Shopify, and not one this reads (another topic, or a body
        # not of its topic's shape): acknowledged, never an error, which
        # Shopify would send again for two days.
        if topic not in TOPICS or not isinstance(payload, dict):
            return {"received": True}
        shop = _store_named(topic, payload)
        if shop is None:
            logger.warning("Shopify %s webhook %s: the body is not of its topic's shape; ignored", topic,
                           webhook_id or "(no id)")
            return {"received": True}
        if topic == "customers/data_request" and webhook_id and _seen(webhook_id):
            return {"received": True}
        try:
            count = await handle(topic, shop, payload)
        except Exception:
            # Shopify sends it again; the log says which, never the body.
            logger.exception("Shopify %s webhook %s for %s failed", topic, webhook_id or "(no id)", shop)
            raise HTTPException(500, "not handled; send again") from None
        if webhook_id:
            _remember(webhook_id)
        logger.info("Shopify %s for %s: %d connected account(s)", topic, shop, count)
        return {"received": True}

    return router
