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

The accounts a store's webhook concerns are the ones that connected it
through Okwan's own app (Connect Shopify), recorded when they did
(`connected_stores`), and kept after an account moves to another store,
since results read from the old one remain. A store's name typed with a
token from the store's own custom app is not Okwan's app: Shopify's
webhooks for Okwan's app neither find nor touch it.

What each does, for every account that connected that store:

* `app/uninstalled`: the store's tokens are deleted, since Shopify has
  revoked them, where the account still holds Okwan's own pair for that
  store, and not when that pair was connected after the uninstall (one
  Shopify sends again after the store installed the app again). Its name
  stays; the connection reads as not connected.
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
  the request is the store's to have answered within 30 days, so one ticket
  for the request goes to Okwan's support inbox (and its mail, at most five
  a day for a store) with the store, the request's id, the orders it names
  and the accounts it concerns. The customer's email and phone are never
  kept.

A redaction first stamps each account's record of the store, then
deletes: a check that started reading before the stamp is not kept when it
finishes, nor its result reused (okwan_api.runs, recon_reuse).

A webhook is answered only once the work is done: a failure answers 500,
and Shopify sends it again. A delivery is claimed by its id before it is
handled, so a copy Shopify sends while the first is being handled does
nothing twice; a failed one is released for Shopify's next try.
"""
from __future__ import annotations

import json
import logging
import re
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


async def connected_to(shop: str) -> list[tuple[Any, datetime]]:
    """Every live account and merchant that connected this store through
    Okwan's own app, with when it last did, oldest first. Read from the
    record Connect Shopify keeps (`connected_stores`), never by opening
    every connection."""
    store = get_store()
    found = []
    for tenant_id, connected_at in await store.store_connections("shopify", shop):
        tenant = await store.get_tenant(tenant_id)
        if tenant is not None and not tenant.sandbox:
            found.append((tenant, connected_at))
    return found


async def _holds_pair_for(tenant_id: str, shop: str) -> bool:
    """Whether the tenant's Shopify connection is now Okwan's own pair for
    this store: a refresh token (a pasted token never has one) and its name."""
    try:
        held = await get_store().credentials_for(tenant_id, "shopify", ("shop_domain", "refresh_token"))
    except (InvalidTag, ValueError):
        logger.error("Shopify webhook for %s: %s's Shopify connection cannot be opened with this server's key; "
                     "check it by hand", shop, tenant_id)
        return False
    try:
        return bool(held.get("refresh_token")) and shop_host(held.get("shop_domain", "")) == shop
    except CredentialError:
        return False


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


#: Data-request mails a store may cause a day: a store can ask for a
#: customer's data as often as its owner presses the button. Past this each
#: request is still a ticket, unmailed.
MAILS_A_DAY = 5
_mailed: dict[str, list[float]] = {}


def _may_mail(shop: str) -> bool:
    now = time.monotonic()
    recent = [t for t in _mailed.get(shop, []) if now - t < 86400]
    if len(_mailed) > _MAX_HANDLED:
        _mailed.clear()
    _mailed[shop] = recent
    if len(recent) >= MAILS_A_DAY:
        return False
    recent.append(now)
    return True


async def _ticket(tenants: list[Any], shop: str, body: dict[str, Any]) -> None:
    """One ticket for one data request, for a person at Okwan to answer: the
    store, the request's id, the orders it names and the accounts it
    concerns; never the customer's email, phone or id, which Okwan does not
    keep. Raised on the account that connected the store first."""
    from .support import Escalation, _notify

    request_id = str((body.get("data_request") or {}).get("id", ""))[:40]
    orders = [str(o)[:30] for o in body.get("orders_requested") or []][:100]
    listed = ", ".join(orders) if orders else "none named"
    names = [t.name for t in tenants[:20]]
    accounts = ", ".join(names) + (f" and {len(tenants) - 20} more" if len(tenants) > 20 else "")
    first = tenants[0]
    ticket_id = f"tkt_{uuid.uuid4().hex[:16]}"
    store = get_store()
    issue = f"Shopify data request {request_id} from {shop}: answer the store within 30 days"
    findings = (f"Shopify asked, for a customer of {shop}, what Okwan holds about them. Orders named: {listed}. "
                f"Accounts connected to the store through Okwan's app: {accounts}. Okwan keeps no customer: for an "
                "order it keeps its number, dates and amounts in stored check results, never the customer's name, "
                "email, phone, address or id.")
    draft = (f"Shopify passed on a request, from a customer of {shop}, for the data Okwan holds about them "
             f"(request {request_id}). Okwan holds no details of that customer: for the orders named it keeps "
             "only their order number, dates and amounts in reconciliation results, and nothing that identifies "
             "the customer. There is nothing to send them from Okwan.")
    e = Escalation(
        ticket_id=ticket_id, severity="sev3", category="other", tenant_id=first.id, account=first.name,
        contact=await store.account_email(first.id), conversation_id=None, customer=[], at=datetime.now(UTC),
        issue=issue, findings=findings, likely_cause="A privacy request a store's customer made through Shopify.",
        resolution="Confirm to the account that Okwan holds no customer details, within 30 days of the request.",
        draft_reply=draft)
    notified = await _notify(e) if _may_mail(shop) else False
    await store.add_ticket(first.id, conversation_id=None, severity="sev3", category="other", summary=issue,
                           notified=notified, ticket_id=ticket_id,
                           brief={"findings": findings, "likely_cause": e.likely_cause,
                                  "resolution": e.resolution, "draft_reply": draft})


def _when(raw: str) -> datetime | None:
    """`X-Shopify-Triggered-At`, when Shopify made the event (it keeps it on
    every retry), or None. Not signed: used only to do less (an uninstall
    from before the connection deletes nothing), never more."""
    text = raw.strip()
    if not text:
        return None
    text = re.sub(r"(\.\d{6})\d+", r"\1", text.replace("Z", "+00:00"))
    try:
        when = datetime.fromisoformat(text)
    except ValueError:
        return None
    return when if when.tzinfo else when.replace(tzinfo=UTC)


async def handle(topic: str, shop: str, body: dict[str, Any], triggered: datetime | None = None) -> int:
    """Do what a topic asks for every tenant that connected the store; how
    many tenants that was."""
    connections = await connected_to(shop)
    now = datetime.now(UTC)
    if topic == "customers/data_request":
        if connections:
            await _ticket([t for t, _ in connections], shop, body)
        return len(connections)
    for tenant, connected_at in connections:
        after = triggered is not None and triggered < connected_at
        if topic == "app/uninstalled":
            if not after and await _holds_pair_for(tenant.id, shop):
                await _forget_connection(tenant.id, TOKEN_FIELDS)
            continue
        # A redaction: stamp first, then delete, so a check reading the
        # store meanwhile is not kept when it finishes (okwan_api.runs).
        await get_store().mark_store_redacted(tenant.id, "shopify", shop, now)
        await _forget_results(tenant.id)
        if topic == "shop/redact" and not after and await _names(tenant.id, shop):
            await _forget_connection(tenant.id, None)
    return len(connections)


async def _names(tenant_id: str, shop: str) -> bool:
    """Whether the tenant's Shopify connection names this store now."""
    try:
        named = (await get_store().credentials_for(tenant_id, "shopify", ("shop_domain",))).get("shop_domain", "")
        return bool(named) and shop_host(named) == shop
    except (InvalidTag, ValueError, CredentialError):
        return False


