"""reconcile_across_rails — was each order paid once?

Each rail declaration answers whether an order was paid on that rail.
An order taken on both Stripe and PayPal is a clean, fee-explained match
on each, so the double collection exists only in the fold. These tests
cover what would fail silently: a duplicate read as a split, a split
read as a duplicate, "uncollected" asserted while a rail never looked,
and a positive match discarded because another rail could not read.

Rows are fixtures through the real member declarations and the real
match engine; only transport is absent.
"""
from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import duckdb
import okwan_paypal.connector  # noqa: F401  (registers the connector)
import okwan_shopify.connector  # noqa: F401
import okwan_stripe.connector  # noqa: F401
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from okwan_recon import across, declarations
from okwan_recon.across import OUTCOMES, AcrossRails, Rail, fold
from okwan_recon.coverage import Coverage
from okwan_recon.emitters import mcp
from okwan_recon.emitters.duckdb_view import materialize_across_view
from okwan_recon.emitters.rest import build_router
from okwan_recon.engine import match
from okwan_recon.registry import register_across
from pydantic import ValidationError

SPEC = declarations.rails
PAYPAL = declarations.shopify_paypal
STRIPE = declarations.shopify_stripe
PP_RAIL, ST_RAIL = SPEC.rails

AT = "2026-08-27T15:00:00Z"
EPOCH = int(datetime(2026, 8, 27, 15, 1, tzinfo=UTC).timestamp())


def order(name: str, total: int, currency: str = "USD", received: int | None = None) -> dict[str, Any]:
    """`received`: what Shopify recorded receiving by every tender; the
    total unless a test says otherwise."""
    got = total if received is None else received
    return {
        "name": name, "currency": currency, "created_at": AT,
        "total_price_minor": total, "total_received_minor": got,
        "total_refunded_minor": 0, "net_payment_minor": got,
    }


def pp(ref: str | None, gross: int | None, fee: int = -300, currency: str = "USD") -> dict[str, Any]:
    return {
        "invoice_id": ref, "currency": currency, "initiated_at": AT,
        "amount_minor": gross, "fee_minor": fee,
        "net_minor": None if gross is None else gross + fee,
    }


def st(ref: str | None, gross: int, fee: int = 300, currency: str = "usd") -> dict[str, Any]:
    return {
        "order_ref": ref, "currency": currency, "created": EPOCH,
        "amount": gross, "amount_refunded": 0, "fee_minor": fee,
        "net_minor": gross - fee,
    }


def cov(source: str, truncated: bool = False) -> Coverage:
    return Coverage(source=source, records=1, cap=100, truncated=truncated)


LEDGER = cov("shopify.orders.list")


def run(
    ledger: list[dict], paypal: list[dict], stripe: list[dict],
    paypal_cut: bool = False, stripe_cut: bool = False,
):
    """The fold over real matches, as run_across does it minus fetch."""
    pp_cov = cov("paypal.transactions.list", truncated=paypal_cut)
    st_cov = cov("stripe.charges.list", truncated=stripe_cut)
    return fold(SPEC, ledger, [
        (PAYPAL, PP_RAIL, match(PAYPAL, ledger, paypal, LEDGER, pp_cov)),
        (STRIPE, ST_RAIL, match(STRIPE, ledger, stripe, LEDGER, st_cov)),
    ], LEDGER)


def outcome(result, name: str) -> str:
    return next(v.outcome for v in result.orders if v.order["name"] == name)


# --- outcomes ----------------------------------------------------------

def test_one_rail_is_collected_and_names_it():
    result = run([order("#1003", 15000)], [], [st("#1003", 15000)])
    [v] = result.orders
    assert v.outcome == "collected"
    assert v.collected_on == ["stripe"]


def test_full_total_on_two_rails_is_collected_twice():
    result = run([order("#1002", 99900)], [pp("#1002", 99900)], [st("#1002", 99900)])
    [v] = result.orders
    assert v.outcome == "collected_twice"
    assert v.collected_on == ["paypal", "stripe"]
    assert v.collected_minor == 199800
    s = result.summary
    assert s["collected_twice"] == 1
    assert s["collected_twice_minor"] == 99900
    assert s["overcollected_minor"] == 99900


def test_amounts_summing_to_the_total_are_a_split_not_a_duplicate():
    """Normal: part on a gift card through PayPal, the rest by card."""
    result = run([order("#1010", 10000)], [pp("#1010", 4000)], [st("#1010", 6000)])
    assert outcome(result, "#1010") == "split_tender"
    assert result.summary["collected_twice"] == 0


