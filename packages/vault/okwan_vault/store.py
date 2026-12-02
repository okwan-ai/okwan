"""Credential storage.

The Store interface is what the gateway depends on; the in-memory
implementation is what tests and local development use. A Postgres-backed
implementation drops in behind the same interface without touching the
call sites.

Sealing and opening happen here rather than in the caller, so plaintext
credentials exist only inside a single function's stack frame.
"""
from __future__ import annotations

import json
import uuid
from collections.abc import Callable, Collection
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from typing import Protocol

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
    dispute_heard,
    hour_bucket,
)


class Store(Protocol):
    #: The names of the checks that read imported files, asked for when a
    #: file is removed. Set by the API from its registry.
    file_checks: Callable[[], Collection[str]]

    async def create_tenant(self, name: str, parent_id: str | None = None, *,
                            api_version: str | None = None) -> Tenant: ...
    async def create_in_sandbox(self, name: str, parent_id: str, *, max_tenants: int,
                                only_if_empty: bool = False) -> Tenant | None: ...
    async def get_tenant(self, tenant_id: str) -> Tenant | None: ...
    async def make_sandbox(self, account_id: str) -> tuple[Tenant, bool]: ...
    async def sandbox_for(self, account_id: str) -> Tenant | None: ...
    async def children_of(self, tenant_id: str) -> list[Tenant]: ...
    async def subtree(self, tenant_id: str, depth: int) -> list[Tenant]: ...
    async def issue_key(self, tenant_id: str, *, scope: str) -> tuple[str, ApiKey]: ...
    async def revoke_key(self, key_id: str) -> None: ...
    async def tenant_for_key(self, full_key: str) -> Tenant | None: ...
    async def access_for_key(self, full_key: str) -> tuple[Tenant, str] | None: ...
    async def put_credential(
        self, tenant_id: str, connector: str, field_name: str, value: str
    ) -> None: ...
    async def credentials_for(
        self, tenant_id: str, connector: str, fields: tuple[str, ...]
    ) -> dict[str, str]: ...
    async def credentials_many(
        self, tenant_id: str, wanted: dict[str, tuple[str, ...]]
    ) -> dict[str, dict[str, str]]: ...
    async def connectors_configured(self, tenant_id: str) -> dict[str, list[str]]: ...
    async def forget_credentials(
        self, tenant_id: str, connector: str, fields: Collection[str] | None = None
    ) -> int: ...
    async def forget_checks(self, tenant_id: str, names: Collection[str]) -> int: ...
    async def note_connected_store(self, tenant_id: str, connector: str, store: str, at: datetime) -> None: ...
    async def store_connections(self, connector: str, store: str) -> list[tuple[str, datetime]]: ...
    async def mark_store_redacted(self, tenant_id: str, connector: str, store: str, at: datetime) -> None: ...
    async def redacted_since(self, tenant_id: str, connector: str, since: datetime) -> bool: ...
    async def record_request(self, tenant_id: str, surface: str) -> None: ...
    async def usage_since(self, root_id: str, since) -> int: ...
    async def surface_usage_since(self, root_id: str, since, surface: str) -> int: ...
    async def drop_expired_imports(self, tenant_id: str, now: datetime | None = None) -> int: ...
    async def usage_buckets(
        self, root_id: str, since
    ) -> list[tuple[str, datetime, str, int]]: ...
    async def get_plan(self, tenant_id: str) -> tuple[str, int]: ...
    async def set_plan(self, tenant_id: str, name: str) -> None: ...
    async def key_owner(self, key_id: str) -> str | None: ...
    async def add_signup(
        self, email: str, password_hash: str, token_hash: str, expires_at: datetime
    ) -> None: ...
    async def signup_for(self, token_hash: str) -> tuple[str, str] | None: ...
    async def complete_signup(self, token_hash: str) -> Tenant | None: ...
    async def account_exists(self, email: str) -> bool: ...
    async def account_login(self, email: str) -> tuple[str, str] | None: ...
    async def add_account(self, tenant_id: str, email: str, password_hash: str) -> None: ...
    async def reset_password(self, email: str, password_hash: str) -> str: ...
    async def list_tenants(self) -> list[Tenant]: ...
    async def delete_tenant(self, tenant_id: str) -> list[str]: ...
    async def save_billing(
        self, tenant_id: str, *, customer_id: str, subscription_id: str, status: str,
        cancel_at_period_end: bool, current_period_end: datetime | None,
    ) -> None: ...
    async def link_customer(self, customer_id: str, tenant_id: str) -> None: ...
    async def okwan_customer(self, customer_id: str) -> tuple[bool, str | None]: ...
    async def billing_for(self, tenant_id: str) -> dict | None: ...
    async def open_checkout(self, tenant_id: str, session_id: str, *, policy_version: str,
                            at: datetime, ip: str) -> None: ...
    async def checkout_paid(self, tenant_id: str, session_id: str, *, at: datetime, subscription_id: str,
                            terms_accepted_at: datetime | None) -> bool | None: ...
    async def sweep_checkouts(self, now: datetime | None = None) -> int: ...
    async def checkouts_for(self, tenant_id: str) -> list[dict]: ...
    async def drop_checkout(self, tenant_id: str, session_id: str) -> None: ...
    async def note_payment(self, charge_id: str, *, customer_id: str, amount_minor: int, currency: str,
                           paid_at: datetime) -> None: ...
    async def payment(self, charge_id: str) -> dict | None: ...
    async def settle_payments(self, now: datetime | None = None) -> int: ...
    async def payments_for(self, tenant_id: str, limit: int = 24) -> list[dict]: ...
    async def save_dispute(self, dispute_id: str, *, kind: str, charge_id: str, tenant_id: str | None, okwan: bool,
                           amount_minor: int | None, currency: str | None, reason: str | None, status: str,
                           due_by: datetime | None, has_evidence: bool, submitted: bool, opened_at: datetime,
                           closed_at: datetime | None, event_at: datetime) -> bool: ...
    async def dispute(self, dispute_id: str) -> dict | None: ...
    async def disputes(self, limit: int = 200) -> list[dict]: ...
    async def disputes_to_settle(self, now: datetime, within: timedelta, every: timedelta,
                                 limit: int = 500) -> list[dict]: ...
    async def claim_dispute_notice(self, dispute_id: str, *, told_was: str | None, reminded_was: datetime | None,
                                   at: datetime) -> bool: ...
    async def end_dispute_notice(self, dispute_id: str, *, claimed_at: datetime, sent: bool, told: str | None,
                                 reminded_at: datetime | None) -> None: ...
    async def dispute_counts(self, since: datetime, until: datetime) -> dict: ...
    async def customer_access(self, root_id: str, since: datetime, limit: int) -> tuple[int, list[dict]]: ...
    async def tenant_for_billing_customer(self, customer_id: str) -> str | None: ...
    async def create_session(
        self, tenant_id: str, token_hash: str, expires_at: datetime
    ) -> None: ...
    async def tenant_for_session(self, token_hash: str) -> Tenant | None: ...
    async def delete_session(self, token_hash: str) -> None: ...
    async def add_run(
        self, tenant_id: str, *, kind: str, name: str, surface: str, status: str,
        started_at: datetime, finished_at: datetime, summary: dict | None,
        rows: list | None, error: str | None, reads_files: bool = False,
        files: Collection[str] | None = None, now: datetime | None = None,
    ) -> RunRecord: ...
    async def list_runs(
        self, tenant_id: str, name: str | None = None, limit: int = 20
    ) -> list[RunRecord]: ...
    async def get_run(self, tenant_id: str, run_id: str) -> RunRecord | None: ...
    async def latest_runs(
        self, tenant_ids: list[str], kind: str, name: str
    ) -> dict[str, RunRecord]: ...
    async def newest_runs(
        self, tenant_ids: list[str], kind: str, name: str, *,
        ok_only: bool = False, with_rows: bool = False,
    ) -> dict[str, RunRecord]: ...
    async def newest_runs_all(
        self, tenant_ids: list[str], *, ok_only: bool = False, with_rows: bool = False,
    ) -> list[RunRecord]: ...
    async def add_decision(
        self, tenant_id: str, *, kind: str, name: str, key: str, status: str,
        owner: str | None, note: str | None, actor_tenant_id: str, actor_name: str,
        credential: str, run_id: str, reads_files: bool, idempotency_key: str,
        request_hash: str, at: datetime, terms: str = "",
        suggestion_id: str | None = None, from_suggestion: str | None = None,
    ) -> tuple[Decision, bool]: ...
    async def decision_by_idempotency(
        self, tenant_id: str, idempotency_key: str
    ) -> Decision | None: ...
    async def current_decisions(
        self, items: Collection[tuple[str, str]]
    ) -> dict[tuple[str, str, str, str], Decision]: ...
    async def decided_on_runs(
        self, tenant_ids: list[str], run_ids: Collection[str]
    ) -> list[tuple[Decision, bool]]: ...
    async def decision_history(
        self, tenant_id: str, kind: str, name: str, key: str, limit: int = 200
    ) -> list[Decision]: ...
    async def closing_decisions(
        self, tenant_id: str, kind: str, name: str, limit: int = 10
    ) -> list[Decision]: ...
    async def add_suggestion(
        self, tenant_id: str, *, kind: str, name: str, key: str, terms: str, run_id: str,
        reads_files: bool, status: str, note: str, evidence: list, confidence: str, model: str,
        actor_tenant_id: str, actor_name: str, credential: str, at: datetime,
    ) -> Suggestion: ...
    async def open_suggestion(
        self, tenant_id: str, kind: str, name: str, key: str, terms: str, run_id: str
    ) -> Suggestion | None: ...
    async def get_suggestion(self, tenant_id: str, suggestion_id: str) -> Suggestion | None: ...
    async def suggestions_of(
        self, tenant_id: str, kind: str, name: str, key: str, limit: int = 100
    ) -> list[Suggestion]: ...
    async def newest_suggestions(
        self, items: Collection[tuple[str, str]]
    ) -> dict[tuple[str, str, str, str], Suggestion]: ...
    async def reject_suggestion(
        self, tenant_id: str, suggestion_id: str, *, actor_tenant_id: str, actor_name: str,
        credential: str, note: str | None, at: datetime,
    ) -> Suggestion: ...
    async def keys_for(self, tenant_id: str) -> list[ApiKey]: ...
    async def get_conversation(
        self, tenant_id: str, conversation_id: str
    ) -> SupportConversation | None: ...
    async def save_conversation(
        self, tenant_id: str, conversation_id: str | None, messages: list, turns: int
    ) -> str: ...
    async def add_ticket(
        self, tenant_id: str, *, conversation_id: str | None, severity: str,
        category: str, summary: str, notified: bool, ticket_id: str | None = None,
        brief: dict | None = None,
    ) -> SupportTicket: ...
    async def list_tickets(self, limit: int = 50, status: str | None = None) -> list[SupportTicket]: ...
    async def account_email(self, tenant_id: str) -> str | None: ...
    async def get_ticket(self, ticket_id: str) -> SupportTicket | None: ...
    async def set_ticket_status(self, tenant_id: str, ticket_id: str, status: str) -> None: ...
    async def add_reply(
        self, tenant_id: str, ticket_id: str, operator: str, body: str, sent: bool
    ) -> dict: ...
    async def replies_for(self, tenant_id: str, ticket_id: str) -> list[dict]: ...
    async def put_operator_factor(self, email: str, secret: str) -> None: ...
    async def operator_factor(self, email: str) -> str | None: ...
    async def set_session_operator(self, token_hash: str, until: datetime | None) -> None: ...
    async def session_operator_until(self, token_hash: str) -> datetime | None: ...
    async def log_operator(
        self, operator: str, action: str, target: str | None, detail: dict | None
    ) -> None: ...
    async def operator_log(self, limit: int = 100) -> list[dict]: ...
    async def add_import(
        self, tenant_id: str, *, kind: str, filename: str, format: str, layout: str,
        mapping: dict, sha256: str, rows: list[tuple[int, date, dict]], skipped: list[int],
        card_columns: list[str], first_date: date | None, last_date: date | None,
        now: datetime | None = None,
    ) -> ImportFile: ...
    async def list_imports(
        self, tenant_id: str, kind: str | None = None, now: datetime | None = None
    ) -> list[ImportFile]: ...
    async def get_import(
        self, tenant_id: str, file_id: str, now: datetime | None = None
    ) -> ImportFile | None: ...
    async def delete_import(self, tenant_id: str, file_id: str) -> bool: ...
    async def imports_live(
        self, tenant_id: str, file_ids: Collection[str], now: datetime | None = None
    ) -> bool: ...
    async def import_rows(
        self, tenant_id: str, kind: str, *, since: date | None = None,
        until: date | None = None, after: tuple[date, str, int] | None = None,
        limit: int = 500, now: datetime | None = None, direction: str | None = None,
    ) -> list[dict]: ...
    async def import_summary(
        self, tenant_id: str, now: datetime | None = None
    ) -> dict[str, dict]: ...
    async def save_layout(self, tenant_id: str, name: str, mapping: dict) -> dict: ...
    async def list_layouts(self, tenant_id: str) -> list[dict]: ...
    async def get_layout(self, tenant_id: str, name: str) -> dict | None: ...
    async def delete_layout(self, tenant_id: str, name: str) -> bool: ...
    async def sweep_imports(self, now: datetime | None = None) -> int: ...
    async def record_access(
        self, tenant_id: str, *, credential: str, ip: str, network: str, surface: str,
        target: str = "", at: datetime | None = None,
    ) -> Seen: ...
    async def access_entries(self, root_id: str, since: datetime, limit: int = 200) -> list[dict]: ...
    async def get_notify(self, tenant_id: str) -> dict: ...
    async def set_notify(
        self, tenant_id: str, *, daily_checks: bool | None = None, finding_emails: bool | None = None,
        aging_days: int | None = None, large_amount: int | None = None,
    ) -> dict: ...
    async def mail_told(self, tenant_ids: list[str]) -> dict[str, dict]: ...
    async def set_mail_told(self, tenant_id: str, record: dict) -> None: ...
    async def notify_token(self, tenant_id: str) -> str: ...
    async def notify_mailed(self, tenant_id: str, at: datetime | None) -> None: ...
    async def daily_checks(self, tenant_ids: list[str]) -> dict[str, DailyCheck]: ...
    async def claim_daily_check(self, tenant_id: str, at: datetime) -> None: ...
    async def add_access_alert(
        self, tenant_id: str, *, kind: str, credential: str, detail: dict, at: datetime | None = None,
    ) -> dict: ...
    async def set_alert_mailed(self, tenant_id: str, alert_id: str) -> None: ...
    async def access_alerts(self, root_id: str, since: datetime) -> list[dict]: ...
    async def volume_spikes(
        self, now: datetime | None = None, *, floor: int = access_rules.VOLUME_FLOOR,
        factor: int = access_rules.VOLUME_FACTOR,
    ) -> list[dict]: ...
    async def sweep_access(self, now: datetime | None = None) -> int: ...
    async def add_webhook_endpoint(
        self, tenant_id: str, *, url: str, secret: str, created_by: str, at: datetime, api_version: str,
    ) -> WebhookEndpoint: ...
    async def webhook_endpoints(self, tenant_ids: list[str], *, enabled_only: bool = False) -> list[WebhookEndpoint]: ...
    async def delete_webhook_endpoint(self, tenant_id: str, endpoint_id: str) -> bool: ...
    async def enable_webhook_endpoint(self, tenant_id: str, endpoint_id: str) -> WebhookEndpoint | None: ...
    async def disable_webhook_endpoint(self, tenant_id: str, endpoint_id: str, at: datetime, why: str) -> bool: ...
    async def webhook_secret(self, tenant_id: str, endpoint_id: str) -> tuple[str, str, str] | None: ...
    async def add_webhook_events(self, merchant_id: str, run_id: str | None, events: list[dict],
                                 at: datetime) -> int: ...
    async def webhook_due(self, now: datetime, limit: int = 100) -> list[str]: ...
    async def claim_webhooks(self, tenant_id: str, now: datetime, until: datetime, limit: int, *,
                             per_address: int | None = None, skip: Collection[str] = ()) -> list[WebhookClaim]: ...
    async def release_webhooks(self, tenant_id: str, deliveries: list[tuple[str, str]]) -> None: ...
    async def webhook_delivered(self, tenant_id: str, endpoint_id: str, event_id: str, *,
                                at: datetime, status: int) -> None: ...
    async def webhook_failed(
        self, tenant_id: str, endpoint_id: str, event_id: str, *, at: datetime, status: int | None,
        error: str | None, next_at: datetime | None, hold_until: datetime | None,
    ) -> datetime | None: ...
    async def webhook_events(self, tenant_id: str, *, after: str | None, since: datetime,
                             limit: int, types: Collection[str] | None = None) -> list[WebhookEvent]: ...
    async def sweep_webhooks(self, before: datetime) -> int: ...


