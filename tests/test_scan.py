import datetime as dt
from dataclasses import replace
from decimal import Decimal
from pathlib import Path

from portfolio_ledger.fetch_flex import Position, Snapshot
from portfolio_ledger.holdings import ValuedBook, ValuedHolding
from portfolio_ledger.ledger import LedgerEntry, Limit, StaleAfter
from portfolio_ledger.pricefeed import PriceResult, Quote
from portfolio_ledger.rules import (
    HarvestRules, HoldingsRules, NotifyRules, PriceRules, Rules, SizingRules,
    TriggerRules,
)
from portfolio_ledger.scan import (
    CONCENTRATION, CRYPTO_WEIGHT, NO_BASIS, NO_PRICE, RISK_LIMIT, STALE_HOLDINGS,
    STALENESS, SUB_SCALE, TAKE_PROFIT, TRIPWIRE, UNLEDGERED, evaluate, update_peaks,
)

TODAY = dt.date(2026, 9, 29)

RULES = Rules(
    sizing=SizingRules(target_count=10, floor_mult=Decimal("0.5"), cap_mult=Decimal("2.0")),
    triggers=TriggerRules(
        risk_limit_pct=Decimal("-25"), trailing_pct=Decimal("-25"), profit_target=None
    ),
    harvest=HarvestRules(Decimal("60000"), Decimal("200"), Decimal("0.04")),
    notify=NotifyRules("a@b.c", "d@e.f"),
    prices=PriceRules("yahoo", "finnhub"),
)


def position(ticker, qty, cost, mark, fx=Decimal("1")):
    exch, sym = ticker.split(":")
    return Position(
        ticker=ticker, symbol=sym, conid="1", currency="USD", description="",
        listing_exchange=exch, quantity=Decimal(qty), cost_basis_price=Decimal(cost),
        cost_basis_money=Decimal(qty) * Decimal(cost), mark_price=Decimal(mark),
        fx_rate_to_base=fx, open_date=dt.date(2026, 1, 1),
    )


def entry(ticker, stop=None, stale=None, target=None):
    return LedgerEntry(
        ticker=ticker, currency="USD", theme="t", conviction=5, stop=stop, target=target,
        stale_after=stale or StaleAfter(dt.date(2027, 1, 1), None), next_catalyst=None,
        wiki=None, thesis="", path=Path(f"ledger/{ticker}.md"),
    )


def snapshot(positions):
    total = sum((p.market_value_base for p in positions), Decimal(0))
    return Snapshot("U0", TODAY, positions, total, {"USD": Decimal("1"), "EUR": Decimal("1")})


def prices(**kw):
    return PriceResult(
        quotes={k: Quote(k, Decimal(v), "USD", "yahoo") for k, v in kw.items()}, gaps=[]
    )


def kinds(result, ticker):
    return {t.kind for t in result.triggers if t.ticker == ticker}


def test_nav_reported_is_the_nav_the_bands_used():
    """An unpriced position is valued at the broker mark for both, never dropped."""
    pos = [position("X:A", "100", "10", "10"), position("X:Y", "100", "10", "10")]
    result = evaluate(snapshot(pos), PriceResult(quotes={}, gaps=["A", "Y"]),
                      {p.ticker: entry(p.ticker) for p in pos}, {}, RULES, TODAY)
    assert result.nav == Decimal("2000")


def test_clean_book_fires_nothing():
    pos = [position(f"X:S{i}", "100", "10", "10") for i in range(10)]
    result = evaluate(snapshot(pos), prices(**{f"S{i}": "10" for i in range(10)}),
                      {p.ticker: entry(p.ticker) for p in pos}, {}, RULES, TODAY)
    assert result.triggers == []
    assert result.fired is False
    assert len(result.evidence) == 10


def test_risk_limit_fires_below_threshold_and_not_above():
    pos = [position("X:A", "100", "10", "7.4"), position("X:Y", "100", "10", "7.6")]
    ledger = {p.ticker: entry(p.ticker) for p in pos}
    result = evaluate(snapshot(pos), prices(A="7.4", Y="7.6"), ledger, {}, RULES, TODAY)
    assert RISK_LIMIT in kinds(result, "X:A")   # -26%
    assert RISK_LIMIT not in kinds(result, "X:Y")  # -24%


def test_risk_limit_boundary_is_inclusive():
    pos = [position("X:A", "100", "10", "7.5")]  # exactly -25%
    result = evaluate(snapshot(pos), prices(A="7.5"), {"X:A": entry("X:A")}, {}, RULES, TODAY)
    assert RISK_LIMIT in kinds(result, "X:A")


def test_stop_tripwire_fires_on_breach():
    pos = [position("X:A", "100", "10", "9")]
    ledger = {"X:A": entry("X:A", stop=Limit("<=", Decimal("9.5")))}
    result = evaluate(snapshot(pos), prices(A="9"), ledger, {}, RULES, TODAY)
    assert TRIPWIRE in kinds(result, "X:A")


def test_trailing_tripwire_uses_the_running_peak():
    pos = [position("X:A", "100", "10", "7")]
    peaks = {"X:A": "10"}  # -30% from peak
    result = evaluate(snapshot(pos), prices(A="7"), {"X:A": entry("X:A")}, peaks, RULES, TODAY)
    assert TRIPWIRE in kinds(result, "X:A")


def test_trailing_does_not_fire_within_threshold():
    pos = [position("X:A", "100", "10", "8")]
    result = evaluate(snapshot(pos), prices(A="8"), {"X:A": entry("X:A")},
                      {"X:A": "10"}, RULES, TODAY)  # -20%
    assert TRIPWIRE not in kinds(result, "X:A")