def test_neither_duplicate_nor_split_is_reported_not_arbitrated():
    result = run([order("#1011", 10000)], [pp("#1011", 10000)], [st("#1011", 4000)])
    [v] = result.orders
    assert v.outcome == "collected_inconsistent"
    assert "paypal 10000" in v.reason and "stripe 4000" in v.reason


def test_cross_currency_collections_are_inconsistent_not_summed():
    result = run(
        [order("#1012", 10000)], [pp("#1012", 10000)], [st("#1012", 10000, currency="eur")]
    )
    [v] = result.orders
    assert v.outcome == "collected_inconsistent"
    assert "currencies" in v.reason


def test_no_rail_with_every_rail_read_is_uncollected():
    result = run([order("#1013", 5000)], [], [])
    assert outcome(result, "#1013") == "uncollected"


def test_uncollected_requires_every_rail_to_have_read():
    """Strict. Stripe stopped at its cap, so its absence proves nothing."""
    result = run([order("#1013", 5000)], [], [], stripe_cut=True)
    [v] = result.orders
    assert v.outcome == "unverifiable"
    assert v.reason.startswith("stripe:")
    assert result.summary["uncollected"] == 0


def test_a_match_is_positive_evidence_whatever_another_rail_missed():
    """Collected on PayPal with Stripe truncated is still collected. The
    truncated rail is named, because a second collection on it cannot be
    ruled out."""
    result = run([order("#1005", 45000)], [pp("#1005", 45000)], [], stripe_cut=True)
    [v] = result.orders
    assert v.outcome == "collected"
    assert v.unverified_rails == ["stripe"]


def test_ambiguous_with_no_match_elsewhere_is_unverifiable():
    """Candidates exist on the rail; calling it uncollected would deny
    payments the rail plainly holds."""
    ledger = [order("#1014", 29900)]
    stripe = [st(None, 29900, ) | {"created": EPOCH + i} for i in range(3)]
    result = run(ledger, [], stripe)
    [v] = result.orders
    assert v.outcome == "unverifiable"
    assert "3 equal candidates" in v.reason


# --- the near-total tolerance -----------------------------------------

def test_within_tolerance_still_counts_as_the_full_total():
    """1% by default. $999.00 and $995.00 is a duplicate, not a mystery."""
    result = run([order("#1002", 99900)], [pp("#1002", 99900)], [st("#1002", 99500)])
    assert outcome(result, "#1002") == "collected_twice"


def test_beyond_tolerance_is_not_a_duplicate():
    result = run([order("#1002", 99900)], [pp("#1002", 99900)], [st("#1002", 97000)])
    assert outcome(result, "#1002") == "collected_inconsistent"


def test_tolerance_is_declared_not_hardcoded():
    strict = SPEC.model_copy(update={"tolerance_bps": 0})
    ledger = [order("#1002", 99900)]
    result = fold(strict, ledger, [
        (PAYPAL, PP_RAIL, match(PAYPAL, ledger, [pp("#1002", 99900)])),
        (STRIPE, ST_RAIL, match(STRIPE, ledger, [st("#1002", 99500)])),
    ])
    assert result.orders[0].outcome == "collected_inconsistent"


# --- one rail: paid once, and in full only if the amounts say so ------

def returned(name: str, was: int, refunded: int) -> dict[str, Any]:
    """An order with part of it returned and refunded: Shopify's total is
    its current value, so it falls by the refund; what was received stays."""
    return order(name, was) | {
        "total_price_minor": was - refunded, "total_refunded_minor": refunded,
        "net_payment_minor": was - refunded,
    }


def test_one_rail_taking_less_than_the_order_is_short_not_paid_once():
    """§10 item 13: a $120.00 order matched to a $90.00 capture read "Paid
    once" on every surface. It is a gap in money, and a finding."""
    result = run([order("#1020", 12000, received=9000)], [pp("#1020", 9000)], [])
    [v] = result.orders
    assert v.outcome == "collected_inconsistent"
    assert v.reason == "paypal 9000 against an order total of 12000: 3000 short"
    assert (v.collected_on, v.collected_minor, v.order_total_minor) == (["paypal"], 9000, 12000)
    s = result.summary
    assert (s["collected"], s["collected_inconsistent"], s["match_rate"]) == (0, 1, 0.0)


