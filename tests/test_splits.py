import datetime as dt
import json
from decimal import Decimal

from portfolio_ledger.fetch_flex import Position, Snapshot
from portfolio_ledger.ledger import LedgerEntry, Limit, StaleAfter
from portfolio_ledger.pricefeed import Quote
from portfolio_ledger.scan import SPLIT
from portfolio_ledger.splits import Split, apply_splits, load_book, save_book

TICKER = "NASDAQ:XMEM"
SPLIT_DAY = dt.date(2026, 11, 19)
BEFORE = dt.date(2026, 11, 18)
AFTER = dt.date(2026, 11, 20)
EIGHT_FOR_ONE = Split(SPLIT_DAY, Decimal(8))


def position(quantity="1", cost="1600", mark="800", opened=dt.date(2026, 6, 16)):
    return Position(
        ticker=TICKER, symbol="XMEM", conid="1", currency="USD", description="",
        listing_exchange="NASDAQ", quantity=Decimal(quantity),
        cost_basis_price=Decimal(cost), cost_basis_money=Decimal(cost),
        mark_price=Decimal(mark), fx_rate_to_base=Decimal(1), open_date=opened,
    )


def snapshot(pos=None, report_date=BEFORE):
    return Snapshot(account_id="U1", report_date=report_date,
                    positions=[pos or position()], stock_nav_base=Decimal(800),
                    conversion_rates={"EUR": Decimal(1)})


def entry(stop="1304", target="2144", adjusted_through=None):
    return LedgerEntry(
        ticker=TICKER, currency="USD", theme="t", conviction=10,
        stop=Limit("<=", Decimal(stop)) if stop else None,
        target=Limit(">=", Decimal(target)) if target else None,
        stale_after=StaleAfter(None, "event"), next_catalyst=None, wiki=None,
        thesis="", path=None, split_adjusted_through=adjusted_through,
    )


def quotes(price):
    return {"XMEM": Quote("XMEM", Decimal(price), "USD", "fake")}


def tracked():
    return {TICKER: {"since": "2026-11-07", "applied": []}}


def found(*splits):
    return lambda position, since: list(splits)


def run(snap, price, book=None, ledger=None, peaks=None, lookup=None, today=AFTER):
    return apply_splits(
        snap, {TICKER: entry()} if ledger is None else ledger,
        {TICKER: "2400"} if peaks is None else peaks, quotes(price),
        tracked() if book is None else book,
        found(EIGHT_FOR_ONE) if lookup is None else lookup, today,
    )


def test_a_position_first_seen_is_only_recorded():
    """A split from before tracking began is already inside the peak and the
    ledger, so nothing may be scaled on the first sight of a ticker."""
    result = run(snapshot(), "100", book={})
    assert result.peaks[TICKER] == "2400"
    assert result.book[TICKER] == {"since": AFTER.isoformat(), "applied": []}


def test_the_stored_peak_is_scaled_once():
    result = run(snapshot(report_date=AFTER, pos=position("8", "200", "100")), "100")
    assert Decimal(result.peaks[TICKER]) == Decimal(300)
    again = run(snapshot(report_date=AFTER, pos=position("8", "200", "100")), "100",
                book=result.book, peaks=result.peaks)
    assert Decimal(again.peaks[TICKER]) == Decimal(300)


def test_a_flex_statement_from_before_the_split_is_restated():
    """The first run after the split pairs yesterday's quantity with today's
    price, which would read as the position losing seven eighths of its value."""
    result = run(snapshot(report_date=BEFORE), "100")
    restated = result.snapshot.positions[0]
    assert restated.quantity == Decimal(8)
    assert restated.cost_basis_price == Decimal(200)
    assert restated.mark_price == Decimal(100)
    assert restated.cost_basis_money == Decimal(1600)


def test_a_flex_statement_from_after_the_split_is_left_alone():
    pos = position("8", "200", "100")
    result = run(snapshot(pos, report_date=AFTER), "100")
    assert result.snapshot.positions[0] == pos


def test_a_late_broker_posting_is_restated_whatever_the_statement_date():
    """The statement's date is on or after the split but IBKR has not booked it."""
    result = run(snapshot(report_date=SPLIT_DAY), "100")
    assert result.snapshot.positions[0].quantity == Decimal(8)


def test_a_quote_still_from_before_the_split_defers_everything():
    """Runs land after midnight UTC, so on the split date the quote can still
    be the previous close. The date alone would scale a pre-split price."""
    result = run(snapshot(report_date=BEFORE), "810", today=SPLIT_DAY)
    assert result.peaks[TICKER] == "2400"
    assert result.snapshot.positions[0] == position()
    assert result.ledger[TICKER].stop.value == Decimal(1304)
    assert result.book[TICKER]["applied"] == []
    assert result.triggers == []


