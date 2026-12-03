"""An account's sandbox: test keys, sample data, nothing live.

A platform builds its integration against Okwan before it points it at a
real merchant. The sandbox is where: a tree of tenants of its own, apart
from every live one by the same subtree guards and row-level security
that keep accounts apart, so a test key reaches only it and a live key
never does. Every route works there as it does live, merchants, keys,
checks, open items, decisions and webhooks included.

- **Keys.** A sandbox's keys start `okw_test_`; the tenant decides, never
  the caller (okwan_vault.apikey).
- **A merchant to try.** A sandbox starts with one merchant, the sample
  store (SAMPLE_MERCHANT), and gets it again whenever it is asked for
  (`POST /v1/sandbox`, which Test mode's switch sends) with no merchant
  left: nothing to add or connect before the first check.
- **Data.** The sandbox and every merchant made in it start with the
  sample café's week (docs/samples/imports): its processor's batch report
  and its bank statement, imported as files, so the batches-against-
  deposits check finds what the samples' README says, from the first
  call. The week is moved forward by whole weeks to end within the last
  seven days, so it stays inside the check's 120 days and keeps its
  weekdays.
- **No rails; a sample store instead.** A sandbox holds no rail
  credential: saving one, or connecting Gusto or Shopify, is refused, and
  the store reads every credential of a sandbox as empty whatever is
  stored. Its Shopify, PayPal and Stripe are a sample store's week
  (okwan_recon.sample), read in place of the rails and never by calling
  them, for every tenant in it: its resolver is marked `sample`
  (okwan_vault.resolver_for), so the across-rails check, its pairs, the
  SQL tables, REST and the hosted MCP all answer from it. A customer tries
  every check, open item, key and agent there without a key. Connecting
  rails' own test modes is a later step.
- **Its own allowance.** Requests in the sandbox count against the
  sandbox, which is on the free plan, never against the live account's.
- **Its own limits.** At most SANDBOX_TENANTS_MAX tenants in it; merchants
  made and test keys issued, on any route, share one hourly limit with
  the account's making of it (SANDBOX_CHANGE).
- **Marked.** Each event it sends says `"sandbox": true` in its signed body.
- Mail about it (an access alert, a support ticket's answer, an address
  turned off) goes to the live account's sign-in address, never to
  Okwan's operator in its place. It gets no daily check and no daily
  mail, is left out of the operator console's customer counts, and goes
  with its account. It is named "Sandbox": nothing of the account's name,
  for a self-serve account its sign-in address, reaches a test key, and
  its daily-check settings carry no address (okwan_api/notify.py).

Made from the live account (`POST /v1/sandbox`, an admin key or a
dashboard session), which also issues, lists and revokes its keys. The
dashboard's Test mode is the same sandbox: its session, sent with
`Okwan-Mode: test`, acts as the sandbox (okwan_api.auth.in_mode), so every
admin route reaches the sandbox and nothing live, as a test admin key
does, while billing stays the live account's. Asked
again, `POST /v1/sandbox` puts a fresh week in any tenant of it whose
week is missing, half there, or more than REFRESH_AFTER old, and an
hourly sweep does the same for every sandbox, so the sandbox always holds
what its README says, inside the check's 120 days. A tenant made in the
last SETTLING is left alone: its own request may still be putting the
week in.
"""
from __future__ import annotations

import asyncio
import logging
import re
from datetime import UTC, date, datetime, timedelta
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from okwan_files import Mapping, prepare
from okwan_vault import ADMIN, READ, DuplicateImport, SandboxFull, SandboxRefused, Tenant
from okwan_vault.authz import ancestors
from pydantic import BaseModel, Field

from .auth import admin_actor, get_store
from .ratelimit import SANDBOX_CHANGE, enforce

#: The tenants a sandbox may hold, its root included: enough to try a
#: platform's merchants, not a place to store.
SANDBOX_TENANTS_MAX = 25
#: A week older than this is put back fresh when the sandbox is asked for.
REFRESH_AFTER = timedelta(days=60)
#: How long a tenant just made is left to its own request to put the week in.
SETTLING = timedelta(minutes=2)
#: How often every sandbox's week is looked at.
SWEEP_SECONDS = 3600

