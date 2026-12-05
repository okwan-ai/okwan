"""One order ledger against every rail that collects for it.

Each two-sided declaration answers "was this order paid on this rail?".
No single one can answer "was it paid once?" — an order collected on
both Stripe and PayPal is a clean match on each. This folds several
declarations sharing a left side into one verdict per order.

The fold is a declaration like any other: `AcrossRails` produces an MCP
tool, a REST route and a DuckDB view, with no per-fold code.
"""
from __future__ import annotations

import asyncio
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from pydantic import Field, field_validator

from .coverage import Coverage
from .declaration import ExactRef, Frozen, Reconciliation
from .engine import ReconResult, _figure, _ref_key, match
from .fetch import CredentialResolver, env_credentials, fetch_side
from .paths import dig

Row = dict[str, Any]

#: Per-order outcomes, in the order they are decided.
OUTCOMES = (
    "collected_twice",
    "split_tender",
    "collected_inconsistent",
    "collected",
    "unverifiable",
    "uncollected",
)

#: Worst first, how every surface lists orders: the money findings, then
#: what could not be read, then the clean outcomes.
DISPLAY_ORDER = (
    "collected_twice",
    "collected_inconsistent",
    "uncollected",
    "unverifiable",
    "split_tender",
    "collected",
)


class Rail(Frozen):
    """One member declaration and where its rail states what it took."""

    reconciliation: str = Field(description="Name of a registered Reconciliation")
    collected: str = Field(
        description=(
            "Gross amount the rail collected, minor units, on its rows. Gross "
            "because fees and refunds are each rail's own business; the "
            "question here is how much was taken for the order."
        )
    )
    currency: str = "currency"


class AcrossRails(Frozen):
    name: str
    title: str | None = None
    description: str = ""
    rails: list[Rail] = Field(min_length=2)
    ledger_total: str = Field(
        description=(
            "The full order total on the ledger row, minor units. Not what the "
            "ledger says it received: a ledger only sees its own checkout, so "
            "it cannot know a second rail collected too."
        )
    )
    ledger_currency: str = "currency"
    ledger_received: str | None = Field(
        default=None,
        description=(
            "What the ledger says it received for the order by every tender, "
            "before refunds, minor units. A rail that took less than the "
            "total was not short by what the ledger received beyond that "
            "rail: a gift card or store credit, which no rail reads. None: "
            "no allowance is made"
        ),
    )
    ledger_refunded: str | None = Field(
        default=None,
        description=(
            "What the ledger says was refunded on the order, minor units. A "
            "rail keeps the gross it took when money is paid back (the refund "
            "is a row of its own), while the order's total can fall with a "
            "return. A rail that took more than the total, by no more than "
            "this, gave the difference back. None: no allowance is made"
        ),
    )
    tolerance_bps: int = Field(
        default=100,
        ge=0,
        le=10_000,
        description=(
            "How near each of two rails' collections must be to the order "
            "total to count as the full total, in basis points of it, to "
            "tell a duplicate from a split. Integer arithmetic only. One "
            "rail is compared exactly: an order sends one rail its total, so "
            "any gap there is money"
        ),
    )

    @field_validator("name")
    @classmethod
    def _slug(cls, v: str) -> str:
        if not re.fullmatch(r"[a-z][a-z0-9_]*", v):
            raise ValueError("name must be lower_snake_case")
        return v

    @property
    def display_title(self) -> str:
        return self.title or f"Across {self.name.replace('_', ' ')}"

    @property
    def tool_name(self) -> str:
        return f"reconcile_across_{self.name}"

    @property
    def view_name(self) -> str:
        return f"recon.across_{self.name}"

    @property
    def rest_path(self) -> str:
        return f"/v1/reconciliations/across/{self.name}"

    def members(self) -> list[Reconciliation]:
        from .registry import get

        return [get(r.reconciliation) for r in self.rails]

    def validate_against_registry(self) -> None:
        """Every member resolves, is itself valid, and reads the same
        ledger the same way — otherwise "the same order" means nothing
        across them. Named paths must be fields the schemas produce."""
        from okwan_core import get as get_connector

        from .registry import get

        members: list[Reconciliation] = []
        for rail in self.rails:
            try:
                spec = get(rail.reconciliation)
            except KeyError:
                raise ValueError(
                    f"{self.name}: unknown reconciliation {rail.reconciliation!r}"
                ) from None
            spec.validate_against_registry()
            members.append(spec)

        first = members[0]
        for spec in members[1:]:
            if spec.left != first.left:
                raise ValueError(
                    f"{self.name}: {spec.name} reads {spec.left.qualified} with "
                    f"{spec.left.params}, but {first.name} reads "
                    f"{first.left.qualified} with {first.left.params}"
                )
            if spec.lookback != first.lookback:
                raise ValueError(
                    f"{self.name}: {spec.name} looks back {spec.lookback}, "
                    f"{first.name} {first.lookback}; the ledger is read once"
                )

        def fields(ref) -> set[str]:
            schema = get_connector(ref.connector).resources[ref.resource].schema
            return set(schema.model_fields) | set(schema.model_computed_fields)

        if self.ledger_total not in fields(first.left):
            raise ValueError(
                f"{self.name}: ledger has no field {self.ledger_total!r}"
            )
        for named in (self.ledger_received, self.ledger_refunded):
            if named is not None and named not in fields(first.left):
                raise ValueError(f"{self.name}: ledger has no field {named!r}")
        for rail, spec in zip(self.rails, members, strict=True):
            if rail.collected not in fields(spec.right):
                raise ValueError(
                    f"{self.name}: {spec.right.qualified} has no field "
                    f"{rail.collected!r}"
                )