def test_short_on_stripe_too():
    result = run([order("#1021", 5000, received=2500)], [], [st("#1021", 2500)])
    assert outcome(result, "#1021") == "collected_inconsistent"


def test_one_rail_is_compared_exactly():
    """An order sends one rail its total, so any gap is money. The 1% two
    rails use to tell a duplicate from a split would hide $250 on a
    $25,000 order (the attacker's pass of 2026-12-05, finding 5)."""
    [v] = run([order("#1022", 12000, received=11950)], [pp("#1022", 11950)], []).orders
    assert v.outcome == "collected_inconsistent"
    assert v.reason == "paypal 11950 against an order total of 12000: 50 short"


def test_one_rail_does_not_use_the_two_rail_tolerance():
    loose = SPEC.model_copy(update={"tolerance_bps": 10_000})
    ledger = [order("#1022", 12000, received=11950)]
    result = fold(loose, ledger, [
        (PAYPAL, PP_RAIL, match(PAYPAL, ledger, [pp("#1022", 11950)])),
        (STRIPE, ST_RAIL, match(STRIPE, ledger, [])),
    ])
    assert result.orders[0].outcome == "collected_inconsistent"


def test_one_rail_taking_more_with_nothing_refunded_is_over():
    """An order edited down after it was paid: the customer is owed the
    difference, and nothing says it went back."""
    order_ = order("#1023", 9000) | {"total_received_minor": 12000, "net_payment_minor": 12000}
    [v] = run([order_], [pp("#1023", 12000)], []).orders
    assert v.outcome == "collected_inconsistent"
    assert v.reason == "paypal 12000 against an order total of 9000: 3000 over, nothing refunded"


def test_a_return_refunded_on_the_order_is_not_an_overcollection():
    """The case that would flood the list: a $30.00 return lowers Shopify's
    total to $90.00, while the PayPal capture keeps the $120.00 it took and
    the refund is a row of its own."""
    [v] = run([returned("#1024", 12000, 3000)], [pp("#1024", 12000)], []).orders
    assert v.outcome == "collected"
    assert v.reason == "paypal 12000 against an order total of 9000 after 3000 refunded"


def test_a_full_return_is_paid_once_too():
    [v] = run([returned("#1025", 12000, 12000)], [], [st("#1025", 12000)]).orders
    assert v.outcome == "collected"


def test_more_over_than_the_order_refunded_is_over():
    """$10.00 refunded explains $10.00 of it, not the $30.00 the total fell."""
    order_ = returned("#1026", 12000, 1000) | {"total_price_minor": 9000}
    [v] = run([order_], [pp("#1026", 12000)], []).orders
    assert v.outcome == "collected_inconsistent"
    assert v.reason == "paypal 12000 against an order total of 9000: 3000 over, 1000 refunded"


def test_over_by_exactly_what_was_refunded_is_paid_once():
    [v] = run([returned("#1032", 12000, 1000)], [pp("#1032", 12000)], []).orders
    assert v.outcome == "collected"


def test_a_refund_that_left_the_total_alone_changes_nothing():
    """A goodwill refund: no line returned, so the total stands and the
    capture still equals it."""
    order_ = order("#1027", 12000) | {"total_refunded_minor": 2000, "net_payment_minor": 10000}
    [v] = run([order_], [pp("#1027", 12000)], []).orders
    assert (v.outcome, v.reason) == ("collected", None)


def test_a_refund_never_excuses_a_short_payment():
    order_ = returned("#1028", 12000, 3000) | {"total_received_minor": 6000, "net_payment_minor": 3000}
    [v] = run([order_], [pp("#1028", 6000)], []).orders
    assert v.outcome == "collected_inconsistent"
    assert v.reason.endswith("3000 short")


def test_no_refund_allowance_unless_the_fold_declares_one():
    plain = SPEC.model_copy(update={"ledger_refunded": None})
    ledger = [returned("#1024", 12000, 3000)]
    result = fold(plain, ledger, [
        (PAYPAL, PP_RAIL, match(PAYPAL, ledger, [pp("#1024", 12000)])),
        (STRIPE, ST_RAIL, match(STRIPE, ledger, [])),
    ])
    assert result.orders[0].outcome == "collected_inconsistent"


def test_the_rest_received_by_another_tender_is_not_short():
    """A $50 gift card and $70 on PayPal: Shopify received the full $120,
    and no rail reads a gift card (the attacker's pass, finding 3)."""
    [v] = run([order("#1033", 12000)], [pp("#1033", 7000)], []).orders
    assert v.outcome == "collected"
    assert v.reason == ("paypal 7000 against an order total of 12000; the ledger received 12000, "
                        "the other 5000 by a tender no rail reads")