class MemoryStore:
    """Reference implementation. Not durable."""

    def __init__(self, master: MasterKeyProvider) -> None:
        self._master = master
        #: The names of the checks that read imported files, asked for when
        #: a file is removed (the API sets it from its registry). A run of
        #: one goes with the tenant's files even when it was stored without
        #: the mark, by a release from before the mark existed.
        self.file_checks: Callable[[], Collection[str]] = tuple
        self._tenants: dict[str, Tenant] = {}
        self._keys: dict[str, ApiKey] = {}
        self._creds: dict[tuple[str, str, str], SealedCredential] = {}
        #: (tenant, connector, store) → [connected_at, redacted_at]
        self._stores: dict[tuple[str, str, str], list] = {}
        self._usage: dict[tuple, int] = {}
        self._plans: dict[str, str] = {}
        # token_hash → (email, password_hash, expires_at)
        self._signups: dict[str, tuple[str, str, datetime]] = {}
        # email → (tenant_id, password_hash)
        self._accounts: dict[str, tuple[str, str]] = {}
        # token_hash → (tenant_id, expires_at)
        self._sessions: dict[str, tuple[str, datetime]] = {}
        #: When each session was last used, for the idle limit.
        self._session_seen: dict[str, datetime] = {}
        self._billing: dict[str, dict] = {}
        self._checkouts: dict[str, dict] = {}
        self._customers: dict[str, str | None] = {}
        self._payments: dict[str, dict] = {}
        self._disputes: dict[str, dict] = {}
        self._runs: dict[str, RunRecord] = {}
        self._decisions: list[Decision] = []
        self._suggestions: dict[str, Suggestion] = {}
        self._conversations: dict[str, SupportConversation] = {}
        self._tickets: dict[str, SupportTicket] = {}
        self._replies: list[dict] = []
        self._factors: dict[str, SealedCredential] = {}
        self._operator_until: dict[str, datetime] = {}
        self._operator_log: list[dict] = []
        self._imports: dict[str, ImportFile] = {}
        #: file id → [(row number, row date, mapped fields)]
        self._import_rows: dict[str, list[tuple[int, date, dict]]] = {}
        #: (tenant id, name) → saved mapping
        self._layouts: dict[tuple[str, str], dict] = {}
        #: Access rows, oldest first, and the alerts they raised, by id.
        self._access: list[dict] = []
        self._alerts: dict[str, dict] = {}
        self._notify: dict[str, dict] = {}
        #: tenant id → what the daily mail has told its account of it.
        self._mail_told: dict[str, dict] = {}
        self._daily: dict[str, DailyCheck] = {}
        #: Webhook addresses by id; events by id; deliveries by (address, event).
        self._endpoints: dict[str, dict] = {}
        self._events: dict[str, dict] = {}
        self._deliveries: dict[tuple[str, str], dict] = {}

    async def create_tenant(self, name: str, parent_id: str | None = None, *,
                            api_version: str | None = None) -> Tenant:
        _stampable(parent_id, api_version)
        if parent_id is not None and parent_id not in self._tenants:
            raise KeyError(f"unknown parent tenant {parent_id!r}")
        # A merchant is answered as the account that made it is; a new
        # account in the newest version, or on the day it is stamped with.
        # A merchant made in a sandbox is in it, and only there.
        parent = self._tenants.get(parent_id) if parent_id is not None else None
        tenant = Tenant(
            id=f"ten_{uuid.uuid4().hex[:16]}", name=name, parent_id=parent_id,
            api_version=(parent.api_version if parent is not None and parent.api_version
                         else api_version or versions.current()),
            sandbox=parent is not None and parent.sandbox,
        )
        self._tenants[tenant.id] = tenant
        return tenant

    async def create_in_sandbox(self, name: str, parent_id: str, *, max_tenants: int,
                                only_if_empty: bool = False) -> Tenant | None:
        """A tenant made under `parent_id`, in a sandbox, while the sandbox
        holds fewer than `max_tenants` (SandboxFull otherwise). With
        `only_if_empty`, only while the parent has no tenant under it; None
        when it has one. The check and the write have nothing between them,
        so tenants made at once are counted one after the other."""
        root = self._tenants.get(parent_id)
        if root is None:
            raise KeyError(f"unknown parent tenant {parent_id!r}")
        while root.parent_id is not None:
            root = self._tenants[root.parent_id]
        if not root.sandbox:
            raise SandboxRefused("not in a sandbox")
        if only_if_empty and any(t.parent_id == parent_id for t in self._tenants.values()):
            return None
        if len(self._subtree(root.id)) >= max_tenants:
            raise SandboxFull(root.id)
        return await self.create_tenant(name, parent_id)

    async def get_tenant(self, tenant_id: str) -> Tenant | None:
        return self._tenants.get(tenant_id)

    async def make_sandbox(self, account_id: str) -> tuple[Tenant, bool]:
        """The account's sandbox, made the first time: (it, whether it was
        made now). Only a live account, never a merchant or a sandbox, has
        one; it is on the account's API version."""
        account = self._tenants.get(account_id)
        if account is None:
            raise KeyError(f"unknown tenant {account_id!r}")
        _sandboxable(account)
        found = await self.sandbox_for(account_id)
        if found is not None:
            return found, False
        made = Tenant(id=f"ten_{uuid.uuid4().hex[:16]}", name=SANDBOX_NAME, parent_id=None,
                      api_version=account.api_version, sandbox=True, sandbox_of=account_id)
        self._tenants[made.id] = made
        return made, True

    async def sandbox_for(self, account_id: str) -> Tenant | None:
        return next((t for t in self._tenants.values() if t.sandbox_of == account_id), None)

    async def children_of(self, tenant_id: str) -> list[Tenant]:
        return [t for t in self._tenants.values() if t.parent_id == tenant_id]

    async def subtree(self, tenant_id: str, depth: int) -> list[Tenant]:
        if tenant_id not in self._tenants:
            return []
        out, level = [self._tenants[tenant_id]], [tenant_id]
        for _ in range(depth):
            level = sorted(t.id for t in self._tenants.values() if t.parent_id in level)
            out += [self._tenants[i] for i in level]
        return out

    async def list_tenants(self) -> list[Tenant]:
        return list(self._tenants.values())

    async def delete_tenant(self, tenant_id: str) -> list[str]:
        """Delete a tenant, every tenant under it and everything they hold.
        The ids deleted; empty when there was no such tenant."""
        if tenant_id not in self._tenants:
            return []
        gone = self._subtree(tenant_id)
        # An account's sandbox goes with it, and all that is in it.
        for t in list(self._tenants.values()):
            if t.sandbox_of in gone:
                gone |= self._subtree(t.id)
        emails = {e for e, (t, _) in self._accounts.items() if t in gone}
        self._tenants = {k: v for k, v in self._tenants.items() if k not in gone}
        self._keys = {k: v for k, v in self._keys.items() if v.tenant_id not in gone}
        self._creds = {k: v for k, v in self._creds.items() if k[0] not in gone}
        self._stores = {k: v for k, v in self._stores.items() if k[0] not in gone}
        self._usage = {k: v for k, v in self._usage.items() if k[0] not in gone}
        self._plans = {k: v for k, v in self._plans.items() if k not in gone}
        self._signups = {k: v for k, v in self._signups.items() if v[0] not in emails}
        self._accounts = {k: v for k, v in self._accounts.items() if v[0] not in gone}
        self._sessions = {k: v for k, v in self._sessions.items() if v[0] not in gone}
        self._runs = {k: v for k, v in self._runs.items() if v.tenant_id not in gone}
        self._decisions = [d for d in self._decisions if d.tenant_id not in gone]
        self._suggestions = {k: v for k, v in self._suggestions.items() if v.tenant_id not in gone}
        self._conversations = {k: v for k, v in self._conversations.items() if v.tenant_id not in gone}
        self._tickets = {k: v for k, v in self._tickets.items() if v.tenant_id not in gone}
        self._replies = [r for r in self._replies if r["tenant_id"] not in gone]
        self._billing = {k: v for k, v in self._billing.items() if k not in gone}
        self._checkouts = {k: v for k, v in self._checkouts.items() if v["tenant_id"] not in gone}
        for kept in (*self._payments.values(), *self._disputes.values()):
            if kept["tenant_id"] in gone:
                kept["tenant_id"] = None
        # The customer stays Okwan's: Stripe may charge it again.
        self._customers = {k: None if v in gone else v for k, v in self._customers.items()}
        for file_id in [k for k, v in self._imports.items() if v.tenant_id in gone]:
            del self._imports[file_id]
            self._import_rows.pop(file_id, None)
        self._layouts = {k: v for k, v in self._layouts.items() if k[0] not in gone}
        self._access = [r for r in self._access if r["tenant_id"] not in gone]
        self._alerts = {k: v for k, v in self._alerts.items() if v["tenant_id"] not in gone}
        self._notify = {k: v for k, v in self._notify.items() if k not in gone}
        self._mail_told = {k: v for k, v in self._mail_told.items() if k not in gone}
        self._daily = {k: v for k, v in self._daily.items() if k not in gone}
        self._endpoints = {k: v for k, v in self._endpoints.items() if v["tenant_id"] not in gone}
        self._events = {k: v for k, v in self._events.items()
                        if v["tenant_id"] not in gone and v["merchant_id"] not in gone}
        self._prune_deliveries()
        return sorted(gone)

    async def save_billing(
        self, tenant_id: str, *, customer_id: str, subscription_id: str, status: str,
        cancel_at_period_end: bool, current_period_end: datetime | None,
    ) -> None:
        """Record or update a paying account's Stripe link; an empty id keeps
        the one already known."""
        if tenant_id not in self._tenants:
            raise ValueError(f"no such tenant: {tenant_id}")
        old = self._billing.get(tenant_id, {})
        self._billing[tenant_id] = {
            "tenant_id": tenant_id, "customer_id": customer_id or old.get("customer_id") or None,
            "subscription_id": subscription_id or old.get("subscription_id") or None,
            "status": status, "cancel_at_period_end": cancel_at_period_end,
            "current_period_end": current_period_end or old.get("current_period_end"),
            "updated_at": datetime.now(UTC),
        }
        await self.link_customer(customer_id, tenant_id)

    async def link_customer(self, customer_id: str, tenant_id: str) -> None:
        if tenant_id not in self._tenants:
            raise ValueError(f"no such tenant: {tenant_id}")
        if customer_id:
            self._customers.setdefault(customer_id, tenant_id)

    async def okwan_customer(self, customer_id: str) -> tuple[bool, str | None]:
        return (True, self._customers[customer_id]) if customer_id in self._customers else (False, None)

    async def billing_for(self, tenant_id: str) -> dict | None:
        found = self._billing.get(tenant_id)
        return dict(found) if found else None

    async def open_checkout(self, tenant_id: str, session_id: str, *, policy_version: str,
                            at: datetime, ip: str) -> None:
        if tenant_id not in self._tenants:
            raise ValueError(f"no such tenant: {tenant_id}")
        self._checkouts = {k: v for k, v in self._checkouts.items() if not (
            v["tenant_id"] == tenant_id and v["paid_at"] is None and v["opened_at"] < at - UNPAID_CHECKOUT_KEPT)}
        self._checkouts.setdefault(session_id, {
            "session_id": session_id, "tenant_id": tenant_id, "policy_version": policy_version,
            "opened_at": at, "ip": ip, "paid_at": None, "subscription_id": None, "terms_accepted_at": None})

    async def checkout_paid(self, tenant_id: str, session_id: str, *, at: datetime, subscription_id: str,
                            terms_accepted_at: datetime | None) -> bool | None:
        row = self._checkouts.get(session_id)
        if row is None or row["tenant_id"] != tenant_id:
            return None
        if row["paid_at"] is not None:
            return False
        self._checkouts[session_id] = {**row, "paid_at": at, "subscription_id": subscription_id,
                                       "terms_accepted_at": terms_accepted_at}
        return True

    async def sweep_checkouts(self, now: datetime | None = None) -> int:
        cutoff = (now or datetime.now(UTC)) - UNPAID_CHECKOUT_KEPT
        gone = [k for k, v in self._checkouts.items() if v["paid_at"] is None and v["opened_at"] < cutoff]
        for k in gone:
            del self._checkouts[k]
        return len(gone)

    async def drop_checkout(self, tenant_id: str, session_id: str) -> None:
        row = self._checkouts.get(session_id)
        if row is not None and row["tenant_id"] == tenant_id and row["paid_at"] is None:
            del self._checkouts[session_id]

    async def checkouts_for(self, tenant_id: str) -> list[dict]:
        rows = [dict(v) for v in self._checkouts.values() if v["tenant_id"] == tenant_id]
        rows.sort(key=lambda r: r["session_id"])
        rows.sort(key=lambda r: r["opened_at"], reverse=True)
        # The paid ones and the newest unpaid ones, each bounded apart: no
        # number of unpaid sessions pushes a paid one out of the list.
        paid = [r for r in rows if r["paid_at"] is not None][:CHECKOUTS_LISTED]
        unpaid = [r for r in rows if r["paid_at"] is None][:CHECKOUTS_LISTED]
        return [r for r in rows if r in paid or r in unpaid]

    async def note_payment(self, charge_id: str, *, customer_id: str, amount_minor: int, currency: str,
                           paid_at: datetime) -> None:
        ours, tenant_id = await self.okwan_customer(customer_id)
        self._payments.setdefault(charge_id, {
            "charge_id": charge_id, "tenant_id": tenant_id, "customer_id": customer_id or None,
            "okwan": ours, "amount_minor": amount_minor, "currency": currency, "paid_at": paid_at})

    async def payment(self, charge_id: str) -> dict | None:
        found = self._payments.get(charge_id)
        return dict(found) if found else None

    async def settle_payments(self, now: datetime | None = None) -> int:
        linked = 0
        for p in self._payments.values():
            if not p["okwan"] and p["customer_id"] in self._customers:
                p.update(tenant_id=self._customers[p["customer_id"]], okwan=True)
                linked += 1
        for d in self._disputes.values():
            p = self._payments.get(d["charge_id"])
            if not d["okwan"] and p and p["okwan"]:
                d.update(tenant_id=d["tenant_id"] or p["tenant_id"], okwan=True)
        cutoff = (now or datetime.now(UTC)) - UNMATCHED_PAYMENT_KEPT
        self._payments = {k: v for k, v in self._payments.items() if v["okwan"] or v["paid_at"] >= cutoff}
        return linked

    async def payments_for(self, tenant_id: str, limit: int = 24) -> list[dict]:
        rows = sorted((dict(p) for p in self._payments.values() if p["tenant_id"] == tenant_id and p["okwan"]),
                      key=lambda p: p["charge_id"])
        return sorted(rows, key=lambda p: p["paid_at"], reverse=True)[:limit]

    async def save_dispute(self, dispute_id: str, *, kind: str, charge_id: str, tenant_id: str | None, okwan: bool,
                           amount_minor: int | None, currency: str | None, reason: str | None, status: str,
                           due_by: datetime | None, has_evidence: bool, submitted: bool, opened_at: datetime,
                           closed_at: datetime | None, event_at: datetime) -> bool:
        old = self._disputes.get(dispute_id)
        is_one = kind == "dispute" and not status.startswith("warning_")
        if old is None:
            self._disputes[dispute_id] = {
                "dispute_id": dispute_id, "kind": kind, "charge_id": charge_id, "tenant_id": tenant_id, "okwan": okwan,
                "amount_minor": amount_minor, "currency": currency, "reason": reason, "status": status,
                "due_by": due_by, "has_evidence": has_evidence, "submitted": submitted, "opened_at": opened_at,
                "disputed_at": opened_at if is_one else None, "closed_at": closed_at, "event_at": event_at,
                "told": None, "reminded_at": None, "claimed_at": None}
            return True
        reopens = old["status"] in DISPUTE_ENDED and status not in DISPUTE_ENDED
        if event_at < old["event_at"] or (event_at == old["event_at"] and reopens):
            return False
        became = old["kind"] == "dispute" and not status.startswith("warning_")
        old.update(
            tenant_id=old["tenant_id"] or tenant_id, okwan=old["okwan"] or okwan,
            amount_minor=amount_minor if amount_minor is not None else old["amount_minor"],
            currency=currency or old["currency"], reason=reason or old["reason"], status=status, due_by=due_by,
            has_evidence=has_evidence, submitted=submitted,
            disputed_at=old["disputed_at"] or (event_at if became else None), closed_at=closed_at, event_at=event_at)
        return True

    async def dispute(self, dispute_id: str) -> dict | None:
        found = self._disputes.get(dispute_id)
        return dict(found) if found else None

    async def disputes(self, limit: int = 200) -> list[dict]:
        far = datetime.max.replace(tzinfo=UTC)

        def waits(d: dict) -> bool:
            return d["status"] in DISPUTE_NEEDS

        rows = sorted((dict(d) for d in self._disputes.values()), key=lambda d: d["dispute_id"])
        rows.sort(key=lambda d: d["opened_at"], reverse=True)
        rows.sort(key=lambda d: (not waits(d), (d["due_by"] or far) if waits(d) else far))
        return rows[:limit]

    async def disputes_to_settle(self, now: datetime, within: timedelta, every: timedelta,
                                 limit: int = 500) -> list[dict]:
        far = datetime.max.replace(tzinfo=UTC)

        def due(d: dict) -> bool:
            if d["told"] != dispute_heard(d["status"], d["okwan"]):
                return True
            return (d["status"] in DISPUTE_NEEDS and d["due_by"] is not None
                    and now <= d["due_by"] <= now + within
                    and (d["reminded_at"] is None or d["reminded_at"] <= now - every))

        rows = sorted((dict(d) for d in self._disputes.values() if due(d)), key=lambda d: d["dispute_id"])
        return sorted(rows, key=lambda d: d["due_by"] or far)[:limit]

    async def claim_dispute_notice(self, dispute_id: str, *, told_was: str | None, reminded_was: datetime | None,
                                   at: datetime) -> bool:
        d = self._disputes.get(dispute_id)
        if d is None or d["told"] != told_was or d["reminded_at"] != reminded_was:
            return False
        if d["claimed_at"] is not None and d["claimed_at"] > at - DISPUTE_NOTICE_HELD:
            return False
        d["claimed_at"] = at
        return True

    async def end_dispute_notice(self, dispute_id: str, *, claimed_at: datetime, sent: bool, told: str | None,
                                 reminded_at: datetime | None) -> None:
        d = self._disputes.get(dispute_id)
        if d is None or d["claimed_at"] != claimed_at:
            return
        d["claimed_at"] = None
        if sent:
            d.update(told=told, reminded_at=reminded_at)

    async def dispute_counts(self, since: datetime, until: datetime) -> dict:
        def within(at: datetime | None) -> bool:
            return at is not None and since <= at < until

        rows = [d for d in self._disputes.values() if d["opened_at"] < until]
        ours = [d for d in rows if d["okwan"]]
        return {
            "payments": sum(1 for p in self._payments.values() if p["okwan"] and since <= p["paid_at"] < until),
            "disputes": sum(1 for d in ours if d["kind"] == "dispute" and within(d["disputed_at"])),
            "inquiries": sum(1 for d in ours if d["kind"] == "dispute" and d["disputed_at"] is None
                             and d["opened_at"] >= since),
            "warnings": sum(1 for d in ours if d["kind"] == "warning" and d["opened_at"] >= since),
            "unmatched": sum(1 for d in rows if not d["okwan"] and within(d["disputed_at"] or d["opened_at"])),
        }

    async def customer_access(self, root_id: str, since: datetime, limit: int) -> tuple[int, list[dict]]:
        subtree = self._subtree(root_id)
        own = sorted(({"at": r["at"], "ip": r["ip"], "surface": r["surface"]} for r in self._access
                      if r["tenant_id"] in subtree and r["at"] >= since
                      and not r["surface"].startswith("schedule:")),
                     key=lambda r: (r["at"], r["surface"], r["ip"]))
        return len(own), own[:limit]

    async def tenant_for_billing_customer(self, customer_id: str) -> str | None:
        return next((t for t, b in self._billing.items() if b["customer_id"] == customer_id), None)

    async def issue_key(self, tenant_id: str, *, scope: str) -> tuple[str, ApiKey]:
        if scope not in KEY_SCOPES:
            raise ValueError(f"a key's scope is one of {KEY_SCOPES}, not {scope!r}")
        if tenant_id not in self._tenants:
            raise KeyError(f"unknown tenant {tenant_id!r}")
        full, prefix, hash_hex = apikey.generate(test=self._tenants[tenant_id].sandbox)
        record = ApiKey(
            id=f"key_{uuid.uuid4().hex[:16]}",
            tenant_id=tenant_id,
            prefix=prefix,
            hash_hex=hash_hex,
            scope=scope,
        )
        self._keys[record.id] = record
        return full, record

    async def revoke_key(self, key_id: str) -> None:
        from datetime import datetime

        record = self._keys.get(key_id)
        if record is None:
            raise KeyError(f"unknown key {key_id!r}")
        self._keys[key_id] = replace(record, revoked_at=datetime.now(UTC))

    async def tenant_for_key(self, full_key: str) -> Tenant | None:
        found = await self.access_for_key(full_key)
        return found[0] if found else None

    async def access_for_key(self, full_key: str) -> tuple[Tenant, str] | None:
        """The key's tenant and what the key may do, or None."""
        for record in self._keys.values():
            if record.is_active and apikey.matches(full_key, record.hash_hex):
                tenant = self._tenants.get(record.tenant_id)
                return (tenant, record.scope) if tenant else None
        return None

    async def put_credential(
        self, tenant_id: str, connector: str, field_name: str, value: str
    ) -> None:
        if tenant_id not in self._tenants:
            raise KeyError(f"unknown tenant {tenant_id!r}")
        if self._tenants[tenant_id].sandbox:
            raise SandboxRefused(NO_RAILS)
        data_key = new_key()
        record = SealedCredential(
            tenant_id=tenant_id,
            connector=connector,
            field_name=field_name,
            ciphertext=b"",
            wrapped_key=self._master.wrap(data_key),
            key_id=self._master.key_id,
        )
        sealed = seal(data_key, value.encode(), aad=record.aad)
        self._creds[(tenant_id, connector, field_name)] = SealedCredential(
            tenant_id=tenant_id,
            connector=connector,
            field_name=field_name,
            ciphertext=sealed,
            wrapped_key=record.wrapped_key,
            key_id=record.key_id,
        )

    async def credentials_for(
        self, tenant_id: str, connector: str, fields: tuple[str, ...]
    ) -> dict[str, str]:
        out: dict[str, str] = {}
        found = self._tenants.get(tenant_id)
        if found is not None and found.sandbox:
            # Nothing a sandbox does reads a rail, whatever is stored.
            return {name: "" for name in fields}
        for name in fields:
            record = self._creds.get((tenant_id, connector, name))
            if record is None:
                out[name] = ""
                continue
            data_key = self._master.unwrap(record.wrapped_key)
            out[name] = open_sealed(
                data_key, record.ciphertext, aad=record.aad
            ).decode()
        return out

    async def credentials_many(
        self, tenant_id: str, wanted: dict[str, tuple[str, ...]]
    ) -> dict[str, dict[str, str]]:
        return {c: await self.credentials_for(tenant_id, c, f) for c, f in wanted.items()}

    async def record_request(self, tenant_id: str, surface: str) -> None:
        key = (tenant_id, hour_bucket(), surface)
        self._usage[key] = self._usage.get(key, 0) + 1

    def _subtree(self, root_id: str) -> set[str]:
        subtree = {root_id}
        changed = True
        while changed:
            changed = False
            for t in self._tenants.values():
                if t.parent_id in subtree and t.id not in subtree:
                    subtree.add(t.id)
                    changed = True
        return subtree

    async def usage_since(self, root_id: str, since) -> int:
        subtree = self._subtree(root_id)
        return sum(
            n for (tid, hour, _), n in self._usage.items()
            if tid in subtree and hour >= since
        )

    async def surface_usage_since(self, root_id: str, since, surface: str) -> int:
        subtree = self._subtree(root_id)
        return sum(n for (tid, hour, s), n in self._usage.items()
                   if tid in subtree and hour >= since and s == surface)

    async def usage_buckets(
        self, root_id: str, since
    ) -> list[tuple[str, datetime, str, int]]:
        subtree = self._subtree(root_id)
        return sorted(
            (tid, hour, surface, n)
            for (tid, hour, surface), n in self._usage.items()
            if tid in subtree and hour >= since
        )

    async def get_plan(self, tenant_id: str) -> tuple[str, int]:
        name = self._plans.get(tenant_id, DEFAULT_PLAN)
        return name, PLANS[name]

    # ── reconciliation runs ─────────────────────────────────────────

    async def add_run(
        self, tenant_id: str, *, kind: str, name: str, surface: str, status: str,
        started_at: datetime, finished_at: datetime, summary: dict | None,
        rows: list | None, error: str | None, reads_files: bool = False,
        files: Collection[str] | None = None, now: datetime | None = None,
    ) -> RunRecord:
        """`files`: the imports whose rows the run holds. It is stored only
        while every one of them is still there (FilesGone otherwise): a
        check already reading when its file was deleted must not store,
        after the delete, a result that quotes it."""
        if tenant_id not in self._tenants:
            raise KeyError(f"unknown tenant {tenant_id!r}")
        if files and not await self.imports_live(tenant_id, files, now):
            raise FilesGone("a file this run read is no longer there")
        rec = RunRecord(
            id=f"run_{uuid.uuid4().hex[:16]}", tenant_id=tenant_id, kind=kind, name=name,
            surface=surface, status=status, started_at=started_at, finished_at=finished_at,
            summary=summary, rows=rows, error=error, reads_files=reads_files,
        )
        self._runs[rec.id] = rec
        # Prune with the insert: the newest RUNS_KEPT per (tenant, kind, name)
        # of the new run's own status, newest by when each read.
        same = sorted(
            (r for r in self._runs.values()
             if r.tenant_id == tenant_id and r.kind == kind and r.name == name and r.status == status),
            key=lambda r: (r.started_at, r.id), reverse=True,
        )
        for old in same[RUNS_KEPT:]:
            del self._runs[old.id]
        return rec

    async def list_runs(
        self, tenant_id: str, name: str | None = None, limit: int = 20
    ) -> list[RunRecord]:
        found = [
            r for r in self._runs.values()
            if r.tenant_id == tenant_id and (name is None or r.name == name)
        ]
        found.sort(key=lambda r: (r.finished_at, r.id), reverse=True)
        # A listing never carries rows; get_run does.
        return [replace(r, rows=None) for r in found[:limit]]

    async def get_run(self, tenant_id: str, run_id: str) -> RunRecord | None:
        r = self._runs.get(run_id)
        return r if r is not None and r.tenant_id == tenant_id else None

    async def latest_runs(
        self, tenant_ids: list[str], kind: str, name: str
    ) -> dict[str, RunRecord]:
        wanted = set(tenant_ids)
        out: dict[str, RunRecord] = {}
        for r in self._runs.values():
            if r.tenant_id not in wanted or r.kind != kind or r.name != name:
                continue
            cur = out.get(r.tenant_id)
            if cur is None or (r.finished_at, r.id) > (cur.finished_at, cur.id):
                out[r.tenant_id] = r
        return out

    async def newest_runs(
        self, tenant_ids: list[str], kind: str, name: str, *,
        ok_only: bool = False, with_rows: bool = False,
    ) -> dict[str, RunRecord]:
        """Each tenant's newest run of a check by when it started, that is
        by when its data was read, not when it finished: a slow run that read
        before a quicker one does not take its place. `ok_only`: the newest
        that finished well, however many failed after it. Rows only when
        asked for."""
        wanted = set(tenant_ids)
        out: dict[str, RunRecord] = {}
        for r in self._runs.values():
            if r.tenant_id not in wanted or r.kind != kind or r.name != name:
                continue
            if ok_only and r.status != "ok":
                continue
            cur = out.get(r.tenant_id)
            if cur is None or (r.started_at, r.id) > (cur.started_at, cur.id):
                out[r.tenant_id] = r
        return out if with_rows else {t: replace(r, rows=None) for t, r in out.items()}

    async def newest_runs_all(
        self, tenant_ids: list[str], *, ok_only: bool = False, with_rows: bool = False,
    ) -> list[RunRecord]:
        """newest_runs for every check at once: each (tenant, kind, name)'s
        newest run by when it read, the newest that finished well with
        `ok_only`."""
        wanted = set(tenant_ids)
        out: dict[tuple[str, str, str], RunRecord] = {}
        for r in self._runs.values():
            if r.tenant_id not in wanted or (ok_only and r.status != "ok"):
                continue
            k = (r.tenant_id, r.kind, r.name)
            cur = out.get(k)
            if cur is None or (r.started_at, r.id) > (cur.started_at, cur.id):
                out[k] = r
        return [r if with_rows else replace(r, rows=None) for r in out.values()]

    # ── decisions on open items ─────────────────────────────────────

    async def add_decision(
        self, tenant_id: str, *, kind: str, name: str, key: str, status: str,
        owner: str | None, note: str | None, actor_tenant_id: str, actor_name: str,
        credential: str, run_id: str, reads_files: bool, idempotency_key: str,
        request_hash: str, at: datetime, terms: str = "",
        suggestion_id: str | None = None, from_suggestion: str | None = None,
    ) -> tuple[Decision, bool]:
        """As PostgresStore: nothing here awaits between the read and the
        write, so one decision is recorded at a time and none is ever busy."""
        if tenant_id not in self._tenants:
            raise KeyError(f"unknown tenant {tenant_id!r}")
        done = await self.decision_by_idempotency(tenant_id, idempotency_key)
        if done is not None:
            if done.request_hash != request_hash:
                raise DecisionConflict("this Idempotency-Key was used for a different decision")
            return done, True
        run = self._runs.get(run_id)
        if run is None or run.tenant_id != tenant_id:
            raise ItemGone("the stored run this item was found in is no longer there")
        last = max((d for d in self._decisions if d.tenant_id == tenant_id and d.key == key),
                   key=lambda d: d.seq, default=None)
        mine = sum(1 for d in self._decisions
                   if d.tenant_id == tenant_id and d.key == key and d.actor_tenant_id == actor_tenant_id)
        if mine >= ITEM_DECISIONS_MAX:
            raise HistoryFull(f"this account already recorded {ITEM_DECISIONS_MAX} decisions on this item")
        cited = self._suggestions.get(suggestion_id) if suggestion_id is not None else None
        if suggestion_id is not None and (cited is None or cited.tenant_id != tenant_id or cited.key != key
                                          or (cited.kind, cited.name) != (kind, name)
                                          or cited.answer is not None):
            raise SuggestionAnswered("the suggestion was already answered")
        dec = Decision(
            id=f"dec_{uuid.uuid4().hex[:16]}", seq=(last.seq if last else 0) + 1, tenant_id=tenant_id,
            kind=kind, name=name, key=key, status=status, prior_status=last.status if last else None,
            owner=owner, note=note, actor_tenant_id=actor_tenant_id, actor_name=actor_name,
            credential=credential, run_id=run_id, reads_files=reads_files,
            idempotency_key=idempotency_key, request_hash=request_hash, created_at=at, terms=terms,
            closed_before=last is not None and last.status in CLOSED_STATUSES and last.terms == terms,
            suggestion_id=suggestion_id, from_suggestion=from_suggestion if suggestion_id else None,
        )
        self._decisions.append(dec)
        if cited is not None:
            self._suggestions[cited.id] = replace(
                cited, answer=from_suggestion, answered_by_tenant_id=actor_tenant_id,
                answered_by_name=actor_name, answered_credential=credential, answered_at=at,
                decision_id=dec.id)
        return dec, False

    async def decision_by_idempotency(self, tenant_id: str, idempotency_key: str) -> Decision | None:
        return next((d for d in self._decisions
                     if d.tenant_id == tenant_id and d.idempotency_key == idempotency_key), None)

    async def current_decisions(
        self, items: Collection[tuple[str, str]]
    ) -> dict[tuple[str, str, str, str], Decision]:
        wanted = set(items)
        out: dict[tuple[str, str, str, str], Decision] = {}
        for d in self._decisions:
            if (d.tenant_id, d.key) in wanted:
                k = (d.tenant_id, d.kind, d.name, d.key)
                if k not in out or d.seq > out[k].seq:
                    out[k] = d
        return out

    async def decided_on_runs(
        self, tenant_ids: list[str], run_ids: Collection[str]
    ) -> list[tuple[Decision, bool]]:
        wanted, runs = set(tenant_ids), set(run_ids)
        by_item: dict[tuple[str, str], list[Decision]] = {}
        for d in self._decisions:
            if d.tenant_id in wanted and d.run_id in runs:
                by_item.setdefault((d.tenant_id, d.key), []).append(d)
        out = []
        for ds in by_item.values():
            ds.sort(key=lambda d: d.seq)
            out.append((ds[-1], ds[0].closed_before))
        return out

    async def decision_history(
        self, tenant_id: str, kind: str, name: str, key: str, limit: int = 200
    ) -> list[Decision]:
        found = [d for d in self._decisions if d.tenant_id == tenant_id and d.kind == kind
                 and d.name == name and d.key == key]
        return sorted(found, key=lambda d: d.seq, reverse=True)[:limit]

    async def closing_decisions(
        self, tenant_id: str, kind: str, name: str, limit: int = 10
    ) -> list[Decision]:
        found = [d for d in self._decisions if d.tenant_id == tenant_id and d.kind == kind
                 and d.name == name and d.status in CLOSED_STATUSES]
        return sorted(found, key=lambda d: (d.created_at, d.id), reverse=True)[:limit]

    # ── suggestions on open items ───────────────────────────────────

    async def add_suggestion(
        self, tenant_id: str, *, kind: str, name: str, key: str, terms: str, run_id: str,
        reads_files: bool, status: str, note: str, evidence: list, confidence: str, model: str,
        actor_tenant_id: str, actor_name: str, credential: str, at: datetime,
    ) -> Suggestion:
        """As PostgresStore."""
        if tenant_id not in self._tenants:
            raise KeyError(f"unknown tenant {tenant_id!r}")
        run = self._runs.get(run_id)
        if run is None or run.tenant_id != tenant_id:
            raise ItemGone("the stored run this item was found in is no longer there")
        mine = sum(1 for x in self._suggestions.values()
                   if x.tenant_id == tenant_id and x.key == key and x.actor_tenant_id == actor_tenant_id)
        if mine >= ITEM_SUGGESTIONS_MAX:
            raise SuggestionsFull(f"this account already asked for {ITEM_SUGGESTIONS_MAX} suggestions on this item")
        made = Suggestion(
            id=f"sug_{uuid.uuid4().hex[:16]}", tenant_id=tenant_id, kind=kind, name=name, key=key,
            terms=terms, run_id=run_id, reads_files=reads_files, status=status, note=note,
            evidence=evidence, confidence=confidence, model=model, actor_tenant_id=actor_tenant_id,
            actor_name=actor_name, credential=credential, created_at=at)
        self._suggestions[made.id] = made
        return made

    async def open_suggestion(
        self, tenant_id: str, kind: str, name: str, key: str, terms: str, run_id: str
    ) -> Suggestion | None:
        found = [x for x in self._suggestions.values() if x.tenant_id == tenant_id and x.kind == kind
                 and x.name == name and x.key == key and x.terms == terms and x.run_id == run_id
                 and x.answer is None]
        return max(found, key=lambda x: (x.created_at, x.id), default=None)

    async def get_suggestion(self, tenant_id: str, suggestion_id: str) -> Suggestion | None:
        found = self._suggestions.get(suggestion_id)
        return found if found is not None and found.tenant_id == tenant_id else None

    async def suggestions_of(
        self, tenant_id: str, kind: str, name: str, key: str, limit: int = 100
    ) -> list[Suggestion]:
        found = [x for x in self._suggestions.values() if x.tenant_id == tenant_id and x.kind == kind
                 and x.name == name and x.key == key]
        return sorted(found, key=lambda x: (x.created_at, x.id), reverse=True)[:limit]

    async def newest_suggestions(
        self, items: Collection[tuple[str, str]]
    ) -> dict[tuple[str, str, str, str], Suggestion]:
        wanted = set(items)
        out: dict[tuple[str, str, str, str], Suggestion] = {}
        for x in self._suggestions.values():
            if (x.tenant_id, x.key) in wanted:
                k = (x.tenant_id, x.kind, x.name, x.key)
                if k not in out or (x.created_at, x.id) > (out[k].created_at, out[k].id):
                    out[k] = x
        return out

    async def reject_suggestion(
        self, tenant_id: str, suggestion_id: str, *, actor_tenant_id: str, actor_name: str,
        credential: str, note: str | None, at: datetime,
    ) -> Suggestion:
        found = await self.get_suggestion(tenant_id, suggestion_id)
        if found is None:
            raise KeyError(suggestion_id)
        if found.answer is not None:
            raise SuggestionAnswered("the suggestion was already answered")
        done = replace(found, answer="rejected", answered_by_tenant_id=actor_tenant_id,
                       answered_by_name=actor_name, answered_credential=credential, answered_at=at,
                       answer_note=note)
        self._suggestions[done.id] = done
        return done

    async def set_plan(self, tenant_id: str, name: str) -> None:
        if name not in PLANS:
            raise PlanRefused(f"unknown plan {name!r}; known: {', '.join(PLANS)}")
        tenant = self._tenants.get(tenant_id)
        if tenant is None:
            raise PlanRefused(f"no such tenant: {tenant_id}")
        if not tenant.is_root:
            raise PlanRefused(f"{tenant_id} is not a root tenant; {NOT_ROOT_PLAN}")
        self._plans[tenant_id] = name

    async def connectors_configured(self, tenant_id: str) -> dict[str, list[str]]:
        out: dict[str, list[str]] = {}
        for (tid, connector, field_name) in self._creds:
            if tid == tenant_id:
                out.setdefault(connector, []).append(field_name)
        return out

    async def forget_credentials(
        self, tenant_id: str, connector: str, fields: Collection[str] | None = None
    ) -> int:
        """Delete a connection's stored fields (all of them, or `fields`):
        gone, not emptied, so the connector no longer reads as connected."""
        gone = [k for k in self._creds
                if k[0] == tenant_id and k[1] == connector and (fields is None or k[2] in fields)]
        for k in gone:
            del self._creds[k]
        return len(gone)

    async def note_connected_store(self, tenant_id: str, connector: str, store: str, at: datetime) -> None:
        """A store this tenant connected through Okwan's own app, and when."""
        held = self._stores.get((tenant_id, connector, store))
        self._stores[(tenant_id, connector, store)] = [at, held[1] if held else None]

    async def store_connections(self, connector: str, store: str) -> list[tuple[str, datetime]]:
        """Every tenant that connected this store through Okwan's app, with
        when it last did, oldest first."""
        found = [(k[0], v[0]) for k, v in self._stores.items() if k[1] == connector and k[2] == store]
        return sorted(found, key=lambda x: x[1])

    async def mark_store_redacted(self, tenant_id: str, connector: str, store: str, at: datetime) -> None:
        held = self._stores.get((tenant_id, connector, store))
        if held is not None:
            held[1] = at

    async def redacted_since(self, tenant_id: str, connector: str, since: datetime) -> bool:
        """Whether a redaction reached this tenant's stores of `connector` at
        or after `since`: a run that started then read what it erased."""
        return any(v[1] is not None and v[1] >= since for k, v in self._stores.items()
                   if k[0] == tenant_id and k[1] == connector)

    async def forget_checks(self, tenant_id: str, names: Collection[str]) -> int:
        """Delete everything these checks made for a tenant: its stored runs,
        the decisions and suggestions on their items, whose notes and
        evidence may quote them, and the events made from them. For data a
        system asked to have removed (Shopify's redaction), as a deleted
        file takes what was made from it."""
        named = set(names)
        runs = [k for k, r in self._runs.items() if r.tenant_id == tenant_id and r.name in named]
        for run_id in runs:
            del self._runs[run_id]
        self._decisions = [d for d in self._decisions if not (d.tenant_id == tenant_id and d.name in named)]
        self._suggestions = {k: x for k, x in self._suggestions.items()
                             if not (x.tenant_id == tenant_id and x.name in named)}
        self._events = {k: e for k, e in self._events.items()
                        if not (e["merchant_id"] == tenant_id and e["check_name"] in named)}
        self._prune_deliveries()
        return len(runs)

    async def key_owner(self, key_id: str) -> str | None:
        record = self._keys.get(key_id)
        return None if record is None else record.tenant_id

    # ── accounts ────────────────────────────────────────────────────

    async def add_signup(
        self, email: str, password_hash: str, token_hash: str, expires_at: datetime
    ) -> None:
        self._signups[token_hash] = (email, password_hash, expires_at)

    async def signup_for(self, token_hash: str) -> tuple[str, str] | None:
        found = self._signups.get(token_hash)
        if found is None or found[2] <= datetime.now(UTC):
            return None
        return found[0], found[1]

    async def complete_signup(self, token_hash: str) -> Tenant | None:
        found = await self.signup_for(token_hash)
        self._signups.pop(token_hash, None)
        if found is None:
            return None
        email, password_hash = found
        if email in self._accounts:
            return None
        tenant = await self.create_tenant(email)
        self._accounts[email] = (tenant.id, password_hash)
        for other in [h for h, s in self._signups.items() if s[0] == email]:
            del self._signups[other]
        return tenant

    async def account_exists(self, email: str) -> bool:
        return email in self._accounts

    async def account_login(self, email: str) -> tuple[str, str] | None:
        return self._accounts.get(email)

    async def add_account(self, tenant_id: str, email: str, password_hash: str) -> None:
        tenant = self._tenants.get(tenant_id)
        if tenant is None:
            raise AccountRefused(f"no such tenant: {tenant_id}")
        if not tenant.is_root:
            raise AccountRefused(f"{tenant_id} is not a root tenant")
        if any(t == tenant_id for t, _ in self._accounts.values()):
            raise AccountRefused(f"{tenant_id} already has an account")
        if email in self._accounts:
            raise AccountRefused(f"{email} is already taken")
        self._accounts[email] = (tenant_id, password_hash)

    async def reset_password(self, email: str, password_hash: str) -> str:
        found = self._accounts.get(email)
        if found is None:
            raise AccountRefused(f"no account for {email}")
        tenant_id = found[0]
        self._accounts[email] = (tenant_id, password_hash)
        for token_hash in [h for h, (t, _) in self._sessions.items() if t == tenant_id]:
            del self._sessions[token_hash]
        return tenant_id

    async def create_session(
        self, tenant_id: str, token_hash: str, expires_at: datetime
    ) -> None:
        self._sessions[token_hash] = (tenant_id, expires_at)
        self._session_seen[token_hash] = datetime.now(UTC)

    async def tenant_for_session(self, token_hash: str) -> Tenant | None:
        """Live before its absolute expiry and while used within SESSION_IDLE;
        using it moves the idle clock (at most once per SESSION_TOUCH)."""
        found = self._sessions.get(token_hash)
        now = datetime.now(UTC)
        seen = self._session_seen.get(token_hash, now)
        if found is None or found[1] <= now or seen <= now - accounts.SESSION_IDLE:
            return None
        if seen < now - accounts.SESSION_TOUCH:
            self._session_seen[token_hash] = now
        return self._tenants.get(found[0])

    async def delete_session(self, token_hash: str) -> None:
        self._sessions.pop(token_hash, None)
        self._session_seen.pop(token_hash, None)


    # ── support ─────────────────────────────────────────────────────

    async def keys_for(self, tenant_id: str) -> list[ApiKey]:
        """A tenant's keys, newest first. The hash stays in the record but no
        caller of this returns it."""
        found = [k for k in self._keys.values() if k.tenant_id == tenant_id]
        return sorted(found, key=lambda k: k.created_at, reverse=True)

    async def get_conversation(
        self, tenant_id: str, conversation_id: str
    ) -> SupportConversation | None:
        c = self._conversations.get(conversation_id)
        return c if c is not None and c.tenant_id == tenant_id else None

    async def save_conversation(
        self, tenant_id: str, conversation_id: str | None, messages: list, turns: int
    ) -> str:
        """Insert or replace one conversation, then drop the tenant's
        conversations untouched for SUPPORT_KEPT_DAYS."""
        if tenant_id not in self._tenants:
            raise KeyError(f"unknown tenant {tenant_id!r}")
        now = datetime.now(UTC)
        old = self._conversations.get(conversation_id) if conversation_id else None
        if old is not None and old.tenant_id != tenant_id:
            raise KeyError(f"unknown conversation {conversation_id!r}")
        cid = conversation_id or f"sup_{uuid.uuid4().hex[:16]}"
        self._conversations[cid] = SupportConversation(
            id=cid, tenant_id=tenant_id, messages=list(messages), turns=turns,
            created_at=old.created_at if old else now, updated_at=now,
        )
        cutoff = now - timedelta(days=SUPPORT_KEPT_DAYS)
        for key, c in list(self._conversations.items()):
            if c.tenant_id == tenant_id and c.updated_at < cutoff:
                del self._conversations[key]
        return cid

    async def add_ticket(
        self, tenant_id: str, *, conversation_id: str | None, severity: str,
        category: str, summary: str, notified: bool, ticket_id: str | None = None,
        brief: dict | None = None,
    ) -> SupportTicket:
        if tenant_id not in self._tenants:
            raise KeyError(f"unknown tenant {tenant_id!r}")
        t = SupportTicket(
            id=ticket_id or f"tkt_{uuid.uuid4().hex[:16]}", tenant_id=tenant_id,
            conversation_id=conversation_id, severity=severity, category=category,
            summary=summary, notified=notified, brief=dict(brief) if brief else None,
        )
        self._tickets[t.id] = t
        return t

    async def list_tickets(self, limit: int = 50, status: str | None = None) -> list[SupportTicket]:
        """Every tenant's tickets, newest first: for the operator only."""
        found = [t for t in self._tickets.values() if status is None or t.status == status]
        return sorted(found, key=lambda t: t.created_at, reverse=True)[:limit]

    async def get_ticket(self, ticket_id: str) -> SupportTicket | None:
        """One ticket from any tenant: for the operator only."""
        return self._tickets.get(ticket_id)

    async def set_ticket_status(self, tenant_id: str, ticket_id: str, status: str) -> None:
        t = self._tickets.get(ticket_id)
        if t is None or t.tenant_id != tenant_id:
            raise KeyError(f"unknown ticket {ticket_id!r}")
        resolved = datetime.now(UTC) if status == "resolved" else None
        self._tickets[ticket_id] = replace(t, status=status, resolved_at=resolved)

    async def add_reply(
        self, tenant_id: str, ticket_id: str, operator: str, body: str, sent: bool
    ) -> dict:
        reply = {"id": f"rpl_{uuid.uuid4().hex[:16]}", "tenant_id": tenant_id,
                 "ticket_id": ticket_id, "operator": operator, "body": body, "sent": sent,
                 "created_at": datetime.now(UTC)}
        self._replies.append(reply)
        return dict(reply)

    async def replies_for(self, tenant_id: str, ticket_id: str) -> list[dict]:
        return [dict(r) for r in self._replies
                if r["tenant_id"] == tenant_id and r["ticket_id"] == ticket_id]

    async def put_operator_factor(self, email: str, secret: str) -> None:
        data_key = new_key()
        record = SealedCredential(tenant_id="operator", connector="totp", field_name=email,
                                  ciphertext=b"", wrapped_key=b"", key_id=self._master.key_id)
        self._factors[email] = SealedCredential(
            tenant_id="operator", connector="totp", field_name=email,
            ciphertext=seal(data_key, secret.encode(), aad=record.aad),
            wrapped_key=self._master.wrap(data_key), key_id=self._master.key_id,
        )

    async def operator_factor(self, email: str) -> str | None:
        record = self._factors.get(email)
        if record is None:
            return None
        data_key = self._master.unwrap(record.wrapped_key)
        return open_sealed(data_key, record.ciphertext, aad=record.aad).decode()

    async def set_session_operator(self, token_hash: str, until: datetime | None) -> None:
        if until is None:
            self._operator_until.pop(token_hash, None)
        elif token_hash in self._sessions:
            self._operator_until[token_hash] = until

    async def session_operator_until(self, token_hash: str) -> datetime | None:
        if token_hash not in self._sessions:
            return None
        return self._operator_until.get(token_hash)

    async def log_operator(
        self, operator: str, action: str, target: str | None, detail: dict | None
    ) -> None:
        self._operator_log.append({"at": datetime.now(UTC), "operator": operator,
                                   "action": action, "target": target, "detail": detail})

    async def operator_log(self, limit: int = 100) -> list[dict]:
        return [dict(e) for e in reversed(self._operator_log)][:limit]

    async def account_email(self, tenant_id: str) -> str | None:
        """The sign-in address of the tenant's login, or of the nearest
        ancestor's: a merchant has no login, its account does; and a
        sandbox's is the live account's that owns it."""
        logins = {tid: email for email, (tid, _) in self._accounts.items()}
        t = self._tenants.get(tenant_id)
        while t is not None:
            if t.id in logins:
                return logins[t.id]
            up = t.parent_id or t.sandbox_of
            t = self._tenants.get(up) if up else None
        return None


    # ── imported files ──────────────────────────────────────────────

    async def add_import(
        self, tenant_id: str, *, kind: str, filename: str, format: str, layout: str,
        mapping: dict, sha256: str, rows: list[tuple[int, date, dict]], skipped: list[int],
        card_columns: list[str], first_date: date | None, last_date: date | None,
        now: datetime | None = None,
    ) -> ImportFile:
        """Store a mapped file's rows. The tenant's expired files go first,
        so an upload never sits next to data it has outlived."""
        if tenant_id not in self._tenants:
            raise KeyError(f"unknown tenant {tenant_id!r}")
        now = now or datetime.now(UTC)
        expired = [f for f in self._imports.values()
                   if f.tenant_id == tenant_id and f.expires_at <= now]
        for old in expired:
            del self._imports[old.id]
            self._import_rows.pop(old.id, None)
        if expired:
            self._drop_file_runs({tenant_id})
        same = next((f for f in self._imports.values() if f.tenant_id == tenant_id
                     and f.kind == kind and f.sha256 == sha256), None)
        if same is not None:
            raise DuplicateImport(same.id)
        rec = ImportFile(
            id=f"imp_{uuid.uuid4().hex[:16]}", tenant_id=tenant_id, kind=kind,
            filename=filename, format=format, layout=layout, mapping=dict(mapping),
            sha256=sha256, row_count=len(rows), skipped=len(skipped),
            skipped_rows=list(skipped[:SKIPPED_ROWS_KEPT]), card_columns=list(card_columns),
            first_date=first_date, last_date=last_date, created_at=now,
            expires_at=add_months(now, IMPORT_KEPT_MONTHS),
        )
        self._imports[rec.id] = rec
        self._import_rows[rec.id] = [(n, d, dict(data)) for n, d, data in rows]
        return rec

    def _live_imports(self, tenant_id: str, now: datetime | None) -> list[ImportFile]:
        now = now or datetime.now(UTC)
        return [f for f in self._imports.values() if f.tenant_id == tenant_id and f.expires_at > now]

    async def list_imports(
        self, tenant_id: str, kind: str | None = None, now: datetime | None = None
    ) -> list[ImportFile]:
        found = [f for f in self._live_imports(tenant_id, now) if kind is None or f.kind == kind]
        return sorted(found, key=lambda f: (f.created_at, f.id), reverse=True)

    async def get_import(
        self, tenant_id: str, file_id: str, now: datetime | None = None
    ) -> ImportFile | None:
        return next((f for f in self._live_imports(tenant_id, now) if f.id == file_id), None)

    async def delete_import(self, tenant_id: str, file_id: str) -> bool:
        f = self._imports.get(file_id)
        if f is None or f.tenant_id != tenant_id:
            return False
        del self._imports[file_id]
        self._import_rows.pop(file_id, None)
        self._drop_file_runs({tenant_id})
        return True

    async def imports_live(
        self, tenant_id: str, file_ids: Collection[str], now: datetime | None = None
    ) -> bool:
        """Whether every one of these is an import of the tenant's that is
        still there and not expired."""
        return set(file_ids) <= {f.id for f in self._live_imports(tenant_id, now)}

    def _drop_file_runs(self, tenant_ids: set[str]) -> None:
        """A stored run that read imported files holds references, amounts
        and dates from them: it goes when any file of its account does.
        One stored without the mark (by a release from before it) goes by
        the name of its check, where the store has been told the names."""
        named = set(self.file_checks())
        for run_id in [k for k, r in self._runs.items()
                       if (r.reads_files or r.name in named) and r.tenant_id in tenant_ids]:
            del self._runs[run_id]
        # And the decisions and suggestions on those checks' items, whose
        # notes and evidence may quote them.
        self._decisions = [d for d in self._decisions if not (
            d.tenant_id in tenant_ids and (d.reads_files or d.name in named))]
        self._suggestions = {k: x for k, x in self._suggestions.items() if not (
            x.tenant_id in tenant_ids and (x.reads_files or x.name in named))}
        # And the events made from them, wherever they were sent.
        self._events = {k: e for k, e in self._events.items() if not (
            e["merchant_id"] in tenant_ids and (e["reads_files"] or e["check_name"] in named))}
        self._prune_deliveries()

    async def import_rows(
        self, tenant_id: str, kind: str, *, since: date | None = None,
        until: date | None = None, after: tuple[date, str, int] | None = None,
        limit: int = 500, now: datetime | None = None, direction: str | None = None,
    ) -> list[dict]:
        """Mapped rows of one kind, oldest first, from files not expired.
        `after` is the (row date, file id, row) of the last row already read;
        `direction` "in" or "out" keeps rows whose amount is above or below 0."""
        out = []
        for f in self._live_imports(tenant_id, now):
            if f.kind != kind:
                continue
            for n, d, data in self._import_rows.get(f.id, []):
                key = (d, f.id, n)
                if (since and d < since) or (until and d > until) or (after and key <= after):
                    continue
                amount = data.get("amount_minor") or 0
                if (direction == "in" and amount <= 0) or (direction == "out" and amount >= 0):
                    continue
                out.append((key, {**data, "file_id": f.id, "row": n, "layout": f.layout}))
        out.sort(key=lambda kv: kv[0])
        return [row for _, row in out[:limit]]

    async def import_summary(
        self, tenant_id: str, now: datetime | None = None
    ) -> dict[str, dict]:
        """Per kind, what the tenant's live files cover: how many files and
        rows, and the first and last day of them."""
        out: dict[str, dict] = {}
        for f in self._live_imports(tenant_id, now):
            k = out.setdefault(f.kind, {"files": 0, "rows": 0, "first_date": None, "last_date": None})
            k["files"] += 1
            k["rows"] += f.row_count
            if f.first_date and (k["first_date"] is None or f.first_date < k["first_date"]):
                k["first_date"] = f.first_date
            if f.last_date and (k["last_date"] is None or f.last_date > k["last_date"]):
                k["last_date"] = f.last_date
        return out

    async def save_layout(self, tenant_id: str, name: str, mapping: dict) -> dict:
        """Create or replace a saved mapping by name."""
        if tenant_id not in self._tenants:
            raise KeyError(f"unknown tenant {tenant_id!r}")
        others = [k for k in self._layouts if k[0] == tenant_id and k[1] != name]
        if len(others) >= LAYOUTS_KEPT:
            raise ValueError(f"at most {LAYOUTS_KEPT} saved mappings; delete one first")
        now = datetime.now(UTC)
        old = self._layouts.get((tenant_id, name))
        rec = {"name": name, "kind": mapping["kind"], "mapping": dict(mapping),
               "created_at": old["created_at"] if old else now, "updated_at": now}
        self._layouts[(tenant_id, name)] = rec
        return dict(rec)

    async def list_layouts(self, tenant_id: str) -> list[dict]:
        return [dict(v) for k, v in sorted(self._layouts.items()) if k[0] == tenant_id]

    async def get_layout(self, tenant_id: str, name: str) -> dict | None:
        found = self._layouts.get((tenant_id, name))
        return dict(found) if found else None

    async def delete_layout(self, tenant_id: str, name: str) -> bool:
        return self._layouts.pop((tenant_id, name), None) is not None

    async def drop_expired_imports(self, tenant_id: str, now: datetime | None = None) -> int:
        """As PostgresStore: one tenant's expired files, and what quotes them."""
        now = now or datetime.now(UTC)
        expired = [f.id for f in self._imports.values() if f.tenant_id == tenant_id and f.expires_at <= now]
        for file_id in expired:
            del self._imports[file_id]
            self._import_rows.pop(file_id, None)
        if expired:
            self._drop_file_runs({tenant_id})
        return len(expired)

    async def sweep_imports(self, now: datetime | None = None) -> int:
        """Delete every tenant's expired files, their rows, and the stored
        runs of those tenants that read files."""
        now = now or datetime.now(UTC)
        gone = {k: f.tenant_id for k, f in self._imports.items() if f.expires_at <= now}
        for file_id in gone:
            del self._imports[file_id]
            self._import_rows.pop(file_id, None)
        self._drop_file_runs(set(gone.values()))
        return len(gone)

    # ── access log ──────────────────────────────────────────────────

    async def record_access(
        self, tenant_id: str, *, credential: str, ip: str, network: str, surface: str,
        target: str = "", at: datetime | None = None,
    ) -> Seen:
        at = at or datetime.now(UTC)
        mine = [r for r in self._access if r["tenant_id"] == tenant_id and r["credential"] == credential]
        seen = Seen(
            known_network=any(r["network"] == network and r["at"] > at - access_rules.NETWORK_MEMORY
                              for r in mine),
            first_seen=min((r["at"] for r in mine), default=None),
        )
        self._access.append({"tenant_id": tenant_id, "at": at, "credential": credential, "ip": ip,
                             "network": network, "surface": surface, "target": target})
        return seen

    async def access_entries(self, root_id: str, since: datetime, limit: int = 200) -> list[dict]:
        subtree = self._subtree(root_id)
        rows = [dict(r) for r in self._access if r["tenant_id"] in subtree and r["at"] >= since]
        return sorted(rows, key=lambda r: r["at"], reverse=True)[:limit]

    async def add_access_alert(
        self, tenant_id: str, *, kind: str, credential: str, detail: dict, at: datetime | None = None,
    ) -> dict:
        alert = {"id": f"alr_{uuid.uuid4().hex[:16]}", "tenant_id": tenant_id,
                 "at": at or datetime.now(UTC), "kind": kind, "credential": credential,
                 "detail": dict(detail), "mailed": False}
        self._alerts[alert["id"]] = alert
        return dict(alert)

    async def set_alert_mailed(self, tenant_id: str, alert_id: str) -> None:
        alert = self._alerts.get(alert_id)
        if alert is not None and alert["tenant_id"] == tenant_id:
            alert["mailed"] = True

    async def access_alerts(self, root_id: str, since: datetime) -> list[dict]:
        subtree = self._subtree(root_id)
        rows = [dict(a) for a in self._alerts.values() if a["tenant_id"] in subtree and a["at"] >= since]
        return sorted(rows, key=lambda a: a["at"], reverse=True)

    async def volume_spikes(
        self, now: datetime | None = None, *, floor: int = access_rules.VOLUME_FLOOR,
        factor: int = access_rules.VOLUME_FACTOR,
    ) -> list[dict]:
        now = now or datetime.now(UTC)
        hour = timedelta(hours=1)
        recent: dict[tuple[str, str], int] = {}
        hours: dict[tuple[str, str, datetime], int] = {}
        for r in self._access:
            if not access_rules.is_key(r["credential"]):
                continue
            pair = (r["tenant_id"], r["credential"])
            if now - hour < r["at"] <= now:
                recent[pair] = recent.get(pair, 0) + 1
            elif now - hour - access_rules.VOLUME_WEEK < r["at"] <= now - hour:
                bucket = (*pair, r["at"].replace(minute=0, second=0, microsecond=0))
                hours[bucket] = hours.get(bucket, 0) + 1
        quiet = {(a["tenant_id"], a["credential"]) for a in self._alerts.values()
                 if a["kind"] == "volume" and a["at"] > now - access_rules.VOLUME_QUIET}
        out = []
        for (tenant_id, credential), n in sorted(recent.items()):
            busiest = max((c for (t, k, _), c in hours.items() if (t, k) == (tenant_id, credential)),
                          default=0)
            if n >= floor and n > factor * busiest and (tenant_id, credential) not in quiet:
                out.append({"tenant_id": tenant_id, "credential": credential,
                            "requests": n, "busiest": busiest})
        return out

    # ── the daily check's settings ────────────────────────────────────

    async def get_notify(self, tenant_id: str) -> dict:
        return {**NOTIFY_DEFAULTS, **self._notify.get(tenant_id, {})}

    async def set_notify(
        self, tenant_id: str, *, daily_checks: bool | None = None, finding_emails: bool | None = None,
        aging_days: int | None = None, large_amount: int | None = None,
    ) -> dict:
        if tenant_id not in self._tenants:
            raise KeyError(f"unknown tenant {tenant_id!r}")
        row = {**NOTIFY_DEFAULTS, **self._notify.get(tenant_id, {})}
        for name, value in (("daily_checks", daily_checks), ("finding_emails", finding_emails),
                            ("aging_days", aging_days), ("large_amount", large_amount)):
            if value is not None:
                row[name] = value
        self._notify[tenant_id] = row
        return dict(row)

    async def mail_told(self, tenant_ids: list[str]) -> dict[str, dict]:
        return {t: json.loads(self._mail_told[t]) for t in tenant_ids if t in self._mail_told}

    async def set_mail_told(self, tenant_id: str, record: dict) -> None:
        if tenant_id not in self._tenants:
            raise KeyError(f"unknown tenant {tenant_id!r}")
        self._mail_told[tenant_id] = json.dumps(record)

    async def notify_token(self, tenant_id: str) -> str:
        if tenant_id not in self._tenants:
            raise KeyError(f"unknown tenant {tenant_id!r}")
        row = dict(self._notify.get(tenant_id, NOTIFY_DEFAULTS))
        row["unsubscribe_token"] = row["unsubscribe_token"] or new_unsubscribe_token(tenant_id)
        self._notify[tenant_id] = row
        return row["unsubscribe_token"]

    async def notify_mailed(self, tenant_id: str, at: datetime | None) -> None:
        if tenant_id not in self._tenants:
            raise KeyError(f"unknown tenant {tenant_id!r}")
        self._notify[tenant_id] = {**self._notify.get(tenant_id, NOTIFY_DEFAULTS), "mailed_at": at}

    # ── the daily check's own record ──────────────────────────────────

    async def daily_checks(self, tenant_ids: list[str]) -> dict[str, DailyCheck]:
        return {t: self._daily[t] for t in tenant_ids if t in self._daily}

    async def claim_daily_check(self, tenant_id: str, at: datetime) -> None:
        if tenant_id not in self._tenants:
            raise KeyError(f"unknown tenant {tenant_id!r}")
        self._daily[tenant_id] = DailyCheck(tenant_id=tenant_id, checked_at=at)

    async def sweep_access(self, now: datetime | None = None) -> int:
        now = now or datetime.now(UTC)
        before = len(self._access)
        self._access = [r for r in self._access if r["at"] >= now - access_rules.RETENTION]
        self._alerts = {k: v for k, v in self._alerts.items()
                        if v["at"] >= now - access_rules.ALERT_RETENTION}
        return before - len(self._access)


    # ── webhooks ────────────────────────────────────────────────────

    def _prune_deliveries(self) -> None:
        self._deliveries = {k: d for k, d in self._deliveries.items()
                            if k[0] in self._endpoints and k[1] in self._events}

    def _endpoint(self, e: dict) -> WebhookEndpoint:
        pending = sum(1 for (ep, _), d in self._deliveries.items() if ep == e["id"] and d["state"] == "pending")
        return WebhookEndpoint(
            id=e["id"], tenant_id=e["tenant_id"], url=e["url"], hint=e["hint"], created_at=e["created_at"],
            created_by=e["created_by"], api_version=e["api_version"], disabled_at=e["disabled_at"],
            disabled_why=e["disabled_why"], failing_since=e["failing_since"], last_ok_at=e["last_ok_at"],
            pending=pending)

    def _open_secret(self, e: dict) -> str:
        sealed = e["sealed"]
        return open_sealed(self._master.unwrap(sealed.wrapped_key), sealed.ciphertext, aad=sealed.aad).decode()

    async def add_webhook_endpoint(
        self, tenant_id: str, *, url: str, secret: str, created_by: str, at: datetime, api_version: str,
    ) -> WebhookEndpoint:
        if versions.in_effect(api_version) is None:
            raise ValueError(f"not a version: {api_version!r}")
        if tenant_id not in self._tenants:
            raise KeyError(f"unknown tenant {tenant_id!r}")
        if sum(1 for e in self._endpoints.values() if e["tenant_id"] == tenant_id) >= WEBHOOK_ENDPOINTS_MAX:
            raise EndpointsFull(tenant_id)
        endpoint_id = f"whe_{uuid.uuid4().hex[:16]}"
        data_key = new_key()
        record = SealedCredential(tenant_id=tenant_id, connector="webhook", field_name=endpoint_id,
                                  ciphertext=b"", wrapped_key=b"", key_id=self._master.key_id)
        sealed = SealedCredential(
            tenant_id=tenant_id, connector="webhook", field_name=endpoint_id,
            ciphertext=seal(data_key, secret.encode(), aad=record.aad),
            wrapped_key=self._master.wrap(data_key), key_id=self._master.key_id)
        self._endpoints[endpoint_id] = {
            "id": endpoint_id, "tenant_id": tenant_id, "url": url, "sealed": sealed, "hint": secret[:10],
            "created_at": at, "created_by": created_by, "api_version": api_version, "disabled_at": None,
            "disabled_why": None, "failing_since": None, "last_ok_at": None}
        return self._endpoint(self._endpoints[endpoint_id])

    async def webhook_endpoints(self, tenant_ids: list[str], *, enabled_only: bool = False) -> list[WebhookEndpoint]:
        wanted = set(tenant_ids)
        found = [e for e in self._endpoints.values()
                 if e["tenant_id"] in wanted and not (enabled_only and e["disabled_at"] is not None)]
        return [self._endpoint(e) for e in sorted(found, key=lambda e: (e["created_at"], e["id"]))]

    async def delete_webhook_endpoint(self, tenant_id: str, endpoint_id: str) -> bool:
        e = self._endpoints.get(endpoint_id)
        if e is None or e["tenant_id"] != tenant_id:
            return False
        del self._endpoints[endpoint_id]
        self._prune_deliveries()
        return True

    async def enable_webhook_endpoint(self, tenant_id: str, endpoint_id: str) -> WebhookEndpoint | None:
        e = self._endpoints.get(endpoint_id)
        if e is None or e["tenant_id"] != tenant_id:
            return None
        e.update(disabled_at=None, disabled_why=None, failing_since=None)
        return self._endpoint(e)

    async def disable_webhook_endpoint(self, tenant_id: str, endpoint_id: str, at: datetime, why: str) -> bool:
        e = self._endpoints.get(endpoint_id)
        if e is None or e["tenant_id"] != tenant_id or e["disabled_at"] is not None:
            return False
        e.update(disabled_at=at, disabled_why=why)
        for (ep, _), d in self._deliveries.items():
            if ep == endpoint_id and d["state"] == "pending":
                d.update(state="failed", next_at=None, claimed_until=None)
        return True

    async def webhook_secret(self, tenant_id: str, endpoint_id: str) -> tuple[str, str, str] | None:
        e = self._endpoints.get(endpoint_id)
        if e is None or e["tenant_id"] != tenant_id:
            return None
        return e["url"], self._open_secret(e), e["api_version"]

    async def add_webhook_events(self, merchant_id: str, run_id: str | None, events: list[dict],
                                 at: datetime) -> int:
        if not events or (run_id is not None and run_id not in self._runs):
            return 0
        for ev in events:
            self._events[ev["id"]] = {**ev, "merchant_id": merchant_id, "run_id": run_id, "created_at": at}
            for e in self._endpoints.values():
                if e["tenant_id"] == ev["tenant_id"] and e["disabled_at"] is None:
                    self._deliveries[(e["id"], ev["id"])] = {
                        "tenant_id": ev["tenant_id"], "event_at": at, "state": "pending", "attempts": 0,
                        "next_at": at, "claimed_until": None, "last_at": None, "last_status": None,
                        "last_error": None}
        return len(events)

    def _due(self, d: dict, now: datetime) -> bool:
        return (d["state"] == "pending" and d["next_at"] is not None and d["next_at"] <= now
                and (d["claimed_until"] is None or d["claimed_until"] < now))

    async def webhook_due(self, now: datetime, limit: int = 100) -> list[str]:
        out: list[str] = []
        for (ep, _), d in sorted(self._deliveries.items(), key=lambda kv: kv[1]["next_at"] or now):
            e = self._endpoints.get(ep)
            if e is not None and e["disabled_at"] is None and self._due(d, now) and d["tenant_id"] not in out:
                out.append(d["tenant_id"])
        return out[:limit]

    async def claim_webhooks(self, tenant_id: str, now: datetime, until: datetime, limit: int, *,
                             per_address: int | None = None, skip: Collection[str] = ()) -> list[WebhookClaim]:
        ranked = sorted(((k, d) for k, d in self._deliveries.items()
                         if d["tenant_id"] == tenant_id and self._due(d, now) and k[0] not in skip
                         and self._endpoints[k[0]]["disabled_at"] is None),
                        key=lambda kv: (kv[1]["next_at"], kv[1]["event_at"], kv[0][1]))
        taken: dict[str, int] = {}
        due = []
        for k, d in ranked:
            if per_address is not None and taken.get(k[0], 0) >= per_address:
                continue
            taken[k[0]] = taken.get(k[0], 0) + 1
            due.append((k, d))
        due = due[:limit]
        out = []
        for (ep, ev), d in due:
            d["claimed_until"] = until
            e = self._endpoints[ep]
            out.append(WebhookClaim(endpoint_id=ep, event_id=ev, tenant_id=tenant_id, url=e["url"],
                                    secret=self._open_secret(e), body=self._events[ev]["body"],
                                    attempts=d["attempts"], event_at=d["event_at"],
                                    api_version=e["api_version"]))
        return out

    async def release_webhooks(self, tenant_id: str, deliveries: list[tuple[str, str]]) -> None:
        for k in deliveries:
            d = self._deliveries.get(k)
            if d is not None and d["tenant_id"] == tenant_id and d["state"] == "pending":
                d["claimed_until"] = None

    async def webhook_delivered(self, tenant_id: str, endpoint_id: str, event_id: str, *,
                                at: datetime, status: int) -> None:
        d = self._deliveries.get((endpoint_id, event_id))
        if d is None or d["tenant_id"] != tenant_id:
            return
        d.update(state="delivered", attempts=d["attempts"] + 1, next_at=None, claimed_until=None,
                 last_at=at, last_status=status, last_error=None)
        e = self._endpoints.get(endpoint_id)
        if e is not None:
            e.update(last_ok_at=at, failing_since=None)

    async def webhook_failed(
        self, tenant_id: str, endpoint_id: str, event_id: str, *, at: datetime, status: int | None,
        error: str | None, next_at: datetime | None, hold_until: datetime | None,
    ) -> datetime | None:
        d = self._deliveries.get((endpoint_id, event_id))
        e = self._endpoints.get(endpoint_id)
        if d is None or e is None or d["tenant_id"] != tenant_id:
            return None
        d.update(state="pending" if next_at is not None else "failed", attempts=d["attempts"] + 1,
                 next_at=next_at, claimed_until=None, last_at=at, last_status=status, last_error=error)
        if e["failing_since"] is None:
            e["failing_since"] = at
        if hold_until is not None:
            for (ep, ev), other in self._deliveries.items():
                if ep == endpoint_id and ev != event_id and other["state"] == "pending":
                    other.update(next_at=max(other["next_at"] or hold_until, hold_until), claimed_until=None)
        return e["failing_since"]

    async def webhook_events(self, tenant_id: str, *, after: str | None, since: datetime,
                             limit: int, types: Collection[str] | None = None) -> list[WebhookEvent]:
        mine = sorted((e for e in self._events.values()
                       if e["tenant_id"] == tenant_id and e["created_at"] >= since
                       and (types is None or e["type"] in types)),
                      key=lambda e: (e["created_at"], e["id"]))
        if after is not None:
            cursor = self._events.get(after)
            if cursor is None or cursor["tenant_id"] != tenant_id:
                return []
            mine = [e for e in mine if (e["created_at"], e["id"]) > (cursor["created_at"], cursor["id"])]
        out = []
        for e in mine[:limit]:
            sent = tuple(
                {"endpoint_id": ep, "state": d["state"], "attempts": d["attempts"], "last_status": d["last_status"],
                 "last_at": d["last_at"], "next_at": d["next_at"]}
                for (ep, ev), d in sorted(self._deliveries.items()) if ev == e["id"])
            out.append(WebhookEvent(id=e["id"], tenant_id=e["tenant_id"], merchant_id=e["merchant_id"],
                                    type=e["type"], created_at=e["created_at"], body=e["body"], deliveries=sent))
        return out

    async def sweep_webhooks(self, before: datetime) -> int:
        old = [k for k, e in self._events.items() if e["created_at"] < before]
        for k in old:
            del self._events[k]
        self._prune_deliveries()
        return len(old)