def test_concentration_and_sub_scale():
    big = position("X:BIG", "1000", "10", "10")    # 10_000 of 11_000 NAV
    small = position("X:SML", "100", "10", "10")   # 1_000
    pos = [big, small]
    ledger = {p.ticker: entry(p.ticker) for p in pos}
    result = evaluate(snapshot(pos), prices(BIG="10", SML="10"), ledger, {}, RULES, TODAY)
    # NAV 11_000, count 10 -> natural 1100, floor 550, cap 2200
    assert CONCENTRATION in kinds(result, "X:BIG")
    assert SUB_SCALE not in kinds(result, "X:SML")  # 1000 > floor 550


def test_staleness_fires_on_its_date():
    pos = [position("X:A", "100", "10", "10")]
    ledger = {"X:A": entry("X:A", stale=StaleAfter(TODAY, None))}
    result = evaluate(snapshot(pos), prices(A="10"), ledger, {}, RULES, TODAY)
    assert STALENESS in kinds(result, "X:A")


def test_missing_price_is_a_gap_and_never_untriggered():
    """The defining safety property: an unpriced position must not look calm."""
    pos = [position("X:A", "100", "10", "10")]
    result = evaluate(snapshot(pos), PriceResult(quotes={}, gaps=["A"]),
                      {"X:A": entry("X:A")}, {}, RULES, TODAY)
    assert "A" in result.gaps
    assert result.fired is True  # a gap must break silence
    record = next(e for e in result.evidence if e["ticker"] == "X:A")
    assert record["status"] == "no_price"
    assert "price" not in record


def test_position_with_no_ledger_entry_is_reported():
    pos = [position("X:A", "100", "10", "10")]
    result = evaluate(snapshot(pos), prices(A="10"), {}, {}, RULES, TODAY)
    assert result.fired is True
    assert any(t.kind == "unledgered" for t in result.triggers)


def test_update_peaks_is_monotonic():
    quotes = {"A": Quote("A", Decimal("12"), "USD", "yahoo")}
    assert update_peaks({"A": "10"}, quotes)["A"] == "12"
    assert update_peaks({"A": "15"}, quotes)["A"] == "15"
    assert update_peaks({}, quotes)["A"] == "12"


# --- currency mismatch: a wrong-exchange quote is missing data, not a price ---

def quote_in(symbol, price, currency):
    return PriceResult(
        quotes={symbol: Quote(symbol, Decimal(price), currency, "yahoo")}, gaps=[]
    )


def gbp_position(ticker, qty, cost, mark):
    exch, sym = ticker.split(":")
    return Position(
        ticker=ticker, symbol=sym, conid="1", currency="GBP", description="",
        listing_exchange=exch, quantity=Decimal(qty), cost_basis_price=Decimal(cost),
        cost_basis_money=Decimal(qty) * Decimal(cost), mark_price=Decimal(mark),
        fx_rate_to_base=Decimal("1"), open_date=dt.date(2026, 1, 1),
    )


def test_currency_mismatch_is_a_no_price_outcome_not_a_risk_limit():
    """LSE:BP priced off the NYSE ADR: a USD number against a GBP basis.

    The USD number sits 26% below the GBP basis purely because it is a
    different instrument. Reporting that as a risk limit breach would be a
    fabricated fact about the position.
    """
    pos = [gbp_position("LSE:BP", "100", "10", "10")]
    result = evaluate(snapshot(pos), quote_in("BP", "7.4", "USD"),
                      {"LSE:BP": entry("LSE:BP")}, {}, RULES, TODAY)
    assert NO_PRICE in kinds(result, "LSE:BP")
    assert RISK_LIMIT not in kinds(result, "LSE:BP")
    assert result.fired is True
    message = next(t.message for t in result.triggers if t.kind == NO_PRICE)
    assert "USD" in message and "GBP" in message
    record = next(e for e in result.evidence if e["ticker"] == "LSE:BP")
    assert record["status"] == "no_price"
    assert "price" not in record


def test_matching_currency_is_evaluated_normally():
    pos = [gbp_position("LSE:BP", "100", "10", "7.4")]
    result = evaluate(snapshot(pos), quote_in("BP", "7.4", "GBP"),
                      {"LSE:BP": entry("LSE:BP")}, {}, RULES, TODAY)
    assert NO_PRICE not in kinds(result, "LSE:BP")
    assert RISK_LIMIT in kinds(result, "LSE:BP")


def test_blank_quote_currency_is_still_used():
    """Only Yahoo populates currency; Finnhub hardcodes it. Do not fire on absence."""
    pos = [gbp_position("LSE:BP", "100", "10", "7.4")]
    result = evaluate(snapshot(pos), quote_in("BP", "7.4", ""),
                      {"LSE:BP": entry("LSE:BP")}, {}, RULES, TODAY)
    assert NO_PRICE not in kinds(result, "LSE:BP")
    assert RISK_LIMIT in kinds(result, "LSE:BP")


def test_mismatched_quote_is_not_used_to_value_the_book():
    """Missing data, consistently: the book falls back to the broker's mark."""
    pos = [gbp_position("LSE:BP", "100", "10", "10")]
    result = evaluate(snapshot(pos), quote_in("BP", "7.4", "USD"),
                      {"LSE:BP": entry("LSE:BP")}, {}, RULES, TODAY)
    assert result.nav == Decimal("1000")  # 100 * mark 10, not 100 * 7.4


# --- zero cost basis: IBKR reports one for spinoff and bonus shares ---

def test_zero_cost_basis_does_not_raise_and_is_reported():
    """A DivisionByZero here took down the whole run: no email, no alert file,
    no state write, and a green workflow. It must be a finding, not a crash."""
    pos = [position("X:A", "100", "0", "10")]
    result = evaluate(snapshot(pos), prices(A="10"), {"X:A": entry("X:A")},
                      {}, RULES, TODAY)
    assert NO_BASIS in kinds(result, "X:A")
    assert result.fired is True
    record = next(e for e in result.evidence if e["ticker"] == "X:A")
    assert record["pnl_pct"] is None