# ── result ──────────────────────────────────────────────────────────

@dataclass(slots=True)
class RailVerdict:
    """What one rail said about one order."""

    rail: str
    reconciliation: str
    #: matched · unmatched · ambiguous · unverifiable
    status: str
    collected_minor: int | None = None
    currency: str | None = None
    discrepancy_minor: int | None = None
    explained_by: str | None = None
    reason: str | None = None
    record: Row | None = None
    candidates: int = 0
    #: How this rail's verdict was reached (E4); references and amounts.
    evidence: dict[str, Any] | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "rail": self.rail,
            "reconciliation": self.reconciliation,
            "status": self.status,
            "collected_minor": self.collected_minor,
            "currency": self.currency,
            "discrepancy_minor": self.discrepancy_minor,
            "explained_by": self.explained_by,
            "reason": self.reason,
            "candidates": self.candidates,
            "evidence": self.evidence,
            "record": self.record,
        }


@dataclass(slots=True)
class OrderVerdict:
    order: Row
    outcome: str
    order_total_minor: int | None
    rails: list[RailVerdict]
    reason: str | None = None

    @property
    def collected_on(self) -> list[str]:
        return [r.rail for r in self.rails if r.status == "matched"]

    @property
    def collected_minor(self) -> int | None:
        amounts = [r.collected_minor for r in self.rails if r.status == "matched"]
        if not amounts or any(a is None for a in amounts):
            return None
        return sum(a for a in amounts if a is not None)

    @property
    def unverified_rails(self) -> list[str]:
        """Rails that could not rule this order in or out. On a collected
        order these are why a second collection cannot be excluded."""
        return [r.rail for r in self.rails if r.status in ("unverifiable", "ambiguous")]


