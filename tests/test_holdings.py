"""Positions held outside IBKR, declared by hand.

Only the quantity (and optionally the cost basis) is declared. Price comes
from the normal sources and FX from the Flex statement's own table, so a
declared holding is valued on the same basis as the equities beside it.
"""
import datetime as dt
from decimal import Decimal

import pytest

from portfolio_ledger.holdings import DeclaredBook, DeclaredHolding, HoldingsError, load_holdings

BOOK = """\
as_of: 2026-10-05
positions:
  - ticker: CRYPTO:XCN
    quantity: "0.4213"
    quote_symbol: XCN-USD
    currency: USD
    cost_basis_price: "48200.00"
    theme: Crypto
  - ticker: CRYPTO:XTH
    quantity: "3.75"
    quote_symbol: XTH-USD
    currency: USD
    theme: Crypto L1
"""


def write(tmp_path, body=BOOK, name="holdings.yml"):
    path = tmp_path / name
    path.write_text(body)
    return path


def test_absent_file_is_none_not_an_error(tmp_path):
    """The normal case. A portfolio holding only equities must behave exactly
    as it did before this module existed."""
    assert load_holdings(tmp_path / "holdings.yml") is None


def test_parses_quantities_and_optional_basis(tmp_path):
    book = load_holdings(write(tmp_path))
    assert book == DeclaredBook(
        as_of=dt.date(2026, 10, 5),
        holdings=[
            DeclaredHolding("CRYPTO:XCN", Decimal("0.4213"), "XCN-USD", "USD",
                            "Crypto", Decimal("48200.00")),
            DeclaredHolding("CRYPTO:XTH", Decimal("3.75"), "XTH-USD", "USD",
                            "Crypto L1", None),
        ],
    )


def test_quantity_is_decimal_never_float(tmp_path):
    """0.4213 as a float cannot be represented exactly, and money arithmetic
    on floats is the thing the whole system refuses to do."""
    book = load_holdings(write(tmp_path))
    quantity = book.holdings[0].quantity
    assert isinstance(quantity, Decimal)
    assert quantity == Decimal("0.4213")
    assert str(quantity) == "0.4213"


def test_an_unquoted_yaml_number_is_still_exact(tmp_path):
    """A user will write quantity: 0.4213 without quotes sooner or later.
    PyYAML hands back a float; re-reading via str() must not lose it."""
    body = BOOK.replace('quantity: "0.4213"', "quantity: 0.4213")
    assert load_holdings(write(tmp_path, body)).holdings[0].quantity == Decimal("0.4213")


def test_a_missing_as_of_fails_loudly(tmp_path):
    body = "positions:\n  - ticker: CRYPTO:XCN\n    quantity: '1'\n" \
           "    quote_symbol: XCN-USD\n    currency: USD\n    theme: Crypto\n"
    with pytest.raises(HoldingsError, match="as_of"):
        load_holdings(write(tmp_path, body))


def test_a_non_date_as_of_fails_loudly(tmp_path):
    """as_of is the only thing standing between a hand-kept quantity and
    silent drift, so a string that merely looks like a date is not enough."""
    with pytest.raises(HoldingsError, match="as_of"):
        load_holdings(write(tmp_path, BOOK.replace("as_of: 2026-10-05", "as_of: lastweek")))


def test_a_datetime_as_of_fails_loudly_with_the_good_message(tmp_path):
    """dt.datetime subclasses dt.date, so a bare isinstance(as_of, dt.date)
    check lets `2026-10-05 09:00:00` through, and it then blows up as an
    opaque, bare TypeError later at `today - declared.as_of` - loud, but far
    from this good parse-time message."""
    with pytest.raises(HoldingsError, match="as_of"):
        load_holdings(write(
            tmp_path, BOOK.replace("as_of: 2026-10-05", "as_of: 2026-10-05 09:00:00")))