def test_zero_cost_basis_suppresses_only_the_risk_limit():
    """P&L is uncomputable; the stop, the bands and staleness are not."""
    pos = [position("X:A", "100", "0", "10")]
    ledger = {"X:A": entry("X:A", stop=Limit("<=", Decimal("12")),
                           stale=StaleAfter(TODAY, None))}
    result = evaluate(snapshot(pos), prices(A="10"), ledger, {}, RULES, TODAY)
    fired = kinds(result, "X:A")
    assert RISK_LIMIT not in fired
    assert TRIPWIRE in fired
    assert STALENESS in fired


def test_zero_cost_basis_is_reported_even_without_a_ledger_entry():
    pos = [position("X:A", "100", "0", "10")]
    result = evaluate(snapshot(pos), prices(A="10"), {}, {}, RULES, TODAY)
    assert NO_BASIS in kinds(result, "X:A")
    assert UNLEDGERED in kinds(result, "X:A")


# --- staleness is edge-triggered: alert fatigue is the enemy ---

def _state(evidence_rows, triggers=()):
    return {"evidence": list(evidence_rows), "triggers": list(triggers)}


def stale_scan(previous_state):
    pos = [position("X:A", "100", "10", "10")]
    ledger = {"X:A": entry("X:A", stale=StaleAfter(dt.date(2026, 9, 1), None))}
    return evaluate(snapshot(pos), prices(A="10"), ledger, {}, RULES, TODAY,
                    previous_state=previous_state)


def test_staleness_fires_on_the_day_it_elapses():
    assert STALENESS in kinds(stale_scan(None), "X:A")


def test_staleness_does_not_refire_on_a_second_consecutive_scan():
    """Level-triggered, this emailed, opened an issue and committed an alert
    every weekday forever until the ledger was hand-edited."""
    first = stale_scan(None)
    assert STALENESS not in kinds(stale_scan(_state(first.evidence)), "X:A")


def test_staleness_stays_quiet_on_every_later_scan_not_every_other_one():
    """Read from the triggers list, a quiet day erased the memory and the
    next scan reported it again: it fired every second scan for weeks."""
    state = _state(stale_scan(None).evidence)
    for _ in range(4):
        result = stale_scan(state)
        assert STALENESS not in kinds(result, "X:A")
        state = _state(result.evidence)


def test_staleness_fires_again_for_a_new_stale_after_date():
    yesterday = _state([{"ticker": "X:A", "stale_after": "2026-08-01"}])
    assert STALENESS in kinds(stale_scan(yesterday), "X:A")


def test_a_suppressed_staleness_stays_visible_in_the_evidence():
    """The condition must stay provable in last_scan.json either way."""
    result = stale_scan(_state(stale_scan(None).evidence))
    record = next(e for e in result.evidence if e["ticker"] == "X:A")
    assert record["stale_after"] == "2026-09-01"
    assert record["staleness_reported_previously"] is True


def test_another_tickers_staleness_does_not_suppress_this_one():
    yesterday = _state([{"ticker": "X:OTHER", "stale_after": "2026-09-01"}])
    assert STALENESS in kinds(stale_scan(yesterday), "X:A")


# --- edge-triggering for the continuous classes ---------------------------
#
# Staleness is binary, so a pure edge-trigger loses nothing. Risk
# limit and the tripwires are continuous: a position can go from -26% to -60%,
# and suppressing that would hide real news. These re-fire on material
# deterioration and stay quiet otherwise.


def test_risk_limit_does_not_refire_at_the_same_level():
    snap = snapshot([position("NASDAQ:AAA", "10", "100", "60")])
    led = {"NASDAQ:AAA": entry("NASDAQ:AAA")}
    previous = _state([{"ticker": "NASDAQ:AAA", "risk_limit_fired_at": "-40.0"}])
    result = evaluate(snap, prices(AAA="60"), led, {}, RULES, TODAY,
                      previous_state=previous)
    assert RISK_LIMIT not in kinds(result, "NASDAQ:AAA")


def test_risk_limit_refires_when_it_materially_worsens():
    snap = snapshot([position("NASDAQ:AAA", "10", "100", "45")])
    led = {"NASDAQ:AAA": entry("NASDAQ:AAA")}
    previous = _state([{"ticker": "NASDAQ:AAA", "risk_limit_fired_at": "-40.0"}])
    # -55 is 15pp worse than the -40 it last fired at, past renotify_pct of 10.
    result = evaluate(snap, prices(AAA="45"), led, {}, RULES, TODAY,
                      previous_state=previous)
    assert RISK_LIMIT in kinds(result, "NASDAQ:AAA")


def test_risk_limit_fires_the_first_time_with_no_previous_state():
    snap = snapshot([position("NASDAQ:AAA", "10", "100", "60")])
    led = {"NASDAQ:AAA": entry("NASDAQ:AAA")}
    result = evaluate(snap, prices(AAA="60"), led, {}, RULES, TODAY,
                      previous_state=None)
    assert RISK_LIMIT in kinds(result, "NASDAQ:AAA")


def test_trailing_tripwire_does_not_refire_at_the_same_level():
    snap = snapshot([position("NASDAQ:AAA", "10", "100", "50")])
    led = {"NASDAQ:AAA": entry("NASDAQ:AAA")}
    previous = _state([{"ticker": "NASDAQ:AAA", "trailing_fired_at": "-50.0"}])
    result = evaluate(snap, prices(AAA="50"), led, {"NASDAQ:AAA": "100"}, RULES,
                      TODAY, previous_state=previous)
    assert TRIPWIRE not in kinds(result, "NASDAQ:AAA")