logger = logging.getLogger("okwan.sandbox")
#: One refresh of a tenant at a time in this process.
_refreshing: dict[str, asyncio.Lock] = {}
#: One sandbox's sample store asked for at a time in this process, so asks
#: at once wait here rather than at the database. What holds the rule, on
#: every instance, is the store's lock on the sandbox (create_in_sandbox).
_furnishing: dict[str, asyncio.Lock] = {}

#: The merchant every sandbox starts with, named as the sample check names
#: its store: its Shopify, PayPal and Stripe are the sample week
#: (okwan_recon.sample) and its files the sample café's, so Test mode has a
#: merchant to check from its first minute, with nothing to add or connect.
SAMPLE_MERCHANT = "Sample store"

#: The sample week as docs/samples/imports holds it (tests/test_sandbox.py
#: keeps the two the same): the processor's batch report and the bank's
#: statement, with the mappings the samples' README gives.
BATCHES_CSV = """\
Batch ID,Close Date,Gross Sales,Fees,Chargebacks,Net Deposit,MID
B-1005,10/05/2026,1284.50,37.25,0.00,1247.25,MID-4471
B-1006,10/06/2026,963.20,27.93,0.00,935.27,MID-4471
B-1007,10/07/2026,1105.75,32.07,0.00,1073.68,MID-4471
B-1008,10/08/2026,1422.10,41.24,0.00,1380.86,MID-4471
B-1009,10/09/2026,1876.40,54.42,0.00,1821.98,MID-4471
B-1010,10/10/2026,2104.85,61.04,0.00,2043.81,MID-4471
B-1011,10/11/2026,1350.00,39.15,0.00,1310.85,MID-4471
B-1012,10/12/2026,990.30,28.72,0.00,961.58,MID-4471
B-1013,10/13/2026,1018.60,29.54,45.00,944.06,MID-4471
"""
STATEMENT_CSV = """\
Date,Description,Amount,Reference
10/06/2026,MERCHANT DEPOSIT MID-4471,1247.25,20261006001
10/07/2026,MERCHANT DEPOSIT MID-4471,935.27,20261007001
10/08/2026,MERCHANT DEPOSIT MID-4471,1073.68,20261008001
10/09/2026,MERCHANT DEPOSIT MID-4471,1380.86,20261009001
10/13/2026,MERCHANT DEPOSIT MID-4471,6138.22,20261013001
10/15/2026,MONTHLY SERVICE FEE,-35.00,20261015001
10/16/2026,MOBILE DEPOSIT,312.40,20261016001
"""
BATCHES = Mapping(kind="settlement_batches", currency="USD", name="sample-processor-batches", columns={
    "batch_id": "Batch ID", "closed_on": "Close Date", "gross_minor": "Gross Sales", "fees_minor": "Fees",
    "chargebacks_minor": "Chargebacks", "net_minor": "Net Deposit", "mid": "MID"})
STATEMENT = Mapping(kind="bank_deposits", currency="USD", name="sample-bank-statement", columns={
    "posted_on": "Date", "description": "Description", "amount_minor": "Amount", "fitid": "Reference"})
SEED = (("sample-processor-batches.csv", BATCHES_CSV, BATCHES),
        ("sample-bank-statement.csv", STATEMENT_CSV, STATEMENT))
#: The week's last day, as the samples have it.
LAST_DAY = date(2026, 10, 16)

#: A day as the sample files write it, in whichever column holds it.
_DAY = re.compile(r"\b(\d{2})/(\d{2})/(\d{4})\b")


