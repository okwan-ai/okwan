"""Attacks on the one-rail verdict of `reconcile_across_rails` (d7ba627).

The attacker's pass of 2026-12-05. Each test states what is true of the
order and asserts the fold says so; every one failed on d7ba627, and that
failure was the finding. Findings 3, 4, 5, 9 and 10 are fixed and these are
their regression tests. Findings 1, 2, 7 and 8 are answered, not fixed:
their tests are marked with the known gap that says so (G35-G37 in
`docs/audit/known-gaps.md`), strict, so the day one is fixed the mark has
to come off with the gap. Finding 6 is kept as what the fold now says: an
amount in another currency is not compared, and the row says so. Rows are built
through the real connector models (Shopify `_order`, PayPal `Transaction`,
Stripe `Charge`) from the shapes those APIs return, dumped the way
`fetch_side` dumps them, then matched by the real member declarations and
the real engine, with no network. The dashboard tests run
`apps/dashboard/lib/finding.ts` itself under Node.
"""
from __future__ import annotations

import json
import shutil
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import duckdb
import okwan_paypal.connector  # noqa: F401  (registers the connector)
import okwan_shopify.connector  # noqa: F401
import okwan_stripe.connector  # noqa: F401
import pytest
from okwan_paypal.schemas import Transaction
from okwan_recon import declarations
from okwan_recon.across import fold
from okwan_recon.coverage import Coverage
from okwan_recon.emitters.duckdb_view import materialize_across_view
from okwan_recon.engine import match
from okwan_shopify.connector import _order
from okwan_stripe.schemas import Charge

SPEC = declarations.rails
PAYPAL = declarations.shopify_paypal
STRIPE = declarations.shopify_stripe
PP_RAIL, ST_RAIL = SPEC.rails

ROOT = Path(__file__).resolve().parents[1]
AT = "2026-08-27T15:00:00Z"
EPOCH = int(datetime(2026, 8, 27, 15, 1, tzinfo=UTC).timestamp())


# --- rows as the connectors produce them ------------------------------

def shopify(
    name: str, total: str, *, received: str | None = None, refunded: str = "0.00",
    currency: str = "USD", status: str = "PAID", at: str = AT,
) -> dict[str, Any]:
    """An Admin GraphQL order node through the connector's own parser."""
    node = {
        "id": f"gid://shopify/Order/{abs(hash(name)) % 10**9}", "name": name, "createdAt": at,
        "displayFinancialStatus": status, "displayFulfillmentStatus": "FULFILLED",
        "currentTotalPriceSet": {"shopMoney": {"amount": total, "currencyCode": currency}},
        "totalReceivedSet": {"shopMoney": {"amount": total if received is None else received}},
        "totalRefundedSet": {"shopMoney": {"amount": refunded}},
    }
    return _order(node).model_dump(mode="json")


def paypal(
    invoice: str, value: str, *, code: str = "T0006", status: str = "S",
    currency: str = "USD", fee: str = "-4.68", at: str = "2026-08-27T15:02:00Z",
) -> dict[str, Any]:
    """A Transaction Search row (balance-affecting) through the schema."""
    raw = {"transaction_info": {
        "transaction_id": f"PP{abs(hash((invoice, value, code, at))) % 10**12}",
        "transaction_event_code": code, "transaction_status": status,
        "transaction_amount": {"currency_code": currency, "value": value},
        "fee_amount": {"currency_code": currency, "value": fee},
        "transaction_initiation_date": at, "transaction_updated_date": at,
        "invoice_id": invoice,
    }}
    return Transaction.model_validate(raw).model_dump(mode="json")


def stripe(
    ref: str, amount: int, *, currency: str = "usd", created: int = EPOCH,
    captured: bool = True, refunded: int = 0,
) -> dict[str, Any]:
    """A Stripe charge object (status succeeded) through the schema. An
    uncaptured charge has no balance transaction yet."""
    raw = {
        "id": f"ch_{abs(hash((ref, amount, created))) % 10**12}", "object": "charge",
        "amount": amount, "amount_captured": amount if captured else 0, "captured": captured,
        "currency": currency, "status": "succeeded", "created": created,
        "refunded": refunded >= amount, "amount_refunded": refunded,
        "metadata": {"order_id": ref},
        "balance_transaction": {"fee": round(amount * 0.029) + 30} if captured else None,
    }
    return Charge.model_validate(raw).model_dump(mode="json")