async def resolver_for(store: Store, tenant_id: str, connectors=None, *, sample: bool = False):
    """Load a tenant's credentials, then return a synchronous resolver.

    `sample` (a sandbox: the caller passes `tenant.sandbox`): no credential
    is loaded, since a sandbox holds none, and the resolver is marked so
    that Shopify, PayPal and Stripe read a sample store's week instead of
    the rails (okwan_recon.sample, read in fetch_side). A caller that does
    not pass it fails as a sandbox always did: no credential.

    The SDK calls a CredentialResolver synchronously deep inside
    fetch_rows, and reachability checks cannot await at all. So the
    credentials are fetched once here and the returned closure reads from
    a plain dict — which is the seam fetch_rows, the query session and the
    reconciliation runner already expect, unchanged.

    Loading up front also bounds the exposure: plaintext exists for the
    life of one request rather than being fetchable at arbitrary depth.
    """
    from okwan_core import all_connectors

    # Every field a connection may hold, the optional ones a Connect flow
    # writes among them (a refresh token), so a run can renew what it holds.
    wanted = {c.name: c.auth.stored_fields for c in connectors or all_connectors()}
    loaded: dict[tuple[str, str], str] = {} if sample else {
        (connector, field): value
        for connector, creds in (await store.credentials_many(tenant_id, wanted)).items()
        for field, value in creds.items()
    }

    def resolve(connector_name: str, fields: tuple[str, ...]) -> dict[str, str]:
        return {f: loaded.get((connector_name, f), "") for f in fields}

    # Who the resolver answers for, so a connector over Okwan's own store
    # (`files`) reads this tenant's data and no other (Connector.context).
    resolve.tenant_id = tenant_id  # type: ignore[attr-defined]
    resolve.sample = sample  # type: ignore[attr-defined]
    return resolve


def _stampable(parent_id: str | None, api_version: str | None) -> None:
    """A version is stamped on an account only: a merchant always takes its
    account's. The stamp is a day the version list can read (in_effect)."""
    if api_version is None:
        return
    if parent_id is not None:
        raise ValueError("a merchant takes its account's version")
    if versions.in_effect(api_version) is None:
        raise ValueError(f"not a version: {api_version!r}")


#: A sandbox's name: nothing of its account's, which for a self-serve
#: account is its sign-in address, reaches a test key.
SANDBOX_NAME = "Sandbox"

#: Why a sandbox holds no rail credential.
NO_RAILS = ("The sandbox reads its sample files and holds no rail credentials: connect rails on your live "
            "account.")


def _sandboxable(account: Tenant) -> None:
    """Only a live account has a sandbox: not a merchant, not a sandbox."""
    if account.sandbox:
        raise SandboxRefused("this is the sandbox; its account makes it")
    if account.parent_id is not None:
        raise SandboxRefused("the sandbox is the account's, not a merchant's")