def moved(text: str, today: date) -> str:
    """The file with each row's day moved forward by whole weeks, so the
    week's last day falls within the seven days up to `today`."""
    weeks = max(0, (today - LAST_DAY).days // 7)

    def shift(m: re.Match) -> str:
        day = date(int(m[3]), int(m[1]), int(m[2])) + timedelta(weeks=weeks)
        return f"{day:%m/%d/%Y}"

    return _DAY.sub(shift, text)


def _now() -> datetime:
    return datetime.now(UTC)


async def seed(tenant_id: str, now: datetime | None = None) -> None:
    """Import the sample week into a sandbox tenant, as an upload would
    store it. Only a sandbox is seeded."""
    store = get_store()
    tenant = await store.get_tenant(tenant_id)
    if tenant is None or not tenant.sandbox:
        raise SandboxRefused("only a sandbox is given the sample week")
    today = (now or _now()).date()
    for filename, text, mapping in SEED:
        prepared = prepare(moved(text, today).encode(), filename, mapping)
        n = prepared.normalized
        try:
            await store.add_import(
                tenant_id, kind=mapping.kind, filename=filename, format=prepared.format, layout=mapping.name,
                mapping=mapping.model_dump(mode="json"), sha256=prepared.sha256, rows=n.rows, skipped=n.skipped,
                card_columns=n.card_columns, first_date=prepared.first_date, last_date=prepared.last_date)
        except DuplicateImport:
            continue  # the same week, put in by another request: there is nothing to add


def _samples(files) -> list:
    """The imported files that are the sample week's."""
    names = {(filename, mapping.name) for filename, _text, mapping in SEED}
    return [f for f in files if (f.filename, f.layout) in names]


async def refresh(tenant_id: str, now: datetime | None = None) -> bool:
    """Put a fresh week in a sandbox tenant whose week is missing, half
    there, or older than REFRESH_AFTER: the old sample files go (and what
    was read from them, as for any file), then the week goes in anew.
    Whether it did."""
    store = get_store()
    now = now or _now()
    async with _refreshing.setdefault(tenant_id, asyncio.Lock()):
        tenant = await store.get_tenant(tenant_id)
        if tenant is None or not tenant.sandbox or now - tenant.created_at < SETTLING:
            return False
        found = _samples(await store.list_imports(tenant_id))
        ends = [f.last_date for f in found if f.last_date is not None]
        if len(found) == len(SEED) and ends and min(ends) >= now.date() - REFRESH_AFTER:
            return False
        for f in found:
            await store.delete_import(tenant_id, f.id)
        await seed(tenant_id, now)
        return True


async def refresh_all(now: datetime | None = None) -> int:
    """Every sandbox tenant's week looked at, and put back where it is
    missing, half there or old. How many were. A failure is logged and the
    next tenant goes on."""
    done = 0
    for t in await get_store().list_tenants():
        if not t.sandbox:
            continue
        try:
            done += await refresh(t.id, now)
        except Exception:
            logger.warning("sandbox %s not refreshed", t.id, exc_info=True)
    return done


async def sweeper(interval: float = SWEEP_SECONDS) -> None:
    while True:
        try:
            await refresh_all()
        except Exception:
            logger.warning("sandbox sweep failed", exc_info=True)
        await asyncio.sleep(interval)


async def live_account(store, tenant) -> str:
    """The live account a sandbox tenant belongs to."""
    chain = [tenant.id, *await ancestors(store, tenant.id)]
    root = tenant if len(chain) == 1 else await store.get_tenant(chain[-1])
    return root.sandbox_of or root.id


async def making_in(request: Request, actor) -> None:
    """Before a merchant or a key is made in a sandbox, on whichever route:
    its account's hourly limit."""
    store = get_store()
    enforce(request, (SANDBOX_CHANGE, await live_account(store, actor)))


async def merchant_in(name: str, parent_id: str) -> Tenant:
    """A merchant made in a sandbox, with the sample week. The sandbox's
    size is counted and the merchant written under the sandbox's lock in the
    store, so merchants sent at once never take it past its size."""
    try:
        made = await get_store().create_in_sandbox(name, parent_id, max_tenants=SANDBOX_TENANTS_MAX)
    except SandboxFull:
        raise HTTPException(409, f"the sandbox holds at most {SANDBOX_TENANTS_MAX} tenants: it is for trying "
                                 "an integration, not for keeping merchants") from None
    await seeded(made.id)
    return made


async def seeded(tenant_id: str) -> None:
    """Seed a tenant just made; if that fails, the tenant goes too, so the
    next request starts again rather than leaving one without its week."""
    try:
        await seed(tenant_id)
    except BaseException:
        await get_store().delete_tenant(tenant_id)
        raise


async def furnished(sandbox_id: str) -> None:
    """A sandbox with no merchant gets the sample store, seeded like any
    merchant made in it. One that has a merchant, its own or this one, is
    left as it is: the sample store comes back only to an empty sandbox.
    "No merchant" is read under the same lock in the store as every merchant
    made in the sandbox is written, so a merchant made at the same moment on
    another route, or a second instance's ask, is always seen."""
    async with _furnishing.setdefault(sandbox_id, asyncio.Lock()):
        merchant = await get_store().create_in_sandbox(
            SAMPLE_MERCHANT, sandbox_id, max_tenants=SANDBOX_TENANTS_MAX, only_if_empty=True)
        if merchant is not None:
            await seeded(merchant.id)


def _out(t) -> dict[str, Any]:
    return {"id": t.id, "name": t.name, "sandbox_of": t.sandbox_of, "api_version": t.api_version,
            "created_at": t.created_at.isoformat()}


async def _account(actor):
    """The live account asking, or the reason it cannot."""
    if actor.sandbox:
        raise HTTPException(403, "this is the sandbox: its live account manages it")
    if actor.parent_id is not None:
        raise HTTPException(403, "the sandbox is the account's: use the account's admin key or the dashboard")
    return actor


class SandboxKeyIn(BaseModel):
    scope: str = Field(READ, pattern=f"^({READ}|{ADMIN})$",
                       description="`read` (the default) or `admin`, as a live key; it starts `okw_test_`")


def build_router() -> APIRouter:
    router = APIRouter(prefix="/v1/sandbox", tags=["sandbox"])

    @router.post("")
    async def make(request: Request, response: Response, actor=Depends(admin_actor)) -> dict[str, Any]:
        """The account's sandbox: made the first time (201), with the sample
        week in it, and the same one after (200). Its keys are issued here."""
        account = await _account(actor)
        enforce(request, (SANDBOX_CHANGE, account.id))
        store = get_store()
        made, new = await store.make_sandbox(account.id)
        if new:
            await seeded(made.id)
        else:
            # A week missing, half made or old is put back, in every tenant of it.
            for t in await store.subtree(made.id, 8):
                await refresh(t.id)
        # Made, or found empty: the sample store, so there is a merchant to try.
        await furnished(made.id)
        response.status_code = 201 if new else 200
        return _out(made)

    @router.get("")
    async def show(actor=Depends(admin_actor)) -> dict[str, Any]:
        """The account's sandbox, or 404 when it has none yet."""
        account = await _account(actor)
        found = await get_store().sandbox_for(account.id)
        if found is None:
            raise HTTPException(404, "no sandbox yet: POST /v1/sandbox makes it")
        return _out(found)

    @router.post("/keys", status_code=201)
    async def issue(request: Request, body: SandboxKeyIn | None = None,
                    actor=Depends(admin_actor)) -> dict[str, Any]:
        """A test key for the sandbox (`okw_test_…`), shown once. It reaches
        the sandbox and nothing else."""
        account = await _account(actor)
        enforce(request, (SANDBOX_CHANGE, account.id))
        store = get_store()
        found = await store.sandbox_for(account.id)
        if found is None:
            raise HTTPException(404, "no sandbox yet: POST /v1/sandbox makes it")
        full, record = await store.issue_key(found.id, scope=(body.scope if body else READ))
        return {"key_id": record.id, "prefix": record.prefix, "scope": record.scope, "tenant_id": found.id,
                "secret": full, "note": "shown once — store it now"}

    @router.get("/keys")
    async def keys(actor=Depends(admin_actor)) -> dict[str, Any]:
        """Every key of the sandbox and of the merchants in it, revoked ones
        too: never a secret, only its first characters. A test key minted
        by another test key is found here, and revoked below."""
        account = await _account(actor)
        store = get_store()
        found = await store.sandbox_for(account.id)
        if found is None:
            raise HTTPException(404, "no sandbox yet: POST /v1/sandbox makes it")
        out = []
        for t in await store.subtree(found.id, 8):
            out += [{"key_id": k.id, "tenant_id": t.id, "prefix": k.prefix, "scope": k.scope,
                     "created_at": k.created_at.isoformat(),
                     "revoked_at": k.revoked_at.isoformat() if k.revoked_at else None}
                    for k in await store.keys_for(t.id)]
        return {"data": out}

    @router.delete("/keys/{key_id}", status_code=204)
    async def revoke(key_id: str, actor=Depends(admin_actor)) -> Response:
        """Revoke a key of the sandbox or of any merchant in it, from the
        live account: a lost test key is stopped without it."""
        account = await _account(actor)
        store = get_store()
        found = await store.sandbox_for(account.id)
        owner = await store.key_owner(key_id)
        missing = HTTPException(404, f"no such key: {key_id}")
        if found is None or owner is None:
            raise missing
        if owner != found.id and found.id not in await ancestors(store, owner):
            raise missing
        await store.revoke_key(key_id)
        return Response(status_code=204)

    return router