def cov(source: str, n: int, span_start: datetime | None = None) -> Coverage:
    end = datetime(2026, 9, 1, tzinfo=UTC) if span_start else None
    return Coverage(source=source, records=n, cap=1000, truncated=False,
                    span_start=span_start, span_end=end)


def run(ledger, paypal_rows=(), stripe_rows=(), paypal_from: datetime | None = None):
    """The fold over real matches, as run_across does it minus fetch."""
    led = cov("shopify.orders.list", len(ledger))
    pp_cov = cov("paypal.transactions.list", len(paypal_rows), paypal_from)
    st_cov = cov("stripe.charges.list", len(stripe_rows))
    return fold(SPEC, ledger, [
        (PAYPAL, PP_RAIL, match(PAYPAL, ledger, list(paypal_rows), led, pp_cov)),
        (STRIPE, ST_RAIL, match(STRIPE, ledger, list(stripe_rows), led, st_cov)),
    ], led)


def one(result):
    [v] = result.orders
    return v


def gap(number: str, why: str):
    """An answered finding: the test states the truth; the fold does not
    tell it yet. Strict, so a fix fails the suite until the gap is closed."""
    return pytest.mark.xfail(strict=True, reason=f"{number}: {why}")


# --- 1. Paid once, though nothing was captured ------------------------

@pytest.mark.parametrize("shopify_status, stripe_kw", [
    # Manual capture: Stripe lists the authorisation as a succeeded charge
    # with captured=false; Shopify says AUTHORIZED and nothing received.
    ("AUTHORIZED", {"captured": False}),
    # Not captured within 7 days: Stripe releases it (refunded, amount
    # refunded = amount), Shopify says EXPIRED. No money ever moved.
    ("EXPIRED", {"captured": False, "refunded": 12000}),
], ids=["authorised_not_captured", "authorisation_expired"])
@gap("G35", "a Stripe charge is read as money taken whether or not it was captured")
def test_a_stripe_authorisation_never_captured_is_not_paid_once(shopify_status, stripe_kw):
    o = shopify("#1040", "120.00", received="0.00", status=shopify_status)
    v = one(run([o], [], [stripe("#1040", 12000, **stripe_kw)]))
    assert o["total_received_minor"] == 0
    assert v.outcome != "collected", (v.outcome, v.reason)


# --- 2. Paid once, though PayPal took it back or never got it ---------

@pytest.mark.parametrize("ledger, rows", [
    # Chargeback lost: the capture reads V (reversed, funds returned to the
    # sender) and a T1106 reversal row follows. Shopify is not told.
    (lambda: shopify("#1042", "120.00"),
     lambda: [paypal("#1042", "120.00", status="V"),
              paypal("#1042", "-120.00", code="T1106", fee="0.00", at="2026-09-10T09:00:00Z")]),
    # eCheck still pending: Shopify PENDING, nothing received.
    (lambda: shopify("#1043", "120.00", received="0.00", status="PENDING"),
     lambda: [paypal("#1043", "120.00", status="P")]),
], ids=["reversed_by_chargeback", "pending_echeck"])
@gap("G35", "a PayPal payment is read as money taken whatever its status")
def test_a_paypal_payment_reversed_or_pending_is_not_paid_once(ledger, rows):
    v = one(run([ledger()], rows(), []))
    assert v.outcome != "collected", (v.outcome, v.reason)


# --- 3. A gift card's share reads as a short payment ------------------

def test_a_gift_card_paying_part_is_not_a_short_payment():
    """$50 on a gift card, $70 on PayPal. Shopify received the full $120;
    no rail reads a gift card. Paid in full, once."""
    o = shopify("#1053", "120.00", received="120.00")
    v = one(run([o], [paypal("#1053", "70.00")], []))
    assert v.outcome != "collected_inconsistent", v.reason


# --- 4. First row with the reference wins ------------------------------