def test_trailing_tripwire_refires_when_the_drawdown_deepens():
    snap = snapshot([position("NASDAQ:AAA", "10", "100", "35")])
    led = {"NASDAQ:AAA": entry("NASDAQ:AAA")}
    previous = _state([{"ticker": "NASDAQ:AAA", "trailing_fired_at": "-50.0"}])
    result = evaluate(snap, prices(AAA="35"), led, {"NASDAQ:AAA": "100"}, RULES,
                      TODAY, previous_state=previous)
    assert TRIPWIRE in kinds(result, "NASDAQ:AAA")


def test_stop_tripwire_does_not_refire_at_the_same_level():
    stop = Limit(op="<=", value=Decimal("80"))
    snap = snapshot([position("NASDAQ:AAA", "10", "100", "79")])
    led = {"NASDAQ:AAA": entry("NASDAQ:AAA", stop=stop)}
    previous = _state([{"ticker": "NASDAQ:AAA", "stop_fired_at": "-1.3"}])
    result = evaluate(snap, prices(AAA="79"), led, {}, RULES, TODAY,
                      previous_state=previous)
    assert TRIPWIRE not in kinds(result, "NASDAQ:AAA")


def test_a_suppressed_trigger_is_still_provable_from_the_evidence():
    """Silence must stay a verified claim, by design."""
    snap = snapshot([position("NASDAQ:AAA", "10", "100", "60")])
    led = {"NASDAQ:AAA": entry("NASDAQ:AAA")}
    previous = _state([{"ticker": "NASDAQ:AAA", "risk_limit_fired_at": "-40.0"}])
    result = evaluate(snap, prices(AAA="60"), led, {}, RULES, TODAY,
                      previous_state=previous)
    row = next(r for r in result.evidence if r["ticker"] == "NASDAQ:AAA")
    # The condition is still true and still recorded...
    assert Decimal(row["pnl_pct"]) <= RULES.triggers.risk_limit_pct
    # ...the level it last fired at is carried forward, so the suppression is
    # attributable rather than an absence.
    assert row["risk_limit_fired_at"] == "-40.0"
    assert row["risk_limit_suppressed"] is True


def test_a_cleared_condition_fires_again_when_it_returns():
    """Recovering above the limit must reset the latch, or the next breach is silent."""
    led = {"NASDAQ:AAA": entry("NASDAQ:AAA")}
    previous = _state([{"ticker": "NASDAQ:AAA", "risk_limit_fired_at": "-40.0"}])

    recovered = snapshot([position("NASDAQ:AAA", "10", "100", "95")])
    mid = evaluate(recovered, prices(AAA="95"), led, {}, RULES, TODAY,
                   previous_state=previous)
    row = next(r for r in mid.evidence if r["ticker"] == "NASDAQ:AAA")
    assert "risk_limit_fired_at" not in row

    breached = snapshot([position("NASDAQ:AAA", "10", "100", "70")])
    again = evaluate(breached, prices(AAA="70"), led, {}, RULES, TODAY,
                     previous_state=_state(mid.evidence))
    assert RISK_LIMIT in kinds(again, "NASDAQ:AAA")


REARM = replace(RULES, triggers=replace(RULES.triggers, rearm_pct=Decimal("5")))


def sub_scale_scan(previous_state=None, aaa_qty="1", led=None, rules=RULES, today=TODAY):
    # A lone position IS the NAV, so it can never be sub-scale - it needs a
    # large sibling to sit below the floor of. Floor here: 10100/10*0.5 = 505.
    snap = snapshot([position("NASDAQ:BIG", "100", "100", "100"),
                     position("NASDAQ:AAA", aaa_qty, "100", "100")])
    led = led or {t: entry(t) for t in ("NASDAQ:BIG", "NASDAQ:AAA")}
    return evaluate(snap, prices(BIG="100", AAA="100"), led, {}, rules, today,
                    previous_state=previous_state)


def test_sub_scale_fires_once_not_every_run():
    """Repeated every night, a position held sub-scale on purpose keeps the
    email coming daily and nothing in it is news."""
    first = sub_scale_scan()
    assert SUB_SCALE in kinds(first, "NASDAQ:AAA")
    second = sub_scale_scan(_state(first.evidence))
    assert SUB_SCALE not in kinds(second, "NASDAQ:AAA")
    row = next(r for r in second.evidence if r["ticker"] == "NASDAQ:AAA")
    assert row["sub_scale_suppressed"] is True


def test_sub_scale_refires_when_it_falls_further_below_the_floor():
    # 100 EUR is 80% under the 505 floor; it last spoke at 50% under.
    previous = _state([{"ticker": "NASDAQ:AAA", "sub_scale_fired_at": "-50.0"}])
    assert SUB_SCALE in kinds(sub_scale_scan(previous), "NASDAQ:AAA")


def test_concentration_fires_once_not_every_run():
    snap = snapshot([position("X:A", "100", "10", "10")]
                    + [position(f"X:S{i}", "10", "10", "10") for i in range(9)])
    pr = prices(A="10", **{f"S{i}": "10" for i in range(9)})
    led = {p.ticker: entry(p.ticker) for p in snap.positions}
    first = evaluate(snap, pr, led, {}, RULES, TODAY)
    assert CONCENTRATION in kinds(first, "X:A")
    second = evaluate(snap, pr, led, {}, RULES, TODAY, previous_state=_state(first.evidence))
    assert CONCENTRATION not in kinds(second, "X:A")


# --- the rearm margin -------------------------------------------------------


