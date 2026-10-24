import datetime as dt
from decimal import Decimal
from pathlib import Path

import pytest

from portfolio_ledger.fetch_flex import FlexError, parse_snapshot, required

FIXTURE = Path("tests/fixtures/flex_sample.xml")


def test_parses_positions():
    snap = parse_snapshot(FIXTURE)
    assert snap.account_id == "TESTACCT"
    assert snap.report_date == dt.date(2026, 9, 26)
    assert {p.symbol for p in snap.positions} == {"XMEM", "XDRN"}


def test_ticker_is_exchange_prefixed():
    snap = parse_snapshot(FIXTURE)
    assert {p.ticker for p in snap.positions} == {"NASDAQ:XMEM", "ASX:XDRN"}


def test_money_is_decimal_never_float():
    snap = parse_snapshot(FIXTURE)
    for p in snap.positions:
        for v in (p.mark_price, p.cost_basis_price, p.cost_basis_money, p.fx_rate_to_base):
            assert isinstance(v, Decimal)


def test_market_value_uses_the_per_position_dealt_rate():
    snap = parse_snapshot(FIXTURE)
    xdrn = next(p for p in snap.positions if p.symbol == "XDRN")
    # 500 * 2.00 AUD * 0.6 = 600.00
    assert xdrn.market_value_base.quantize(Decimal("0.01")) == Decimal("600.00")


def test_reconciles_to_the_stock_component_not_the_total():
    """The summary total includes cash and accruals; only 'stock' may be used."""
    snap = parse_snapshot(FIXTURE)
    assert snap.stock_nav_base == Decimal("1500.00")
    assert snap.stock_nav_base != Decimal("1340.00")


def test_conversion_rates_are_available_per_currency():
    snap = parse_snapshot(FIXTURE)
    assert snap.conversion_rates["AUD"] == Decimal("0.6")


def test_reconcile_passes_when_positions_match_stock_nav(tmp_path):
    text = FIXTURE.read_text().replace('stock="1500.00"', 'stock="1275.00"')
    path = tmp_path / "ok.xml"
    path.write_text(text)
    snap = parse_snapshot(path)
    # XMEM 3*250.00*0.9 = 675.00
    # XDRN 500*2.00*0.6  = 600.00  -> 1275.00
    assert abs(snap.reconcile()) <= Decimal("0.01")


def test_reconcile_raises_when_the_book_does_not_add_up():
    snap = parse_snapshot(FIXTURE)  # fixture stock NAV is deliberately wrong
    with pytest.raises(FlexError) as exc:
        snap.reconcile()
    assert "stock NAV" in str(exc.value)


def test_reconcile_still_raises_when_a_position_is_dropped(tmp_path):
    """The count-scaled tolerance must not blunt reconcile()'s ability to catch a
    structural failure such as a missing position - only per-row rounding noise."""
    text = FIXTURE.read_text().replace('stock="1500.00"', 'stock="1275.00"')
    text = text.replace(
        '<OpenPosition side="Long" assetCategory="STK" accountId="TESTACCT" currency="AUD" '
        'fxRateToBase="0.6" reportDate="2026-09-26" symbol="XDRN" '
        'description="DRONE CO LTD" conid="1002" position="500" markPrice="2.00" '
        'positionValue="1000.00" costBasisPrice="3.00" costBasisMoney="1500.00" '
        'levelOfDetail="SUMMARY" listingExchange="ASX" openDateTime="2026-04-11;10:00:00" />',
        "",
    )
    path = tmp_path / "dropped.xml"
    path.write_text(text)
    snap = parse_snapshot(path)
    assert {p.symbol for p in snap.positions} == {"XMEM"}  # confirm the row is actually gone
    with pytest.raises(FlexError) as exc:
        snap.reconcile()
    assert "stock NAV" in str(exc.value)


def test_required_raises_with_the_field_name():
    with pytest.raises(FlexError) as exc:
        required(None, "costBasisMoney")
    assert "costBasisMoney" in str(exc.value)
    assert required(Decimal("1"), "x") == Decimal("1")


def test_lot_level_rows_are_excluded(tmp_path):
    text = FIXTURE.read_text().replace(
        'levelOfDetail="SUMMARY" listingExchange="ASX"',
        'levelOfDetail="LOT" listingExchange="ASX"',
    )
    path = tmp_path / "lots.xml"
    path.write_text(text)
    snap = parse_snapshot(path)
    assert {p.symbol for p in snap.positions} == {"XMEM"}


def test_absent_level_of_detail_is_treated_as_summary(tmp_path):
    """IBKR omits levelOfDetail entirely on Summary-only queries - absence means
    Summary, not 'skip'. This filter is the sole guard against double-counting the
    whole portfolio, so pin the None path explicitly rather than relying on
    'None and ...' short-circuiting correctly by inspection."""
    text = FIXTURE.read_text().replace(' levelOfDetail="SUMMARY"', '')
    path = tmp_path / "no_level.xml"
    path.write_text(text)
    snap = parse_snapshot(path)
    assert {p.symbol for p in snap.positions} == {"XMEM", "XDRN"}


XMEM_SUMMARY = (
    'levelOfDetail="SUMMARY" listingExchange="NASDAQ" openDateTime="2026-03-02;09:30:00" />'
)


def _with_xmem_lots(tmp_path, *lot_dates):
    """The live Summary row carries an empty openDateTime; only Lot rows date
    the position. Lot rows repeat the conid and are otherwise discarded."""
    lots = "".join(
        '<OpenPosition side="Long" assetCategory="STK" accountId="TESTACCT" '
        'currency="USD" fxRateToBase="0.9" reportDate="2026-09-26" symbol="XMEM" '
        'description="MEMORY CO" conid="1001" position="1" '
        'markPrice="250.00" positionValue="250.00" costBasisPrice="200.00" '
        'costBasisMoney="200.00" levelOfDetail="LOT" listingExchange="NASDAQ" '
        f'openDateTime="{d};09:30:00" />'
        for d in lot_dates
    )
    text = FIXTURE.read_text().replace(
        XMEM_SUMMARY,
        'levelOfDetail="SUMMARY" listingExchange="NASDAQ" openDateTime="" />' + lots,
    )
    path = tmp_path / "lots.xml"
    path.write_text(text)
    return parse_snapshot(path)


def test_the_open_date_comes_from_the_earliest_lot(tmp_path):
    """A top-up adds a later lot; the position is as old as its first one."""
    snap = _with_xmem_lots(tmp_path, "2026-06-15", "2026-02-10")
    xmem = next(p for p in snap.positions if p.symbol == "XMEM")
    assert xmem.open_date == dt.date(2026, 2, 10)


def test_lot_rows_still_do_not_add_positions(tmp_path):
    snap = _with_xmem_lots(tmp_path, "2026-06-15", "2026-02-10")
    assert sorted(p.symbol for p in snap.positions) == ["XDRN", "XMEM"]


def test_without_lots_an_empty_summary_open_date_is_none(tmp_path):
    """A Summary-only Flex query, with no Lot rows."""
    text = FIXTURE.read_text().replace(
        XMEM_SUMMARY, 'levelOfDetail="SUMMARY" listingExchange="NASDAQ" openDateTime="" />')
    path = tmp_path / "summary.xml"
    path.write_text(text)
    xmem = next(p for p in parse_snapshot(path).positions if p.symbol == "XMEM")
    assert xmem.open_date is None