@dataclass(slots=True)
class AcrossResult:
    name: str
    orders: list[OrderVerdict] = field(default_factory=list)
    ledger_coverage: Coverage | None = None
    #: Each member's own result, for what the fold does not cover: rail
    #: records with no order on the ledger.
    members: dict[str, ReconResult] = field(default_factory=dict)

    @property
    def summary(self) -> dict[str, Any]:
        counts = {o: 0 for o in OUTCOMES}
        for v in self.orders:
            counts[v.outcome] += 1
        twice = [v for v in self.orders if v.outcome == "collected_twice"]
        return {
            "reconciliation": self.name,
            "orders": len(self.orders),
            **counts,
            # The orders taken twice, at their order totals, and what was
            # taken beyond those totals — the figure owed back.
            "collected_twice_minor": sum(v.order_total_minor or 0 for v in twice),
            "overcollected_minor": sum(
                (v.collected_minor or 0) - (v.order_total_minor or 0) for v in twice
            ),
            # Orders paid exactly once, in full: on one rail, or split across
            # rails to the total. Withheld while any order is unverifiable,
            # as the engine's match_rate is: an unread order is evidence of
            # nothing, and counting it either way states more than was read.
            "match_rate": (
                None if counts["unverifiable"]
                else round((counts["collected"] + counts["split_tender"]) / len(self.orders), 4)
                if self.orders
                else 0.0
            ),
            "ledger_coverage": (
                self.ledger_coverage.as_dict() if self.ledger_coverage else None
            ),
            "rails": {
                name: {
                    "coverage": (
                        r.right_coverage.as_dict() if r.right_coverage else None
                    ),
                    # Rail records with no order: outside the per-order fold.
                    "unmatched_right": len(r.unmatched_right),
                    "unverifiable_right": len(r.unverifiable_right),
                }
                for name, r in self.members.items()
            },
        }

    def rows(self) -> list[Row]:
        return [
            {
                "outcome": v.outcome,
                "order": v.order,
                "order_total_minor": v.order_total_minor,
                "collected_minor": v.collected_minor,
                "collected_on": v.collected_on,
                "unverified_rails": v.unverified_rails,
                "reason": v.reason,
                "rails": [r.as_dict() for r in v.rails],
            }
            for v in self.orders
        ]

    def trimmed_rows(
        self, ledger_currency: str = "currency", limit: int | None = None
    ) -> list[Row]:
        """The rows a page renders and nothing else, worst outcome first and
        the largest order first within one, cut at `limit`. This is the
        shape that is stored and the shape the dashboard consumes; the
        trimming is defined here, once, next to the summary, so no surface
        keeps its own copy of what a customer's record may not carry."""
        rank = {o: i for i, o in enumerate(DISPLAY_ORDER)}
        verdicts = sorted(
            self.orders,
            key=lambda v: (rank.get(v.outcome, len(rank)), -(v.order_total_minor or 0)),
        )
        if limit is not None:
            verdicts = verdicts[:limit]
        return [trim_verdict(v, ledger_currency) for v in verdicts]


def order_ref(order: Row) -> str | None:
    """The ledger row's human reference: Shopify's `name` ("#1002"), else
    an id. Never the row itself."""
    if not isinstance(order, dict):
        return None
    for key in ("name", "id", "order_number", "reference"):
        value = order.get(key)
        if value not in (None, ""):
            return str(value)
    return None


def order_day(order: Row) -> str | None:
    """The day the ledger row was placed (`created_at`, as Shopify gives
    it), as YYYY-MM-DD, or None. A day, never the time or the record."""
    value = order.get("created_at") if isinstance(order, dict) else None
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}([T ].*)?", value):
        return None
    return value[:10]


def trim_verdict(v: OrderVerdict, ledger_currency: str = "currency") -> Row:
    """One order's verdict without its records: outcome, reference,
    currency, totals, what each rail took and said, the reason. A rail
    record (and anything on it: a customer's email, a payer id, a card
    fingerprint) never leaves the process this way."""
    return {
        "outcome": v.outcome,
        "order": {
            "ref": order_ref(v.order),
            "currency": _cur(dig(v.order, ledger_currency)),
            "on": order_day(v.order),
        },
        "order_total_minor": v.order_total_minor,
        "collected_minor": v.collected_minor,
        "collected_on": v.collected_on,
        "unverified_rails": v.unverified_rails,
        "reason": v.reason,
        "rails": [
            {
                "rail": r.rail,
                "reconciliation": r.reconciliation,
                "status": r.status,
                "collected_minor": r.collected_minor,
                "currency": r.currency,
                "discrepancy_minor": r.discrepancy_minor,
                "explained_by": r.explained_by,
                "reason": r.reason,
                "evidence": r.evidence,
            }
            for r in v.rails
        ],
    }


