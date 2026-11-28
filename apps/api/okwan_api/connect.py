"""Connecting a system that has no key to type: Gusto, and Shopify.

A business's Gusto admin connects it from the dashboard. `authorize`
returns Gusto's approval link with a fresh `state`, remembered here for
ten minutes and bound to the tenant and to whoever asked. Gusto sends the
admin back to the dashboard, which hands `callback` the code and the
state. The callback checks the state is the one this caller started for
this tenant, swaps the code for the company's tokens with Okwan's own
client id and secret (okwan_gusto.auth), stores them in the tenant's
vault, and runs the same one-row test read as Test and Save. No token
leaves the server: the response says which company connected and what
the test read, nothing more.

Shopify is the same, with the store as part of what is started: the
merchant names their store, the state is bound to it as well, and the
callback is handed Shopify's redirect exactly as it arrived, so that its
signature (okwan_shopify.oauth.verify_callback) is checked here, with
Okwan's client secret, and its store is the one the state was issued for,
before the code is spent.

A state is bound to the system it was started for: one started for Gusto
finishes nothing at Shopify's callback, and the other way round.

Pending states live in this process, like the recon reuse cache: one API
instance today. A restart drops them, and the admin connects again.
"""
from __future__ import annotations

import logging
import secrets
import time
from dataclasses import dataclass
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from okwan_core import get
from okwan_core.errors import CredentialError
from okwan_gusto import auth as gusto_auth
from okwan_gusto.connector import save_tokens
from okwan_shopify import oauth as shopify_oauth
from okwan_shopify.connector import save_tokens as save_shopify_tokens
from okwan_vault.store import NO_RAILS
from okwan_vault.usage import billing_root
from pydantic import BaseModel, Field

from .admin import _guard, _probe
from .auth import admin_actor, get_store
from .ratelimit import CONNECT_START, enforce

logger = logging.getLogger(__name__)

#: How long a started connection may take: Gusto's own code lives ten minutes.
STATE_TTL = 600
_MAX_PENDING = 10_000
#: Connections one account may have in flight; its newest replaces its oldest.
#: An account is the paying root: its merchants and every key issued to them
#: count as it does, so making merchants and keys adds no room.
_PER_ACCOUNT = 20

@dataclass(frozen=True, slots=True)
class _Started:
    tenant_id: str
    actor_id: str
    #: The system it was started for.
    connector: str
    #: Shopify: the store it was started for. "" for a system with none.
    shop: str
    #: On the monotonic clock.
    deadline: float
    #: The paying account the caller belongs to: what the limits count by.
    account: str = ""


#: state → what it was started for
_pending: dict[str, _Started] = {}


def _remember(state: str, tenant_id: str, actor_id: str, connector: str = "gusto", shop: str = "",
              account: str | None = None) -> bool:
    """Hold a started connection. An account's own oldest goes first when it
    has too many (counted across its merchants and their keys); when every
    slot is taken, this start is refused (False) and nobody else's
    connection in flight is touched."""
    account = account or actor_id
    now = time.monotonic()
    for key in [k for k, v in _pending.items() if v.deadline < now]:
        del _pending[key]
    mine = sorted((v.deadline, k) for k, v in _pending.items() if (v.account or v.actor_id) == account)
    while len(mine) >= _PER_ACCOUNT:
        del _pending[mine.pop(0)[1]]
    if len(_pending) >= _MAX_PENDING:
        return False
    _pending[state] = _Started(tenant_id, actor_id, connector, shop, now + STATE_TTL, account)
    return True


async def _account(actor) -> str:
    """The paying account behind the caller: an ISV for its merchants' keys."""
    return await billing_root(get_store(), actor.id)


def _take(state: str, tenant_id: str, actor_id: str, connector: str = "gusto") -> _Started | None:
    """The state, once: this caller started it, for this tenant and this
    system, in time. Spent whatever else the callback then finds."""
    held = _pending.pop(state, None)
    if held is None or held.deadline < time.monotonic():
        return None
    if (held.tenant_id, held.actor_id, held.connector) != (tenant_id, actor_id, connector):
        return None
    return held


class CallbackIn(BaseModel):
    code: str = Field(min_length=1, max_length=512, description="The code Gusto sent back")
    state: str = Field(min_length=1, max_length=256, description="The state `authorize` returned")


class ShopIn(BaseModel):
    shop_domain: str = Field(min_length=1, max_length=255,
                             description="The store: its <store>.myshopify.com name, its admin's address, or its handle")


class ShopifyCallbackIn(BaseModel):
    query: str = Field(min_length=1, max_length=4096,
                       description="Shopify's redirect query string exactly as it arrived, without the `?`")