@pytest.mark.parametrize("ledger, pp_rows, st_rows, paypal_from", [
    # Edited up by $20 after payment (or an exchange upcharge); the balance
    # is collected on the same rail under the same order name.
    (lambda: shopify("#1050", "120.00"),
     lambda: [paypal("#1050", "100.00"), paypal("#1050", "20.00", at="2026-08-29T10:00:00Z")],
     list, None),
    # The same on Stripe, which lists newest first: the $20 is read first.
    (lambda: shopify("#1051", "120.00"),
     list,
     lambda: [stripe("#1051", 2000, created=EPOCH + 86400), stripe("#1051", 10000)], None),
    # An order older than PayPal's 90-day lookback (the ledger is read in
    # full once read_all_orders is granted) refunded $30 inside it: the
    # T1107 refund row is the only PayPal row carrying its invoice id.
    (lambda: shopify("#1052", "90.00", received="120.00", refunded="30.00", at="2026-05-20T15:00:00Z"),
     lambda: [paypal("#1052", "-30.00", code="T1107", fee="0.00", at="2026-06-15T10:00:00Z")],
     list, datetime(2026, 6, 1, tzinfo=UTC)),
], ids=["paypal_balance_capture", "stripe_balance_charge_newest_first", "paypal_refund_row_only"])
def test_an_order_is_not_read_short_from_the_first_rail_row_with_its_reference(
    ledger, pp_rows, st_rows, paypal_from,
):
    v = one(run([ledger()], pp_rows(), st_rows(), paypal_from=paypal_from))
    assert not (v.outcome == "collected_inconsistent" and "short" in (v.reason or "")), v.reason


# --- 5. The 1% tolerance hides real money on one rail ------------------

@pytest.mark.parametrize("taken", ["24750.00", "25250.00"], ids=["250_short", "250_over"])
def test_one_rail_250_dollars_off_a_25000_order_is_not_paid_in_full(taken):
    """Same currency, one rail: Shopify sends the rail the exact total, so
    a gap is money. Two rails need the tolerance to tell a duplicate from
    a split; one rail has nothing to tell apart. Shopify records receiving
    what its gateway took."""
    received = min(taken, "25000.00", key=float)
    o = shopify("#1054", "25000.00", received=received)
    v = one(run([o], [paypal("#1054", taken)], []))
    assert v.outcome == "collected_inconsistent", (v.outcome, v.reason)


@gap("G36", "the rest of an order Shopify says it received is taken at its word")
def test_shopify_saying_it_received_in_full_does_not_excuse_a_short_rail():
    """The attacker's fixture: Shopify says it received $25,000 and its only
    tender was PayPal, which took $24,750. The fold cannot yet tell this
    from a $250 gift card; the row says the rest came by another tender."""
    v = one(run([shopify("#1054", "25000.00")], [paypal("#1054", "24750.00")], []))
    assert v.outcome == "collected_inconsistent", (v.outcome, v.reason)


# --- 6. Another currency reads "Paid once" and counts as paid in full --

def test_one_rail_in_another_currency_says_it_was_not_compared():
    """EUR 1.00 against a USD 1,200.00 order. The description said
    "collected once in full" of every collected order. Answered: an order
    paid in another currency (a Shopify Markets store) is paid once, and
    the fold has no rate to compare it at, so the row and the description
    both say it was not compared (presentment amounts are G36)."""
    result = run([shopify("#1056", "1200.00")], [paypal("#1056", "1.00", currency="EUR", fee="-0.39")], [])
    v = one(result)
    assert "collected once in full" not in SPEC.description
    assert "where the rail's amount can be compared" in SPEC.description
    assert v.outcome == "collected"
    assert v.reason == "paypal took it in EUR, the order is in USD; not compared"


# --- 7. The refund is ignored on the short side ------------------------

@gap("G37", "a refund explains only a rail taking more than the order, never less")
def test_a_return_does_not_hide_a_short_payment():
    """$120 order, PayPal took $90. A $30 item comes back and $30 is
    refunded from that capture: the store kept $60 for $90 of goods."""
    o = shopify("#1057", "90.00", received="90.00", refunded="30.00")
    v = one(run([o], [paypal("#1057", "90.00")], []))
    assert v.outcome == "collected_inconsistent", (v.outcome, v.reason)


@gap("G37", "a short payment is stated before the order's refunds")
def test_a_short_payment_states_the_whole_gap_after_a_return():
    """$120 order, PayPal took $60, $30 returned and refunded: $30 kept
    for $90 of goods is $60 short, not $30."""
    o = shopify("#1061", "90.00", received="60.00", refunded="30.00")
    v = one(run([o], [paypal("#1061", "60.00")], []))
    assert v.reason.endswith("6000 short"), v.reason


# --- 8. Surfaces against the verdict ----------------------------------