def test_what_another_tender_did_not_cover_is_still_short():
    """$30 on a gift card, $70 on PayPal, $20 never paid."""
    [v] = run([order("#1034", 12000, received=10000)], [pp("#1034", 7000)], []).orders
    assert v.outcome == "collected_inconsistent"
    assert v.reason == ("paypal 7000 against an order total of 12000: 2000 short, "
                        "after 3000 received by a tender no rail reads")


def test_no_received_allowance_unless_the_fold_declares_one():
    plain = SPEC.model_copy(update={"ledger_received": None})
    ledger = [order("#1033", 12000)]
    result = fold(plain, ledger, [
        (PAYPAL, PP_RAIL, match(PAYPAL, ledger, [pp("#1033", 7000)])),
        (STRIPE, ST_RAIL, match(STRIPE, ledger, [])),
    ])
    assert result.orders[0].reason == "paypal 7000 against an order total of 12000: 5000 short"


def test_every_payment_the_rail_holds_for_the_order_is_counted():
    """$100 at checkout and a $20 balance after the order was edited up,
    both under the order's name: the pairing claims one, the fold counts
    both (finding 4). Stripe lists newest first, so it would claim the $20."""
    o = order("#1035", 12000)
    [v] = run([o], [pp("#1035", 10000), pp("#1035", 2000)], []).orders
    assert (v.outcome, v.collected_minor) == ("collected", 12000)
    [rail] = [r for r in v.rails if r.status == "matched"]
    assert rail.evidence["collected"] == {"records": 2, "amounts_minor": [10000, 2000]}
    [w] = run([order("#1036", 12000)], [], [st("#1036", 2000), st("#1036", 10000)]).orders
    assert (w.outcome, w.collected_minor) == ("collected", 12000)


def test_the_same_order_charged_twice_on_one_rail_is_over():
    """A second full charge on the same rail read "Paid once" before:
    the pairing claimed the first and left the second as a rail record
    with no order."""
    [v] = run([order("#1037", 12000)], [], [st("#1037", 12000), st("#1037", 12000)]).orders
    assert v.outcome == "collected_inconsistent"
    assert v.reason == "stripe 24000 against an order total of 12000: 12000 over, nothing refunded"


def test_a_refund_row_on_the_rail_is_not_a_payment():
    """The capture, then the refund of a return, both under the order's
    name: the refund is not counted as taken, and the order's own refund
    explains the capture above its lowered total."""
    o = returned("#1038", 12000, 3000)
    [v] = run([o], [pp("#1038", 12000), pp("#1038", -3000, fee=0)], []).orders
    assert (v.outcome, v.collected_minor) == ("collected", 12000)


def test_a_rail_holding_only_a_refund_has_not_shown_the_order_paid():
    """The order is older than the rail's read; only its refund is inside
    it. The payment is outside what was read, not short (finding 4)."""
    o = returned("#1039", 12000, 3000)
    [v] = run([o], [pp("#1039", -3000, fee=0)], []).orders
    assert v.outcome == "unverifiable"
    assert v.reason == "paypal: holds no payment for it in what was read, only -3000"


def test_only_payments_in_the_matched_records_currency_are_counted():
    o = order("#1040", 12000)
    [v] = run([o], [pp("#1040", 12000), pp("#1040", 5000, currency="EUR")], []).orders
    assert (v.outcome, v.collected_minor) == ("collected", 12000)


def test_a_figure_that_is_not_whole_minor_units_is_not_compared():
    """True is not one cent and 119.99 is not 119 (finding 10)."""
    for odd in (True, 11999.99, "12000"):
        [v] = run([order("#1041", 12000)], [pp("#1041", 12000) | {"amount_minor": odd}], []).orders
        assert v.outcome == "collected" and v.reason.startswith("amount missing"), (odd, v.reason)


def test_one_rail_in_another_currency_is_not_compared():
    """No gap can be stated across currencies, so none is claimed: paid
    once stands, and the reason says the amounts were not compared."""
    [v] = run([order("#1029", 12000)], [pp("#1029", 9000, currency="EUR")], []).orders
    assert v.outcome == "collected"
    assert v.reason == "paypal took it in EUR, the order is in USD; not compared"