def test_with_a_rearm_margin_a_shallow_recovery_keeps_the_latch():
    """A position bobbing around -25% - -27, -24, -27, -24 - is never 10
    points worse, yet without a margin each dip back under reads as new."""
    led = {"NASDAQ:AAA": entry("NASDAQ:AAA")}
    previous = _state([{"ticker": "NASDAQ:AAA", "risk_limit_fired_at": "-27.0"}])
    bobbed = evaluate(snapshot([position("NASDAQ:AAA", "10", "100", "77")]),
                      prices(AAA="77"), led, {}, REARM, TODAY, previous_state=previous)
    row = next(r for r in bobbed.evidence if r["ticker"] == "NASDAQ:AAA")
    assert row["risk_limit_fired_at"] == "-27.0"
    assert row["risk_limit_rearming"] is True
    back = evaluate(snapshot([position("NASDAQ:AAA", "10", "100", "74")]),
                    prices(AAA="74"), led, {}, REARM, TODAY,
                    previous_state=_state(bobbed.evidence))
    assert RISK_LIMIT not in kinds(back, "NASDAQ:AAA")


def test_with_a_rearm_margin_a_real_recovery_clears_the_latch():
    led = {"NASDAQ:AAA": entry("NASDAQ:AAA")}
    previous = _state([{"ticker": "NASDAQ:AAA", "risk_limit_fired_at": "-27.0"}])
    # -19% is more than 5 points clear of -25%.
    clear = evaluate(snapshot([position("NASDAQ:AAA", "10", "100", "81")]),
                     prices(AAA="81"), led, {}, REARM, TODAY, previous_state=previous)
    row = next(r for r in clear.evidence if r["ticker"] == "NASDAQ:AAA")
    assert "risk_limit_fired_at" not in row
    again = evaluate(snapshot([position("NASDAQ:AAA", "10", "100", "74")]),
                     prices(AAA="74"), led, {}, REARM, TODAY,
                     previous_state=_state(clear.evidence))
    assert RISK_LIMIT in kinds(again, "NASDAQ:AAA")


def test_rearm_margin_applies_to_the_stop():
    """A price a hair under the stop, a hair over, a hair under again."""
    stop = Limit(op="<=", value=Decimal("100"))
    led = {"NASDAQ:AAA": entry("NASDAQ:AAA", stop=stop)}
    previous = _state([{"ticker": "NASDAQ:AAA", "stop_fired_at": "-0.5"}])
    above = evaluate(snapshot([position("NASDAQ:AAA", "10", "100", "102")]),
                     prices(AAA="102"), led, {}, REARM, TODAY, previous_state=previous)
    under = evaluate(snapshot([position("NASDAQ:AAA", "10", "100", "99.9")]),
                     prices(AAA="99.9"), led, {}, REARM, TODAY,
                     previous_state=_state(above.evidence))
    assert TRIPWIRE not in kinds(under, "NASDAQ:AAA")


def test_an_unpriced_day_does_not_forget_a_latch():
    led = {"NASDAQ:AAA": entry("NASDAQ:AAA")}
    previous = _state([{"ticker": "NASDAQ:AAA", "risk_limit_fired_at": "-40.0"}])
    snap = snapshot([position("NASDAQ:AAA", "10", "100", "60")])
    gap = evaluate(snap, PriceResult(quotes={}, gaps=["AAA"]), led, {}, RULES, TODAY,
                   previous_state=previous)
    again = evaluate(snap, prices(AAA="60"), led, {}, RULES, TODAY,
                     previous_state=_state(gap.evidence))
    assert RISK_LIMIT not in kinds(again, "NASDAQ:AAA")


# --- accepted in the ledger -------------------------------------------------


def accepting(ticker, **kinds_until):
    return replace(entry(ticker), accepted=kinds_until)


def test_an_accepted_condition_is_silent_but_stays_in_the_evidence():
    led = {"NASDAQ:BIG": entry("NASDAQ:BIG"),
           "NASDAQ:AAA": accepting("NASDAQ:AAA", sub_scale=dt.date(2026, 10, 31))}
    result = sub_scale_scan(led=led)
    assert SUB_SCALE not in kinds(result, "NASDAQ:AAA")
    row = next(r for r in result.evidence if r["ticker"] == "NASDAQ:AAA")
    assert row["sub_scale_accepted_until"] == "2026-10-31"
    assert row["band"] == "sub_scale"


def test_an_acceptance_lapses_the_day_after_its_date():
    led = {"NASDAQ:BIG": entry("NASDAQ:BIG"),
           "NASDAQ:AAA": accepting("NASDAQ:AAA", sub_scale=TODAY)}
    quiet = sub_scale_scan(led=led)
    assert SUB_SCALE not in kinds(quiet, "NASDAQ:AAA")
    lapsed = sub_scale_scan(_state(quiet.evidence), led=led,
                            today=TODAY + dt.timedelta(days=1))
    assert SUB_SCALE in kinds(lapsed, "NASDAQ:AAA")


def test_accepting_one_kind_does_not_silence_another():
    led = {"NASDAQ:AAA": accepting("NASDAQ:AAA", sub_scale=dt.date(2027, 1, 1))}
    result = evaluate(snapshot([position("NASDAQ:AAA", "10", "100", "60")]),
                      prices(AAA="60"), led, {}, RULES, TODAY)
    assert RISK_LIMIT in kinds(result, "NASDAQ:AAA")


def test_accepting_tripwire_covers_stop_and_trailing():
    stop = Limit(op="<=", value=Decimal("80"))
    led = {"NASDAQ:AAA": replace(entry("NASDAQ:AAA", stop=stop),
                                 accepted={"tripwire": dt.date(2027, 1, 1)})}
    result = evaluate(snapshot([position("NASDAQ:AAA", "10", "100", "50")]),
                      prices(AAA="50"), led, {"NASDAQ:AAA": "100"}, RULES, TODAY)
    assert TRIPWIRE not in kinds(result, "NASDAQ:AAA")


# 10 positions x 1000 EUR: nav_equity 10000, natural 1000, floor 500, cap 2000.
EQUITY_TICKERS = [f"X:{letter}" for letter in "ABCDEFGHIJ"]


def equity_book():
    positions = [position(t, "100", "10", "10") for t in EQUITY_TICKERS]
    return (
        snapshot(positions),
        prices(**{t.split(":")[1]: "10" for t in EQUITY_TICKERS}),
        {t: entry(t) for t in EQUITY_TICKERS},
    )