@pytest.mark.parametrize("field", ["quote_symbol", "currency", "theme"])
def test_a_missing_required_field_fails_loudly(tmp_path, field):
    body = BOOK.replace(f"    {field}: ", f"    x_{field}: ")
    with pytest.raises(HoldingsError, match=field):
        load_holdings(write(tmp_path, body))


def test_a_missing_ticker_fails_loudly(tmp_path):
    body = BOOK.replace("  - ticker: CRYPTO:XCN\n", "  - \n")
    with pytest.raises(HoldingsError, match="ticker"):
        load_holdings(write(tmp_path, body))


def test_a_non_numeric_quantity_fails_loudly(tmp_path):
    with pytest.raises(HoldingsError, match="quantity"):
        load_holdings(write(tmp_path, BOOK.replace('"0.4213"', '"some"')))


@pytest.mark.parametrize("bad", ['"0"', '"-1"'])
def test_a_non_positive_quantity_fails_loudly(tmp_path, bad):
    """A zero or negative declared quantity is a typo, not a position. Taking
    it at face value would understate or corrupt NAV."""
    with pytest.raises(HoldingsError, match="quantity"):
        load_holdings(write(tmp_path, BOOK.replace('"0.4213"', bad)))


def test_a_non_positive_cost_basis_fails_loudly(tmp_path):
    with pytest.raises(HoldingsError, match="cost_basis_price"):
        load_holdings(write(tmp_path, BOOK.replace('"48200.00"', '"0"')))


def test_an_empty_positions_list_fails_loudly(tmp_path):
    """'No declared holdings' must have exactly one representation: no file.
    An empty file is ambiguous between 'none' and 'I forgot to fill this in'."""
    with pytest.raises(HoldingsError, match="no positions"):
        load_holdings(write(tmp_path, "as_of: 2026-10-05\npositions: []\n"))


def test_duplicate_tickers_fail_loudly(tmp_path):
    """Evidence and peaks are keyed by ticker, so a duplicate would silently
    drop one holding from NAV."""
    body = BOOK + """\
  - ticker: CRYPTO:XCN
    quantity: "1"
    quote_symbol: XCN-USD
    currency: USD
    theme: Crypto
"""
    with pytest.raises(HoldingsError, match="CRYPTO:XCN"):
        load_holdings(write(tmp_path, body))


# Tests for valuation
from portfolio_ledger.holdings import ValuedBook, ValuedHolding, fx_rate_for, value_book
from portfolio_ledger.pricefeed import Quote

RATES = {"USD": Decimal("0.9"), "AUD": Decimal("0.6"), "EUR": Decimal(1)}


def test_fx_uses_the_statements_own_rate(tmp_path):
    """IBKR's own table, so a declared holding is valued on exactly the same
    FX basis as the USD equities beside it - one rate per NAV, not two."""
    assert fx_rate_for(RATES, "USD") == Decimal("0.9")


def test_fx_for_the_base_currency_is_one():
    """parse_snapshot already puts EUR: 1 in the table, so this needs no
    special case - it just must not be broken by one."""
    assert fx_rate_for(RATES, "EUR") == Decimal(1)


def test_an_unknown_currency_fails_loudly():
    """A wrong FX rate is a wrong NAV, which is a wrong weight for every
    position in the book. Guessing is worse than stopping."""
    with pytest.raises(HoldingsError, match="JPY"):
        fx_rate_for(RATES, "JPY")


def test_a_non_positive_rate_fails_loudly():
    with pytest.raises(HoldingsError, match="CHF"):
        fx_rate_for({"CHF": Decimal(0)}, "CHF")