def test_one_rail_with_no_amount_is_not_compared():
    [v] = run([order("#1030", 12000)], [pp("#1030", None)], []).orders
    assert v.outcome == "collected"
    assert v.reason == "amount missing: paypal None against an order total of 12000; not compared"


def test_one_rail_short_while_another_rail_could_not_read():
    """Short is short whatever another rail missed; the unread rail is
    still named, as on a collected order."""
    [v] = run([order("#1031", 12000, received=9000)], [pp("#1031", 9000)], [], stripe_cut=True).orders
    assert v.outcome == "collected_inconsistent"
    assert v.unverified_rails == ["stripe"]


# --- what each verdict carries ----------------------------------------

def test_each_rail_carries_its_own_discrepancy():
    result = run([order("#1002", 99900)], [pp("#1002", 99900, fee=-3536)],
                 [st("#1002", 99900, fee=2927)])
    by_rail = {r.rail: r for r in result.orders[0].rails}
    assert by_rail["paypal"].discrepancy_minor == 3536
    assert by_rail["stripe"].discrepancy_minor == 2927
    assert by_rail["paypal"].explained_by == by_rail["stripe"].explained_by == "rail_fee"


def test_rail_records_with_no_order_are_counted_per_rail():
    result = run([order("#1003", 15000)], [pp("#9999", 100)], [st("#1003", 15000)])
    assert result.summary["rails"]["shopify_paypal"]["unmatched_right"] == 1
    assert result.summary["rails"]["shopify_stripe"]["unmatched_right"] == 0


def test_summary_counts_every_outcome_even_at_zero():
    s = run([], [], []).summary
    assert all(s[o] == 0 for o in OUTCOMES)


# --- the shipped declaration -------------------------------------------

def test_shipped_fold_compares_gross_against_the_order_total():
    """Not total_received: the ledger only sees its own checkout."""
    assert SPEC.ledger_total == "total_price_minor"
    assert [(r.reconciliation, r.collected) for r in SPEC.rails] == [
        ("shopify_paypal", "amount_minor"), ("shopify_stripe", "amount"),
    ]


def test_shipped_fold_validates():
    SPEC.validate_against_registry()


def test_shipped_fold_allows_for_what_the_order_refunded():
    assert SPEC.ledger_refunded == "total_refunded_minor"


def test_shipped_fold_allows_for_what_another_tender_paid():
    assert SPEC.ledger_received == "total_received_minor"


def test_a_received_field_the_ledger_lacks_is_refused():
    bad = SPEC.model_copy(update={"ledger_received": "received_minor"})
    with pytest.raises(ValueError, match="ledger has no field 'received_minor'"):
        bad.validate_against_registry()


def test_a_refunded_field_the_ledger_lacks_is_refused():
    bad = SPEC.model_copy(update={"ledger_refunded": "refunds_minor"})
    with pytest.raises(ValueError, match="ledger has no field 'refunds_minor'"):
        bad.validate_against_registry()


def test_one_rail_is_not_a_fold():
    with pytest.raises(ValidationError):
        AcrossRails(name="x", rails=[PP_RAIL], ledger_total="total_price_minor")


def test_unknown_member_is_refused():
    bad = AcrossRails(
        name="x", ledger_total="total_price_minor",
        rails=[PP_RAIL, Rail(reconciliation="nope", collected="amount")],
    )
    with pytest.raises(ValueError, match="unknown reconciliation"):
        bad.validate_against_registry()


def test_members_reading_different_ledgers_are_refused():
    """"The same order" means nothing across two different ledger reads."""
    other = PAYPAL.model_copy(update={
        "name": "paypal_paid_only",
        "left": PAYPAL.left.model_copy(update={"params": {"financial_status": "paid"}}),
    })
    from okwan_recon.registry import _REGISTRY

    _REGISTRY[other.name] = other
    try:
        bad = AcrossRails(
            name="x", ledger_total="total_price_minor",
            rails=[Rail(reconciliation=other.name, collected="amount_minor"), ST_RAIL],
        )
        with pytest.raises(ValueError, match="reads shopify.orders.list"):
            bad.validate_against_registry()
    finally:
        del _REGISTRY[other.name]


def test_a_collected_path_the_rail_does_not_produce_is_refused():
    bad = AcrossRails(
        name="x", ledger_total="total_price_minor",
        rails=[PP_RAIL, Rail(reconciliation="shopify_stripe", collected="gross")],
    )
    with pytest.raises(ValueError, match="no field 'gross'"):
        bad.validate_against_registry()


