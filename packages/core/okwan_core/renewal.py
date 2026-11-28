"""Renewing an OAuth pair whose refresh token works once (Gusto, Shopify).

Two things every such connector needs, and gets wrong alone:

* **One refresh per refresh token, and never a queue behind another
  tenant's.** `rotate_once` runs one refresh at a time for each refresh
  token (a lock per token, not per process), hands a request that raced the
  first the pair it got, and remembers a refusal: a spent or revoked refresh
  token never works again, so the next read is told at once instead of
  asking the system again. A connection that is dead therefore costs one
  round trip, not one per read, and holds nobody else's renewal.
* **A renewed pair written back only over the pair it renewed.** A read
  loads a connection, and by the time its token runs out the merchant may
  have pasted another token or connected another account. `write_renewed`
  writes the new pair only while the vault still holds what was spent, so
  a renewal in flight never puts a refresh token back over a pasted token,
  nor one account's tokens beside another's. Every write of a connection's
  fields takes the same lock (`writing`), so the check and the write are one
  step in this process. One API instance today (known gap G7).
"""
from __future__ import annotations

import asyncio
import hashlib
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any

from .errors import CredentialError

#: How long a refused refresh is remembered. Spent or revoked, it never
#: works again; the merchant connects again, which writes a new token.
REFUSED_FOR = 3600.0
_MAX_REMEMBERED = 10_000


class RefreshRefused(CredentialError):
    """The system refused a refresh token, or its new pair: for good. A
    failure that may pass (the system down, the network) is not one."""


def digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


@asynccontextmanager
async def _held(locks: dict[Any, list], key: Any) -> AsyncIterator[None]:
    """A lock for `key`, made when first wanted and dropped when nobody holds
    or waits for it, so the table never outgrows what is in use."""
    entry = locks.get(key)
    if entry is None:
        entry = locks[key] = [asyncio.Lock(), 0]
    entry[1] += 1
    try:
        async with entry[0]:
            yield
    finally:
        entry[1] -= 1
        if entry[1] == 0 and locks.get(key) is entry:
            del locks[key]


async def rotate_once[T](token: str, renew: Callable[[], Awaitable[T]], *, done: dict[str, T],
                      refused: dict[str, tuple[str, float]], locks: dict[str, list]) -> T:
    """`renew()` for this refresh token, once: the pair it gave, to every
    request that presents the same token, or its refusal, remembered."""
    key = digest(token)
    async with _held(locks, key):
        known = done.get(key)
        if known is not None:
            return known
        held = refused.get(key)
        if held is not None and held[1] > time.monotonic():
            raise RefreshRefused(held[0])
        try:
            fresh = await renew()
        except RefreshRefused as exc:
            if len(refused) > _MAX_REMEMBERED:
                refused.clear()
            refused[key] = (str(exc), time.monotonic() + REFUSED_FOR)
            raise
        if len(done) > _MAX_REMEMBERED:
            done.clear()
        done[key] = fresh
        return fresh


#: (tenant id, connector) → [lock, holders]
_writers: dict[tuple[str, str], list] = {}


def writing(tenant_id: str, connector: str):
    """Hold while writing a connection's fields: a typed save, a Connect
    callback, a renewal. One at a time per tenant and connector."""
    return _held(_writers, (tenant_id, connector))


async def write_renewed(store: Any, tenant_id: str, connector: str, held: dict[str, str],
                        fresh: dict[str, str]) -> bool:
    """Write `fresh` only while the vault still holds `held` (the refresh
    token that was spent, and the account it belongs to). False, and nothing
    written, when it has changed since the read loaded it."""
    async with writing(tenant_id, connector):
        now = await store.credentials_for(tenant_id, connector, tuple(held))
        if any(now.get(name, "") != value for name, value in held.items()):
            return False
        for name, value in fresh.items():
            await store.put_credential(tenant_id, connector, name, value)
        return True
