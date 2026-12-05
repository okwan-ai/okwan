"""Core money conversion — the one path from a decimal string to minor units.

Shopify and PayPal each carried their own copy, and they disagreed: one
truncated and read absence as zero, the other rounded half-up and read
absence as None. These tests pin the single core version both now use.
Pure functions over literal values; no transport.
"""
from __future__ import annotations

from decimal import Decimal

import pytest
from okwan_core import currency
from okwan_core.currency import minor_unit_factor, money_to_minor, to_major


@pytest.mark.parametrize(
    ("value", "code", "expected"),
    [
        ("299.10", "USD", 29910),   # the float path gives 29909.999...
        ("0.07", "USD", 7),
        ("1234.56", "USD", 123456),
        ("5000.00", "USD", 500000),
        ("5000", "USD", 500000),
        ("0.01", "USD", 1),
        ("-4.55", "USD", -455),     # refunds keep their sign
        ("1500", "KRW", 1500),      # zero-decimal: the integer is major
        ("1500.00", "JPY", 1500),
        ("5000", "XOF", 5000),
        ("5000", "xof", 5000),      # the code is case-insensitive
        (" 12.50 ", "USD", 1250),
        (Decimal("12.34"), "USD", 1234),
        (12, "USD", 1200),
    ],
)
def test_decimal_strings_convert_exactly(value, code, expected):
    assert money_to_minor(value, code) == expected


def test_a_float_converts_through_its_repr_not_its_binary_value():
    """A JSON number arrives as a float; 299.1 * 100 must still be 29910."""
    assert 299.1 * 100 != 29910
    assert money_to_minor(299.1, "USD") == 29910


@pytest.mark.parametrize("value", [None, "", "n/a", "NaN", "Infinity", "-inf", True])
def test_no_readable_amount_is_none_not_zero(value):
    """Zero is a real amount. Absence must not read as a balanced row."""
    assert money_to_minor(value, "USD") is None


def test_zero_is_an_amount():
    assert money_to_minor("0.00", "USD") == 0


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("0.005", 1),
        ("0.0049", 0),
        ("-0.005", -1),   # half-up rounds away from zero on both sides
        ("1.235", 124),
    ],
)
def test_sub_minor_precision_rounds_half_up(value, expected):
    assert money_to_minor(value, "USD") == expected


def test_there_is_no_float_conversion_into_minor_units():
    """The float `to_minor` is gone; nothing should bring it back."""
    assert not hasattr(currency, "to_minor")


def test_the_factor_and_display_conversion_agree():
    assert minor_unit_factor("XOF") == 1
    assert minor_unit_factor("NGN") == 100
    assert minor_unit_factor(None) == 100
    assert to_major(money_to_minor("299.10", "USD"), "USD") == 299.10
    assert to_major(money_to_minor("5000", "XOF"), "XOF") == 5000


def test_a_currency_counted_in_thousandths_uses_a_thousand():
    """ISO 4217 gives the dinars of Bahrain, Jordan, Kuwait and Tunisia and
    the Omani rial three decimals, and Stripe sends them in thousandths.
    Read as hundredths, a 9.900 KWD amount was shown as 99.00 KWD."""
    for code in ("BHD", "JOD", "KWD", "OMR", "TND", "kwd"):
        assert minor_unit_factor(code) == 1000
        assert money_to_minor("9.900", code) == 9900
        assert to_major(9900, code) == 9.9
    assert currency.format_minor(9900, "KWD") == "9.900 KWD"
    assert currency.format_minor(1_449_000, "bhd") == "1,449.000 BHD"
    assert currency.format_minor(144_900, "USD") == "$1,449.00"
    assert currency.format_minor(144_900, "EUR") == "1,449.00 EUR"
    assert currency.format_minor(1449, "JPY") == "1,449 JPY"
    assert currency.format_minor(-455, "USD") == "-$4.55"


def test_the_dashboard_draws_amounts_with_cores_exponents():
    """`apps/dashboard/lib/money.ts` keeps its own copy of the two tables
    (it cannot import Python). It lacked three decimals until 2026-12-05,
    so a Kuwaiti dinar amount was drawn ten times too large, and four
    francs until the same day."""
    import re
    from pathlib import Path

    from okwan_core.currency import THREE_DECIMAL_CURRENCIES, ZERO_DECIMAL_CURRENCIES

    ts = (Path(__file__).resolve().parents[1] / "apps/dashboard/lib/money.ts").read_text()

    def table(name: str) -> frozenset[str]:
        m = re.search(rf"const {name} = new Set\(\[([^\]]*)\]\)", ts)
        assert m, f"money.ts has no {name} table"
        return frozenset(re.findall(r'"([A-Z]{3})"', m.group(1)))

    assert table("ZERO_DECIMAL") == ZERO_DECIMAL_CURRENCIES
    assert table("THREE_DECIMAL") == THREE_DECIMAL_CURRENCIES