def build_router() -> APIRouter:
    router = APIRouter(prefix="/v1/tenants", tags=["tenants"])

    @router.post("/{tenant_id}/connectors/gusto/authorize")
    async def gusto_authorize(tenant_id: str, request: Request, actor=Depends(admin_actor)) -> dict[str, Any]:
        """Start connecting Gusto for a tenant in the caller's subtree: the
        link to send its Gusto admin to, and the state to bring back."""
        await _guard(actor, tenant_id)
        if actor.sandbox:
            raise HTTPException(403, NO_RAILS)
        if missing := gusto_auth.missing_settings():
            # The operator reads which setting, by name; the customer is
            # told only that Gusto isn't ready here.
            logger.warning("Connect Gusto refused: %s not set on this server", ", ".join(missing))
            raise HTTPException(503, "Gusto isn't set up on this Okwan server yet")
        account = await _account(actor)
        enforce(request, (CONNECT_START, account))
        state = secrets.token_urlsafe(32)
        if not _remember(state, tenant_id, actor.id, account=account):
            raise HTTPException(503, "Too many connections are being started right now. Try again in a few minutes.")
        return {"url": gusto_auth.authorize_url(state), "state": state, "expires_in": STATE_TTL}

    @router.post("/{tenant_id}/connectors/gusto/callback")
    async def gusto_callback(tenant_id: str, body: CallbackIn, actor=Depends(admin_actor)) -> dict[str, Any]:
        """Finish connecting Gusto: store the company's tokens and test them.

        Refused unless the state is one this caller started for this
        tenant in the last ten minutes, so a code sent back to the wrong
        account, or replayed, connects nothing.
        """
        await _guard(actor, tenant_id)
        if _take(body.state, tenant_id, actor.id, "gusto") is None:
            raise HTTPException(400, "This Gusto connection wasn't started here, or took over ten minutes. "
                                     "Connect Gusto again.")
        try:
            tokens = await gusto_auth.exchange_code(body.code)
            company = await gusto_auth.token_company(tokens.access_token)
        except CredentialError as exc:
            raise HTTPException(502, str(exc)) from None
        await save_tokens(tenant_id, tokens, company_uuid=company)
        from .recon_reuse import cache

        cache.forget(tenant_id)
        test = await _probe(tenant_id, get("gusto"))
        return {"connected": True, "connector": "gusto", "company_uuid": company, "test": test}

    @router.post("/{tenant_id}/connectors/shopify/authorize")
    async def shopify_authorize(tenant_id: str, body: ShopIn, request: Request,
                                actor=Depends(admin_actor)) -> dict[str, Any]:
        """Start connecting a Shopify store for a tenant in the caller's
        subtree: the store's own approval page for Okwan's read-only access,
        and the state to bring back, bound to that store."""
        await _guard(actor, tenant_id)
        if actor.sandbox:
            raise HTTPException(403, NO_RAILS)
        if missing := shopify_oauth.missing_settings():
            logger.warning("Connect Shopify refused: %s not set on this server", ", ".join(missing))
            raise HTTPException(503, "Connect Shopify isn't set up on this Okwan server yet")
        try:
            shop = shopify_oauth.store_domain(body.shop_domain)
        except CredentialError:
            raise HTTPException(400, "Name the store by its myshopify.com address, for example "
                                     "your-store.myshopify.com, as Shopify shows it under Settings → Domains") from None
        account = await _account(actor)
        enforce(request, (CONNECT_START, account))
        state = secrets.token_urlsafe(32)
        if not _remember(state, tenant_id, actor.id, "shopify", shop, account):
            raise HTTPException(503, "Too many connections are being started right now. Try again in a few minutes.")
        return {"url": shopify_oauth.authorize_url(shop, state), "state": state, "shop_domain": shop,
                "expires_in": STATE_TTL}

    @router.post("/{tenant_id}/connectors/shopify/callback")
    async def shopify_callback(tenant_id: str, body: ShopifyCallbackIn,
                               actor=Depends(admin_actor)) -> dict[str, Any]:
        """Finish connecting a Shopify store: check Shopify signed the
        redirect, for the store this caller started, then store the store's
        expiring tokens and test them.

        Refused unless the state is one this caller started for this tenant
        and this store in the last ten minutes, and the redirect carries
        Shopify's signature over everything it says.
        """
        await _guard(actor, tenant_id)
        try:
            back = shopify_oauth.verify_callback(body.query)
        except CredentialError as exc:
            # The state, if any, is spent all the same: a refused answer is
            # not tried again with the same start.
            from urllib.parse import parse_qs

            for state in parse_qs(body.query).get("state", [])[:1]:
                _take(state, tenant_id, actor.id, "shopify")
            raise HTTPException(400, f"{exc}. Connect Shopify again.") from None
        started = _take(back.state, tenant_id, actor.id, "shopify")
        if started is None:
            raise HTTPException(400, "This Shopify connection wasn't started here, or took over ten minutes. "
                                     "Connect Shopify again.")
        if back.shop != started.shop:
            raise HTTPException(400, f"Shopify answered for {back.shop}, not the store this connection was started "
                                     f"for ({started.shop}). Connect Shopify again.")
        try:
            tokens = await shopify_oauth.exchange_code(back.shop, back.code)
            shopify_oauth.check_scopes(tokens)
        except CredentialError as exc:
            raise HTTPException(502, str(exc)) from None
        await save_shopify_tokens(tenant_id, tokens, shop_domain=back.shop)
        from .recon_reuse import cache

        cache.forget(tenant_id)
        test = await _probe(tenant_id, get("shopify"))
        return {"connected": True, "connector": "shopify", "shop_domain": back.shop, "test": test}

    return router