# ── fold ────────────────────────────────────────────────────────────

def _verdicts(
    spec: Reconciliation, rail: Rail, result: ReconResult
) -> dict[int, RailVerdict]:
    """This rail's verdict on every ledger row, keyed by row identity.

    The ledger is fetched once and shared, so the same dict is the left
    record in every member's result.
    """
    name = spec.right.connector
    out: dict[int, RailVerdict] = {}
    # What this rail read: the proof behind "not on this rail".
    looked = {"counterpart": result.right_coverage.as_dict()} if result.right_coverage else None
    others = _same_reference(spec, result)
    for p in result.matched:
        currency = _cur(p.value("right", rail.currency))
        taken, parts = _taken(_int(p.value("right", rail.collected)), currency, rail, others(p))
        evidence = p.evidence
        if len(parts) > 1:
            evidence = {**evidence, "collected": {"records": len(parts), "amounts_minor": parts}}
        out[id(p.left)] = RailVerdict(
            rail=name, reconciliation=spec.name, status="matched",
            collected_minor=taken, currency=currency,
            discrepancy_minor=p.discrepancy_minor, explained_by=p.explained_by,
            record=p.right, evidence=evidence,
        )
    for a in result.ambiguous:
        out[id(a.left)] = RailVerdict(
            rail=name, reconciliation=spec.name, status="ambiguous",
            candidates=len(a.candidates),
            # More than were listed, or a rule that stopped (engine, E7): the
            # engine's own words, not a count that would understate it.
            reason=(f"{a.reason} (on {name})" if a.more and a.reason
                    else f"{len(a.candidates)} equal candidates on {name}; none identifiable"),
        )
    for u in result.unverifiable_left:
        out[id(u.record)] = RailVerdict(
            rail=name, reconciliation=spec.name, status="unverifiable", reason=u.reason,
            evidence=looked,
        )
    for r in result.unmatched_left:
        out[id(r)] = RailVerdict(rail=name, reconciliation=spec.name, status="unmatched",
                                 evidence=looked)
    return out


def _same_reference(spec: Reconciliation, result: ReconResult) -> Callable[[Any], list[Row]]:
    """The rail's other records carrying a matched order's reference.

    An exact reference pairs an order with one record, the first unclaimed
    one carrying it. A rail can hold more for the same order: a balance
    collected after the order was edited up, a part payment, a second
    charge, a refund. Those are left over by the pairing, and found here
    by the same reference, compared as the rule compares it."""
    rules = [k for k in spec.keys if isinstance(k, ExactRef)]
    index: dict[tuple[str, str, str], list[Row]] = {}
    for rule in rules:
        for r in result.unmatched_right:
            key = _ref_key(dig(r, rule.right), rule.case_sensitive)
            if key is not None:
                index.setdefault((rule.left, rule.right, key), []).append(r)

    def others(pair) -> list[Row]:
        on = (pair.evidence or {}).get("key") or {}
        rule = next((k for k in rules if (k.left, k.right) == (on.get("left"), on.get("right"))), None)
        if rule is None:
            return []
        key = _ref_key(on.get("value"), rule.case_sensitive)
        return index.get((rule.left, rule.right, key), []) if key is not None else []

    return others