def test_a_missing_quote_defers_everything():
    result = apply_splits(snapshot(), {TICKER: entry()}, {TICKER: "2400"}, {},
                          tracked(), found(EIGHT_FOR_ONE), AFTER)
    assert result.book[TICKER]["applied"] == []
    assert result.peaks[TICKER] == "2400"


def test_a_failed_lookup_changes_nothing_and_is_retried():
    result = run(snapshot(), "100", lookup=lambda position, since: None)
    assert result.book[TICKER]["applied"] == []
    assert result.book[TICKER]["since"] == "2026-11-07"


def test_a_split_dated_in_the_future_is_ignored():
    result = run(snapshot(), "800", today=BEFORE)
    assert result.book[TICKER]["applied"] == []


def test_a_lookup_starts_no_earlier_than_the_holding():
    seen = {}

    def lookup(position, since):
        seen["since"] = since
        return []

    book = {TICKER: {"since": "2026-01-01", "applied": []}}
    run(snapshot(position(opened=dt.date(2026, 11, 10))), "800", book=book, lookup=lookup)
    assert seen["since"] == dt.date(2026, 11, 10)


def test_the_ledger_levels_are_scaled_in_memory():
    result = run(snapshot(), "100")
    restated = result.ledger[TICKER]
    assert restated.stop == Limit("<=", Decimal(163))
    assert restated.target == Limit(">=", Decimal(268))


def test_the_ledger_stays_scaled_until_it_is_restated_by_hand():
    first = run(snapshot(), "100")
    later = run(snapshot(position("8", "200", "100"), report_date=AFTER), "100",
                book=first.book, peaks=first.peaks)
    assert later.ledger[TICKER].stop.value == Decimal(163)


def test_a_ledger_restated_by_hand_is_not_scaled_twice():
    first = run(snapshot(), "100")
    ledger = {TICKER: entry("163", "268", adjusted_through=SPLIT_DAY)}
    later = run(snapshot(position("8", "200", "100"), report_date=AFTER), "100",
                book=first.book, peaks=first.peaks, ledger=ledger)
    assert later.ledger[TICKER].stop.value == Decimal(163)
    assert later.ledger[TICKER].target.value == Decimal(268)


def test_a_missing_stop_stays_missing():
    result = run(snapshot(), "100", ledger={TICKER: entry(stop=None)})
    assert result.ledger[TICKER].stop is None
    assert result.ledger[TICKER].target.value == Decimal(268)


def test_a_reverse_split_scales_the_other_way():
    one_for_ten = Split(SPLIT_DAY, Decimal("0.1"))
    result = run(snapshot(position("10", "20", "10")), "100",
                 peaks={TICKER: "30"}, ledger={TICKER: entry("15", "50")},
                 lookup=found(one_for_ten))
    assert result.snapshot.positions[0].quantity == Decimal(1)
    assert Decimal(result.peaks[TICKER]) == Decimal(300)
    assert result.ledger[TICKER].stop.value == Decimal(150)


def test_the_split_is_reported_once_with_the_new_levels():
    first = run(snapshot(), "100")
    assert [t.kind for t in first.triggers] == [SPLIT]
    message = first.triggers[0].message
    assert "1304" in message and "163" in message
    assert "268" in message
    assert "split_adjusted_through" in message
    later = run(snapshot(position("8", "200", "100"), report_date=AFTER), "100",
                book=first.book, peaks=first.peaks)
    assert later.triggers == []


def test_an_unledgered_position_still_gets_its_peak_and_quantity_restated():
    result = run(snapshot(), "100", ledger={})
    assert result.snapshot.positions[0].quantity == Decimal(8)
    assert Decimal(result.peaks[TICKER]) == Decimal(300)


def test_the_inputs_are_not_mutated():
    snap, peaks, book = snapshot(), {TICKER: "2400"}, tracked()
    run(snap, "100", book=book, peaks=peaks)
    assert peaks == {TICKER: "2400"}
    assert book == tracked()
    assert snap == snapshot()


def test_the_book_round_trips(tmp_path):
    path = tmp_path / "state" / "splits.json"
    assert load_book(path) == {}
    book = run(snapshot(), "100").book
    save_book(book, path)
    assert load_book(path) == book
    assert json.loads(path.read_text())[TICKER]["applied"] == [
        {"ex_date": "2026-11-19", "ratio": "8"}]


def test_a_crash_long_after_a_split_is_not_read_as_a_late_posting():
    """A -40% day makes the mark look closer to quote * 2 than to the quote.
    Only a statement near the split can be behind it."""
    old = Split(dt.date(2026, 3, 2), Decimal(2))
    book = {TICKER: {"since": "2026-01-01",
                     "applied": [{"ex_date": "2026-03-02", "ratio": "2"}]}}
    pos = position("2", "400", "100")
    result = run(snapshot(pos, report_date=AFTER), "60", book=book, lookup=found(old),
                 peaks={TICKER: "300"})
    assert result.snapshot.positions[0] == pos