def declared(value, as_of=TODAY, ticker="CRYPTO:XCN", basis=None, theme="Crypto"):
    """A ValuedBook holding one position worth `value` in the base currency.

    Uses the real ValuedHolding: quantity 1 at `value` with an FX rate of 1, so
    value_base is exactly `value` and the arithmetic under test is the scan's,
    not a stub's.
    """
    return ValuedBook(as_of=as_of, holdings=[ValuedHolding(
        ticker=ticker, quantity=Decimal(1), currency="USD", theme=theme,
        price=value, fx_rate_to_base=Decimal(1), source="fake",
        cost_basis_price=basis,
    )])


def rules_with(max_weight_pct=Decimal("30"), stale_after_days=30):
    return replace(RULES, holdings=HoldingsRules(
        stale_after_days=stale_after_days, max_weight_pct=max_weight_pct))


def test_declared_holdings_raise_nav_total_but_never_move_the_bands():
    """The regression guard for equity-only sizing bands, and the most important test here.

    compute_bands divides by target_count, which counts EQUITIES. Feeding the
    combined NAV in would take natural from 1000 to 5000 and the floor from 500
    to 2500, turning all ten normal equity positions into sub_scale - spurious
    alerts on equities, while real equity concentration goes unreported because
    the cap rose with it.
    """
    snap, pr, ledger = equity_book()
    bare = evaluate(snap, pr, ledger, {}, RULES, TODAY)
    with_crypto = evaluate(snap, pr, ledger, {}, rules_with(), TODAY,
                           declared=declared(Decimal("40000")))

    assert bare.nav == Decimal("10000")
    assert with_crypto.nav_equity == Decimal("10000"), "bands must not move"
    assert with_crypto.nav == Decimal("50000"), "the total must include the sleeve"

    # The proof: a 5x larger total did not reclassify a single equity position.
    assert not [t for t in bare.triggers if t.kind == SUB_SCALE]
    assert not [t for t in with_crypto.triggers if t.kind == SUB_SCALE]
    assert not [t for t in with_crypto.triggers if t.kind == CONCENTRATION]


def test_equity_triggers_are_unchanged_by_a_declared_sleeve():
    """Nothing about the equity sleeve's judgement may change because a coin
    was declared beside it."""
    snap, pr, ledger = equity_book()
    bare = evaluate(snap, pr, ledger, {}, RULES, TODAY)
    with_crypto = evaluate(snap, pr, ledger, {}, rules_with(), TODAY,
                           declared=declared(Decimal("40000")))
    equity_only = lambda r: sorted(
        (t.ticker, t.kind) for t in r.triggers if t.ticker in EQUITY_TICKERS)
    assert equity_only(with_crypto) == equity_only(bare)


def test_nav_equals_nav_equity_when_nothing_is_declared():
    snap, pr, ledger = equity_book()
    result = evaluate(snap, pr, ledger, {}, RULES, TODAY)
    assert result.nav == result.nav_equity == Decimal("10000")


def test_a_declared_holding_gets_an_evidence_row_tagged_manual():
    snap, pr, ledger = equity_book()
    result = evaluate(snap, pr, ledger, {}, rules_with(), TODAY,
                      declared=declared(Decimal("1000"), basis=Decimal("800")))
    row = next(r for r in result.evidence if r["ticker"] == "CRYPTO:XCN")
    assert row["provenance"] == "manual"
    assert row["status"] == "ok"
    assert row["theme"] == "Crypto"
    assert row["value_base"] == "1000.00"
    # 1000/800 - 1 = 25%
    assert row["pnl_pct"] == "25.0"
    # The weight denominators have their own test - see
    # test_weights_are_relative_to_their_own_sleeve, which carries what used
    # to be asserted here when both sleeves were weighed against nav_total.


def test_weights_are_relative_to_their_own_sleeve():
    """Each position is weighed against the pool it is actually managed in.

    This REVERSES an earlier design, which put every weight over
    nav_total. The sizing rule is untouched and must stay that way -
    bands still come off nav_equity alone. The reason for the reversal: a
    percentage over the combined NAV sat next to a floor and a cap derived
    from the equity NAV, so the number and the band it was judged against had
    different denominators. On this book an equity is 10% of the equity sleeve
    but 9.1% of the total, and the crypto sleeve's only coin is 100% of the
    crypto sleeve but 9.1% of the total - and 9.1% is the answer to a question
    nobody asked.
    """
    snap, pr, ledger = equity_book()
    result = evaluate(snap, pr, ledger, {}, rules_with(), TODAY,
                      declared=declared(Decimal("1000"), basis=Decimal("800")))

    # 1000 of the 10000 equity sleeve, NOT of the 11000 total.
    equity_row = next(r for r in result.evidence if r["ticker"] == "X:A")
    assert equity_row["weight_pct"] == "10.0"

    # The sleeve's only coin is the whole sleeve.
    crypto_row = next(r for r in result.evidence if r["ticker"] == "CRYPTO:XCN")
    assert crypto_row["weight_pct"] == "100.0"


def test_every_row_records_which_sleeve_its_weight_is_a_share_of():
    """A bare percentage whose denominator has to be inferred is how two
    sleeves' weights get compared as though they were the same number."""
    snap, pr, ledger = equity_book()
    result = evaluate(snap, pr, ledger, {}, rules_with(), TODAY,
                      declared=declared(Decimal("1000")))
    basis = {r["ticker"]: r["weight_basis"] for r in result.evidence}
    assert basis["X:A"] == "equity"
    assert basis["CRYPTO:XCN"] == "crypto"