def _taken(
    own: int | None, currency: str | None, rail: Rail, others: list[Row]
) -> tuple[int | None, list[int]]:
    """What the rail took for the order: every payment it holds under the
    order's reference in the matched record's currency, summed. A refund
    or reversal (nothing taken, or less than nothing) is not a payment and
    is not counted; with no payment at all, the matched record's own
    figure stands. Each payment counted is returned with the sum."""
    if own is None:
        return None, []
    amounts = [own] + [
        a for r in others
        if _cur(dig(r, rail.currency)) == currency and (a := _int(dig(r, rail.collected))) is not None
    ]
    paid = [a for a in amounts if a > 0]
    return (sum(paid), paid) if paid else (own, [own])


def fold(
    spec: AcrossRails,
    ledger: list[Row],
    results: list[tuple[Reconciliation, Rail, ReconResult]],
    ledger_coverage: Coverage | None = None,
) -> AcrossResult:
    """One verdict per order. Pure: no transport, no registry."""
    per_rail = [_verdicts(s, rail, r) for s, rail, r in results]
    out = AcrossResult(
        name=spec.name,
        ledger_coverage=ledger_coverage,
        members={s.name: r for s, _, r in results},
    )
    for order in ledger:
        rails = [v[id(order)] for v in per_rail if id(order) in v]
        out.orders.append(_decide(spec, order, rails))
    return out


def _decide(spec: AcrossRails, order: Row, rails: list[RailVerdict]) -> OrderVerdict:
    total = _int(dig(order, spec.ledger_total))
    matched = [r for r in rails if r.status == "matched"]

    def verdict(outcome: str, reason: str | None = None) -> OrderVerdict:
        return OrderVerdict(order, outcome, total, rails, reason)

    # A match is positive evidence, whatever another rail could not read.
    if len(matched) == 1:
        return _classify_one(spec, order, total, matched[0], verdict)
    if len(matched) > 1:
        return _classify_multi(spec, order, total, matched, verdict)

    # No rail has it. "Uncollected" needs every rail to have looked.
    unread = [r for r in rails if r.status in ("unverifiable", "ambiguous")]
    if unread or len(rails) < len(spec.rails):
        reasons = [f"{r.rail}: {r.reason}" for r in unread]
        return verdict("unverifiable", "; ".join(reasons) or "a rail did not report")
    return verdict("uncollected")


def _near(spec: AcrossRails, x: int, total: int) -> bool:
    """Within the declared tolerance of the order total. Integers only."""
    return abs(x - total) * 10_000 <= spec.tolerance_bps * abs(total)


def _classify_one(spec, order, total, rail: RailVerdict, verdict) -> OrderVerdict:
    """One rail took it; whether in full is what the amounts say, compared
    exactly (an order sends one rail its total, so any gap is money). A gap
    that can be stated in money is a finding: the rail took less than the
    order, beyond what the ledger received by a tender no rail reads (a
    gift card), or more, beyond what the order has refunded (a return
    lowers the total while the rail keeps the gross it took). A gap that
    cannot be stated, because an amount or a currency is missing or the
    currencies differ, is no evidence of one: the order stays collected
    and says why its amounts were not compared. A rail holding no payment
    for the order, only a refund or a reversal, did not show it was paid:
    its payment is outside what was read."""
    taken = rail.collected_minor
    if total is None or taken is None:
        return verdict(
            "collected",
            f"amount missing: {rail.rail} {taken} against an order total of {total}; not compared",
        )
    order_cur = _cur(dig(order, spec.ledger_currency))
    if not rail.currency or rail.currency != order_cur:
        return verdict(
            "collected",
            f"{rail.rail} took it in {rail.currency or 'no stated currency'}, the order is in "
            f"{order_cur or 'no stated currency'}; not compared",
        )
    if taken == total:
        return verdict("collected")
    if taken <= 0:
        return verdict(
            "unverifiable",
            f"{rail.rail}: holds no payment for it in what was read, only {taken}",
        )
    if taken < total:
        received = _ledger(order, spec.ledger_received)
        elsewhere = max(received - taken, 0) if received is not None else 0
        short = total - taken - elsewhere
        if short <= 0:
            return verdict(
                "collected",
                f"{rail.rail} {taken} against an order total of {total}; the ledger received "
                f"{received}, the other {total - taken} by a tender no rail reads",
            )
        return verdict(
            "collected_inconsistent",
            f"{rail.rail} {taken} against an order total of {total}: {short} short"
            + (f", after {elsewhere} received by a tender no rail reads" if elsewhere else ""),
        )
    refunded = max(_ledger(order, spec.ledger_refunded) or 0, 0)
    if refunded and taken - total <= refunded:
        return verdict(
            "collected",
            f"{rail.rail} {taken} against an order total of {total} after {refunded} refunded",
        )
    return verdict(
        "collected_inconsistent",
        f"{rail.rail} {taken} against an order total of {total}: {taken - total} over, "
        + (f"{refunded} refunded" if refunded else "nothing refunded"),
    )