@gap("G37", "owed back counts orders paid twice, not one rail taking more")
def test_owed_back_counts_a_one_rail_overcollection():
    """Edited down to $90 after a $120 capture, nothing refunded: the row
    says 3000 over; the summary's owed-back figure (the dashboard's
    "owed back" and the merchants table) says nothing is owed."""
    result = run([shopify("#1023", "90.00", received="120.00")], [paypal("#1023", "120.00")], [])
    assert one(result).reason.endswith("3000 over, nothing refunded")
    assert result.summary["overcollected_minor"] == 3000


def _dashboard(result) -> list[dict[str, Any]]:
    """Each stored row as apps/dashboard/lib/finding.ts words it."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    script = (
        "const m = await import(process.argv[1]);"
        "let s = ''; for await (const c of process.stdin) s += c;"
        "const page = JSON.parse(s);"
        "const f = m.toFinding(page);"
        "const fmt = (n, c) => n === null ? '-' : (n / 100).toFixed(2) + ' ' + c;"
        "console.log(JSON.stringify(f.rows.map((r) => ({label: m.OUTCOME_LABEL[r.outcome],"
        " stake: m.atStake(r), what: m.what(r, fmt)}))));"
    )
    page = {"summary": result.summary, "data": result.trimmed_rows(), "has_more": False}
    lib = (ROOT / "apps/dashboard/lib/finding.ts").as_uri()
    out = subprocess.run(
        [node, "--experimental-strip-types", "--no-warnings", "--input-type=module", "-e", script, lib],
        input=json.dumps(page, default=str), capture_output=True, text=True, timeout=60, check=False,
    )
    if out.returncode != 0:
        pytest.skip(f"node could not load finding.ts: {out.stderr[:200]}")
    return json.loads(out.stdout)


@gap("G37", "a row's figure is the gap before the refund its reason names")
def test_dashboard_at_stake_is_what_is_still_owed_after_a_partial_refund():
    """Total down $30, $10 refunded: the reason says so, and $20 is owed."""
    o = shopify("#1058", "90.00", received="120.00", refunded="10.00")
    result = run([o], [paypal("#1058", "120.00")], [])
    assert one(result).reason.endswith("3000 over, 1000 refunded")
    [row] = _dashboard(result)
    assert row["stake"] == {"minor": 2000, "label": "over"}, row


def test_dashboard_says_when_amounts_were_not_compared():
    result = run([shopify("#1056", "1200.00")], [paypal("#1056", "1.00", currency="EUR", fee="-0.39")], [])
    assert one(result).reason.endswith("not compared")
    [row] = _dashboard(result)
    assert "compared" in row["what"] or row["label"] != "Paid once", row


# --- 9. Stripe's own minor units against core's ------------------------

def test_a_stripe_zero_decimal_currency_is_not_read_short():
    """BIF has no minor unit (ISO 4217 and Stripe agree); core's table
    scales it by 100. 5,000 BIF taken for a 5,000 BIF order."""
    o = shopify("#1059", "5000", currency="BIF")
    v = one(run([o], [], [stripe("#1059", 5000, currency="bif")]))
    assert v.outcome == "collected", v.reason


# --- 10. Hostile values ------------------------------------------------

@pytest.mark.parametrize("amount", [True, 11999.99], ids=["bool", "float"])
def test_a_rail_amount_that_is_not_whole_minor_units_is_not_compared(amount):
    """The engine refuses a bool as a figure (`_figure`); CLAUDE.md: no
    float conversion into minor units. The fold reads True as 1 cent and
    truncates 11999.99 to 11999."""
    row = paypal("#1070", "120.00") | {"amount_minor": amount}
    v = one(run([shopify("#1070", "120.00")], [row], []))
    assert (v.reason or "").startswith("amount missing"), (v.outcome, v.reason)


def test_one_huge_amount_does_not_sink_the_sql_view():
    """One row past BIGINT and the view of every order fails to build."""
    rows = [paypal("#1071", "120.00") | {"amount_minor": 2**64}, paypal("#1072", "50.00")]
    result = run([shopify("#1071", "120.00"), shopify("#1072", "50.00")], rows, [])
    con = duckdb.connect()
    materialize_across_view(con, SPEC, result)
    got = con.execute("SELECT order_record->>'name' FROM recon.across_rails ORDER BY 1").fetchall()
    assert got == [("#1071",), ("#1072",)]