def test_a_declared_holding_without_a_basis_reports_unknown_pnl_and_fires_nothing():
    """no_basis exists to flag a DISABLED risk limit. There is no risk limit on
    a declared holding, so there is nothing to flag."""
    snap, pr, ledger = equity_book()
    result = evaluate(snap, pr, ledger, {}, rules_with(), TODAY,
                      declared=declared(Decimal("1000")))
    row = next(r for r in result.evidence if r["ticker"] == "CRYPTO:XCN")
    assert row["pnl_pct"] is None
    assert row["cost_basis_price"] is None
    assert kinds(result, "CRYPTO:XCN") == set()


def test_a_collapsed_declared_holding_fires_no_per_position_trigger():
    """-60% on a coin fires nothing. The -25% thresholds were calibrated for
    equities; on XCN that is an ordinary week, and firing would be wallpaper."""
    snap, pr, ledger = equity_book()
    result = evaluate(snap, pr, ledger, {}, rules_with(), TODAY,
                      declared=declared(Decimal("400"), basis=Decimal("1000")))
    row = next(r for r in result.evidence if r["ticker"] == "CRYPTO:XCN")
    assert row["pnl_pct"] == "-60.0"
    assert kinds(result, "CRYPTO:XCN") == set()


def test_a_tiny_declared_holding_is_not_sub_scale():
    """A satellite alt is deliberately below any equity floor. Band
    classification is meaningless for it, so it must not be classified."""
    snap, pr, ledger = equity_book()
    result = evaluate(snap, pr, ledger, {}, rules_with(), TODAY,
                      declared=declared(Decimal("10")))
    assert kinds(result, "CRYPTO:XCN") == set()


def test_crypto_weight_fires_above_the_cap():
    """40000 of 50000 is 80%, well past a 30% cap. One threshold, at the level
    where the judgement actually sits."""
    snap, pr, ledger = equity_book()
    result = evaluate(snap, pr, ledger, {}, rules_with(Decimal("30")), TODAY,
                      declared=declared(Decimal("40000")))
    fired = [t for t in result.triggers if t.kind == CRYPTO_WEIGHT]
    assert len(fired) == 1
    assert fired[0].detail["weight_pct"] == "80.0"
    assert fired[0].detail["max_weight_pct"] == "30"


def test_crypto_weight_does_not_fire_below_the_cap():
    """1000 of 11000 is 9.1%."""
    snap, pr, ledger = equity_book()
    result = evaluate(snap, pr, ledger, {}, rules_with(Decimal("30")), TODAY,
                      declared=declared(Decimal("1000")))
    assert not [t for t in result.triggers if t.kind == CRYPTO_WEIGHT]


def test_crypto_weight_boundary_is_inclusive_normal():
    """Exactly at the cap is not over it, matching sizing.classify's
    convention. 10000 of 20000 is exactly 50%."""
    snap, pr, ledger = equity_book()
    result = evaluate(snap, pr, ledger, {}, rules_with(Decimal("50")), TODAY,
                      declared=declared(Decimal("10000")))
    assert not [t for t in result.triggers if t.kind == CRYPTO_WEIGHT]


def test_a_null_max_weight_disables_crypto_weight():
    snap, pr, ledger = equity_book()
    result = evaluate(snap, pr, ledger, {}, rules_with(None), TODAY,
                      declared=declared(Decimal("40000")))
    assert not [t for t in result.triggers if t.kind == CRYPTO_WEIGHT]


def test_stale_holdings_fires_once_as_of_is_too_old():
    """A hand-kept quantity is a fact outside IBKR, so drift is possible.
    Visible staleness is what replaces the structural guarantee."""
    snap, pr, ledger = equity_book()
    old = TODAY - dt.timedelta(days=31)
    result = evaluate(snap, pr, ledger, {}, rules_with(stale_after_days=30), TODAY,
                      declared=declared(Decimal("1000"), as_of=old))
    fired = [t for t in result.triggers if t.kind == STALE_HOLDINGS]
    assert len(fired) == 1
    assert fired[0].detail["as_of"] == old.isoformat()
    assert fired[0].detail["age_days"] == "31"


def test_stale_holdings_does_not_fire_on_the_boundary():
    """Exactly at the limit is not yet stale."""
    snap, pr, ledger = equity_book()
    edge = TODAY - dt.timedelta(days=30)
    result = evaluate(snap, pr, ledger, {}, rules_with(stale_after_days=30), TODAY,
                      declared=declared(Decimal("1000"), as_of=edge))
    assert not [t for t in result.triggers if t.kind == STALE_HOLDINGS]


def test_no_holdings_rules_means_no_sleeve_triggers():
    """A declared book with no thresholds configured must not invent them.
    run_scan refuses this combination outright; evaluate stays silent rather
    than defaulting."""
    snap, pr, ledger = equity_book()
    result = evaluate(snap, pr, ledger, {}, RULES, TODAY,
                      declared=declared(Decimal("40000"), as_of=dt.date(2020, 1, 1)))
    assert not [t for t in result.triggers
                if t.kind in (CRYPTO_WEIGHT, STALE_HOLDINGS)]
    # The sleeve still reaches NAV: omitting it is the failure this prevents.
    assert result.nav == Decimal("50000")


def test_a_crypto_ticker_does_not_collide_with_an_equity_of_the_same_symbol():
    """Evidence and peaks are keyed by ticker. The CRYPTO: namespace is what
    keeps a coin and a same-named equity listing distinct."""
    positions = [position("NASDAQ:XCN", "100", "10", "10")]
    snap = snapshot(positions)
    result = evaluate(snap, prices(XCN="10"), {"NASDAQ:XCN": entry("NASDAQ:XCN")},
                      {}, rules_with(), TODAY,
                      declared=declared(Decimal("500")))
    tickers = [r["ticker"] for r in result.evidence]
    assert sorted(tickers) == ["CRYPTO:XCN", "NASDAQ:XCN"]
    equity_row = next(r for r in result.evidence if r["ticker"] == "NASDAQ:XCN")
    assert "provenance" not in equity_row