def _ledger(order: Row, path: str | None) -> int | None:
    """A figure the declaration names on the ledger row, if it names one."""
    return _int(dig(order, path)) if path else None


def _classify_multi(spec, order, total, matched, verdict) -> OrderVerdict:
    amounts = [r.collected_minor for r in matched]
    listed = ", ".join(f"{r.rail} {r.collected_minor}" for r in matched)
    if total is None or any(a is None for a in amounts):
        return verdict("collected_inconsistent", f"amount missing: {listed}")
    order_cur = _cur(dig(order, spec.ledger_currency))
    if any(r.currency != order_cur for r in matched):
        return verdict(
            "collected_inconsistent",
            f"currencies differ from the order's {order_cur}: "
            + ", ".join(f"{r.rail} {r.currency}" for r in matched),
        )

    def near(x: int) -> bool:
        return _near(spec, x, total)

    if all(near(a) for a in amounts):
        return verdict("collected_twice", f"each rail took the full total: {listed}")
    if near(sum(amounts)):
        return verdict("split_tender")
    return verdict(
        "collected_inconsistent",
        f"{listed} against an order total of {total}: neither a duplicate nor a split",
    )


def _int(value: Any) -> int | None:
    """A figure the fold compares: a whole number of minor units, as the
    engine keeps one. A bool, a fraction or a string is not one, and is not
    rounded or read into one."""
    return _figure(value)


def _cur(value: Any) -> str | None:
    return str(value).upper() if value else None


# ── run ─────────────────────────────────────────────────────────────

async def run_across(
    spec: AcrossRails,
    resolver: CredentialResolver = env_credentials,
    overrides: dict[str, Any] | None = None,
    max_records: int | None = None,
    fetch: Callable[..., Awaitable[tuple[list[Row], Coverage]]] | None = None,
) -> AcrossResult:
    """Fetch the ledger once, each rail once, match each pair, fold.

    `fetch` reads a side in place of the connectors (`fetch_side`): the
    sample check passes its own rows (sample.py). Everything after the read,
    the matching and the fold, is the same code either way.
    """
    from .runner import resolve_window, side_overrides

    read = fetch or fetch_side
    spec.validate_against_registry()
    members = spec.members()
    first = members[0]
    cap = max_records or first.max_records
    window = resolve_window(first)

    ledger, ledger_cov = await read(
        first.left, resolver, cap, side_overrides(first.left, window, overrides)
    )
    results: list[tuple[Reconciliation, Rail, ReconResult]] = []
    for member, rail in zip(members, spec.rails, strict=True):
        right, right_cov = await read(
            member.right, resolver, cap, side_overrides(member.right, window, overrides)
        )
        # Matching is bounded (engine, E7) but can still be a second of
        # plain computing: off the event loop, so the API answers meanwhile.
        results.append((member, rail, await asyncio.to_thread(match, member, ledger, right, ledger_cov, right_cov)))
    return await asyncio.to_thread(fold, spec, ledger, results, ledger_cov)