def test_a_fold_cannot_shadow_a_reconciliation_view():
    from okwan_recon.registry import _REGISTRY

    _REGISTRY["across_dup"] = PAYPAL
    try:
        with pytest.raises(ValueError, match="already names"):
            register_across(AcrossRails(
                name="dup", ledger_total="total_price_minor", rails=[PP_RAIL, ST_RAIL]
            ))
    finally:
        del _REGISTRY["across_dup"]


# --- run ---------------------------------------------------------------

async def test_the_ledger_is_fetched_once_for_every_rail(monkeypatch):
    """Each member judges the same order rows, not separate reads that
    could differ between calls."""
    calls: list[str] = []

    async def side(ref, resolver, cap, overrides):
        calls.append(ref.connector)
        rows = {"shopify": [order("#1002", 99900)], "paypal": [pp("#1002", 99900)],
                "stripe": [st("#1002", 99900)]}[ref.connector]
        return rows, cov(ref.qualified)

    monkeypatch.setattr(across, "fetch_side", side)
    result = await across.run_across(SPEC)
    assert calls == ["shopify", "paypal", "stripe"]
    assert result.orders[0].outcome == "collected_twice"


# --- one definition, three surfaces ------------------------------------

def test_metadata_derives_from_the_declaration():
    meta = mcp.across_metadata(SPEC)
    assert meta["tool_name"] == "reconcile_across_rails"
    assert meta["path"] == "/v1/reconciliations/across/rails"
    assert meta["view"] == "recon.across_rails"
    assert meta["rails"] == ["shopify_paypal", "shopify_stripe"]
    assert meta["outcomes"] == list(OUTCOMES)


async def test_the_mcp_tool_filters_by_outcome(monkeypatch):
    async def fake(spec, **kw):
        return run([order("#1002", 99900), order("#1003", 15000)],
                   [pp("#1002", 99900)], [st("#1002", 99900), st("#1003", 15000)])

    monkeypatch.setattr(mcp, "run_across", fake)
    out = await mcp._make_across_tool_fn(SPEC)(limit=100, outcome="collected_twice")
    assert [r["order"]["name"] for r in out["rows"]] == ["#1002"]
    assert out["summary"]["collected"] == 1


def test_the_mcp_server_registers_the_tool():
    server = mcp.build_server()
    names = {t.name for t in server._tool_manager.list_tools()}
    assert "reconcile_across_rails" in names


def test_the_rest_route_is_generated(api_key):
    client = TestClient(_app(), headers=api_key)
    listed = client.get("/v1/reconciliations").json()
    assert [a["name"] for a in listed["across"]] == ["rails"]
    assert client.get("/v1/reconciliations/across/nope").status_code == 404
    bad = client.get("/v1/reconciliations/across/rails", params={"outcome": "paid"})
    assert bad.status_code == 422


def test_the_sql_view_answers_which_orders_were_taken_twice():
    result = run(
        [order("#1002", 99900), order("#1003", 15000)],
        [pp("#1002", 99900)], [st("#1002", 99900), st("#1003", 15000)],
    )
    con = duckdb.connect()
    view = materialize_across_view(con, SPEC, result)
    got = con.execute(
        f"SELECT order_record->>'name', collected_minor - order_total_minor "
        f"FROM {view} WHERE outcome = 'collected_twice'"
    ).fetchall()
    assert got == [("#1002", 99900)]


def _app() -> FastAPI:
    app = FastAPI()
    app.include_router(build_router())
    return app


# --- match rate --------------------------------------------------------

def test_match_rate_counts_orders_paid_exactly_once():
    result = run(
        [order("#1002", 99900), order("#1003", 15000), order("#1004", 20000),
         order("#1005", 10000)],
        [pp("#1002", 99900), pp("#1004", 8000)],
        [st("#1002", 99900), st("#1003", 15000), st("#1004", 12000)],
    )
    s = result.summary
    assert (s["collected_twice"], s["collected"], s["split_tender"], s["uncollected"]) == (1, 1, 1, 1)
    assert s["match_rate"] == 0.5


def test_match_rate_is_withheld_while_any_order_is_unverifiable():
    result = run([order("#1002", 99900), order("#1003", 15000)], [],
                 [st("#1003", 15000)], paypal_cut=True)
    assert result.summary["unverifiable"] >= 1
    assert result.summary["match_rate"] is None


def test_match_rate_of_no_orders_is_zero():
    assert run([], [], []).summary["match_rate"] == 0.0