# --- stale_holdings is edge-triggered, not level-triggered (I2) -----------
#
# It is a binary date comparison that cannot change except by a file edit, so
# it belongs with ledger staleness (fires once, on the day it elapses), not
# with sub_scale (fires every day because it rides a moving market). Read
# from the previous *evidence*, never the previous *triggers* list - that
# list only contains what fired, so one suppressed day reads empty and the
# condition would re-fire the day after, exactly the oscillation left
# deliberately unfixed in the ledger staleness path.

def test_stale_holdings_fires_on_the_first_run_with_no_previous_state():
    snap, pr, ledger = equity_book()
    old = TODAY - dt.timedelta(days=31)
    result = evaluate(snap, pr, ledger, {}, rules_with(stale_after_days=30), TODAY,
                      declared=declared(Decimal("1000"), as_of=old))
    assert STALE_HOLDINGS in [t.kind for t in result.triggers]


def test_stale_holdings_does_not_fire_on_a_second_consecutive_run():
    """The previous run's evidence already carries the flag, so this run must
    stay quiet - the property reported_previously (triggers-based) lacks."""
    snap, pr, ledger = equity_book()
    old = TODAY - dt.timedelta(days=31)
    rules = rules_with(stale_after_days=30)
    first = evaluate(snap, pr, ledger, {}, rules, TODAY,
                     declared=declared(Decimal("1000"), as_of=old))
    assert STALE_HOLDINGS in [t.kind for t in first.triggers]

    previous_state = {"evidence": first.evidence, "triggers": []}
    second = evaluate(snap, pr, ledger, {}, rules, TODAY,
                      previous_state=previous_state,
                      declared=declared(Decimal("1000"), as_of=old))
    assert STALE_HOLDINGS not in [t.kind for t in second.triggers]


def test_a_suppressed_stale_holdings_stays_visible_in_the_evidence():
    """Suppression must be provable, not an absence - and must still be
    provable on the run that is itself suppressed, so a third run can see it
    too."""
    snap, pr, ledger = equity_book()
    old = TODAY - dt.timedelta(days=31)
    rules = rules_with(stale_after_days=30)
    first = evaluate(snap, pr, ledger, {}, rules, TODAY,
                     declared=declared(Decimal("1000"), as_of=old))
    previous_state = {"evidence": first.evidence, "triggers": []}
    second = evaluate(snap, pr, ledger, {}, rules, TODAY,
                      previous_state=previous_state,
                      declared=declared(Decimal("1000"), as_of=old))
    row = next(r for r in second.evidence if r["ticker"] == "CRYPTO:XCN")
    assert row["stale_holdings_reported"] is True


def test_a_declared_holding_gets_no_peak_entry():
    """No trailing tripwire means no reason to seed a peak, so
    peaks.json stays equity-only and no from_peak is computed."""
    snap, pr, ledger = equity_book()
    result = evaluate(snap, pr, ledger, {"CRYPTO:XCN": "99999"}, rules_with(), TODAY,
                      declared=declared(Decimal("10")))
    row = next(r for r in result.evidence if r["ticker"] == "CRYPTO:XCN")
    assert "from_peak_pct" not in row
    assert kinds(result, "CRYPTO:XCN") == set()


def test_take_profit_fires_at_the_target_inclusive():
    pos = [position("X:A", "100", "10", "15")]
    ledger = {"X:A": entry("X:A", target=Limit(">=", Decimal("15")))}
    result = evaluate(snapshot(pos), prices(A="15"), ledger, {}, RULES, TODAY)
    assert TAKE_PROFIT in kinds(result, "X:A")


def test_take_profit_does_not_fire_below_the_target():
    pos = [position("X:A", "100", "10", "14.9")]
    ledger = {"X:A": entry("X:A", target=Limit(">=", Decimal("15")))}
    result = evaluate(snapshot(pos), prices(A="14.9"), ledger, {}, RULES, TODAY)
    assert TAKE_PROFIT not in kinds(result, "X:A")


def test_take_profit_message_names_the_three_decisions_and_the_realised_gain():
    pos = [position("X:A", "100", "10", "16")]
    ledger = {"X:A": entry("X:A", target=Limit(">=", Decimal("15")))}
    result = evaluate(snapshot(pos), prices(A="16"), ledger, {}, RULES, TODAY)
    [t] = [t for t in result.triggers if t.kind == TAKE_PROFIT]
    for word in ("trim", "close", "raise the target"):
        assert word in t.message
    assert t.message.endswith(
        "decide: trim, close, or hold and raise the target. A trim or close realises a gain")
    assert "docs/" not in t.message
    assert t.detail == {"price": "16", "target": "15"}


def test_take_profit_speaks_once_then_again_further_above_the_target():
    ledger = {"X:A": entry("X:A", target=Limit(">=", Decimal("15")))}
    first = evaluate(snapshot([position("X:A", "100", "10", "16")]), prices(A="16"),
                     ledger, {}, RULES, TODAY)
    second = evaluate(snapshot([position("X:A", "100", "10", "16")]), prices(A="16"),
                      ledger, {}, RULES, TODAY, previous_state=_state(first.evidence))
    assert TAKE_PROFIT not in kinds(second, "X:A")
    higher = evaluate(snapshot([position("X:A", "100", "10", "19")]), prices(A="19"),
                      ledger, {}, RULES, TODAY, previous_state=_state(second.evidence))
    assert TAKE_PROFIT in kinds(higher, "X:A")


def test_no_target_means_no_take_profit():
    pos = [position("X:A", "100", "10", "100")]
    result = evaluate(snapshot(pos), prices(A="100"), {"X:A": entry("X:A")}, {}, RULES, TODAY)
    assert TAKE_PROFIT not in kinds(result, "X:A")