def _claim(webhook_id: str) -> bool:
    """Take a delivery by its id: False when this process is handling it or
    has handled it, so a copy Shopify sends meanwhile does nothing twice."""
    now = time.monotonic()
    when = _handled.get(webhook_id)
    if when is not None and now - when < _HANDLED_FOR:
        return False
    if len(_handled) >= _MAX_HANDLED:
        for key in [k for k, v in _handled.items() if now - v >= _HANDLED_FOR] or list(_handled)[: _MAX_HANDLED // 2]:
            _handled.pop(key, None)
    _handled[webhook_id] = now
    return True


def _release(webhook_id: str) -> None:
    """A delivery that failed, for Shopify's next try."""
    _handled.pop(webhook_id, None)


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
        if webhook_id and not _claim(webhook_id):
            return {"received": True}
        try:
            count = await handle(topic, shop, payload, _when(request.headers.get("x-shopify-triggered-at", "")))
        except Exception:
            # Shopify sends it again; the log says which, never the body.
            if webhook_id:
                _release(webhook_id)
            logger.exception("Shopify %s webhook %s for %s failed", topic, webhook_id or "(no id)", shop)
            raise HTTPException(500, "not handled; send again") from None
        logger.info("Shopify %s for %s: %d connected account(s)", topic, shop, count)
        return {"received": True}

    return router