def test_value_book_prices_converts_and_computes_pnl(tmp_path):
    book = load_holdings(write(tmp_path))
    quotes = {
        "XCN-USD": Quote("XCN-USD", Decimal("60000"), "USD", "fake"),
        "XTH-USD": Quote("XTH-USD", Decimal("3000"), "USD", "fake"),
    }
    valued, gaps = value_book(book, quotes, RATES)
    assert gaps == []
    btc = valued.holdings[0]
    assert btc.ticker == "CRYPTO:XCN"
    assert btc.price == Decimal("60000")
    assert btc.fx_rate_to_base == Decimal("0.9")
    # 0.4213 * 60000 * 0.9
    assert btc.value_base == Decimal("0.4213") * Decimal("60000") * Decimal("0.9")
    # 60000 / 48200 - 1, in USD on both legs
    assert btc.pnl_pct == (Decimal("60000") / Decimal("48200") - 1) * 100
    assert valued.holdings[1].pnl_pct is None, "no declared basis means unknown P&L"
    assert valued.as_of == dt.date(2026, 10, 5)


def test_pnl_does_not_move_when_fx_moves(tmp_path):
    """Both legs are in the holding's own currency, deliberately, so a USD
    holding's return is not contaminated by EUR/USD having moved."""
    book = load_holdings(write(tmp_path))
    quotes = {"XCN-USD": Quote("XCN-USD", Decimal("60000"), "USD", "fake")}
    weak, _ = value_book(book, quotes, {"USD": Decimal("0.80")})
    strong, _ = value_book(book, quotes, {"USD": Decimal("0.95")})
    assert weak.holdings[0].pnl_pct == strong.holdings[0].pnl_pct
    assert weak.holdings[0].value_base != strong.holdings[0].value_base


def test_an_unpriced_holding_becomes_a_gap_not_a_silent_omission(tmp_path):
    """A gap breaks silence through ScanResult.fired. Valuing an unpriced coin
    at zero would understate NAV while reporting a clean, verified day."""
    book = load_holdings(write(tmp_path))
    quotes = {"XCN-USD": Quote("XCN-USD", Decimal("60000"), "USD", "fake")}
    valued, gaps = value_book(book, quotes, RATES)
    assert gaps == ["XTH-USD"]
    assert [h.ticker for h in valued.holdings] == ["CRYPTO:XCN"]


def test_a_currency_mismatched_quote_is_a_gap(tmp_path):
    """Same guard the equity path uses: a quote in the wrong currency is
    missing data, not a price."""
    book = load_holdings(write(tmp_path))
    quotes = {
        "XCN-USD": Quote("XCN-USD", Decimal("52000"), "EUR", "fake"),
        "XTH-USD": Quote("XTH-USD", Decimal("3000"), "USD", "fake"),
    }
    valued, gaps = value_book(book, quotes, RATES)
    assert gaps == ["XCN-USD"]
    assert [h.ticker for h in valued.holdings] == ["CRYPTO:XTH"]


def test_valued_book_total(tmp_path):
    """A hand-computed literal, not `sum(h.value_base for h in ...)` - that
    restates value_base's own implementation, so it cannot fail even if the
    total were wrong."""
    book = load_holdings(write(tmp_path))
    quotes = {
        "XCN-USD": Quote("XCN-USD", Decimal("60000"), "USD", "fake"),
        "XTH-USD": Quote("XTH-USD", Decimal("3000"), "USD", "fake"),
    }
    valued, _ = value_book(book, quotes, RATES)
    # 0.4213 * 60000 * 0.9 + 3.75 * 3000 * 0.9
    assert valued.value_base == Decimal("32875.20000")


def test_an_empty_valued_book_totals_zero():
    """0 == Decimal(0) is True, so this alone cannot pin that value_base
    starts the sum from Decimal(0) rather than an int 0 - both pass the
    equality. The isinstance check is what actually catches an int creeping
    into money arithmetic."""
    total = ValuedBook(as_of=dt.date(2026, 10, 5), holdings=[]).value_base
    assert total == Decimal(0)
    assert isinstance(total, Decimal)


def test_the_provenance_tag_matches_scan():
    from portfolio_ledger.holdings import MANUAL
    from portfolio_ledger.scan import MANUAL_PROVENANCE
    assert MANUAL == MANUAL_PROVENANCE
