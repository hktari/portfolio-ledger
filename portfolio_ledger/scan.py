"""Trigger evaluation: a pure function over facts, decisions and rules.

A price level is a tripwire, not a sell signal - the judgement stays with
the person who holds the thesis. The scan's job is to notice.
"""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation

from portfolio_ledger.pricefeed import PriceResult
from portfolio_ledger.moves import (
    COIN_SPECIFIC, STOCK_SPECIFIC, measure, same_run, strongest,
)
# Aliased deliberately: sizing.SUB_SCALE is a band classification, scan.SUB_SCALE
# below is a trigger kind. Same string, two different vocabularies.
from portfolio_ledger.sizing import OVER_CAP, SUB_SCALE as SUB_SCALE_BAND, classify, compute_bands

TRIPWIRE = "tripwire"
RISK_LIMIT = "risk_limit"
CONCENTRATION = "concentration"
SUB_SCALE = "sub_scale"
STALENESS = "staleness"
UNLEDGERED = "unledgered"
NO_PRICE = "no_price"
NO_BASIS = "no_basis"
CRYPTO_WEIGHT = "crypto_weight"
STALE_HOLDINGS = "stale_holdings"
TAKE_PROFIT = "take_profit"
HEALTH_FACTOR = "health_factor"
MOVE = "move"
SPLIT = "split"

# Mirrors portfolio_ledger.holdings.MANUAL. Duplicated deliberately: holdings.py
# imports currency_mismatch from this module, so importing back would cycle.
MANUAL_PROVENANCE = "manual"


@dataclass(frozen=True)
class Trigger:
    ticker: str
    kind: str
    message: str
    detail: dict = field(default_factory=dict)


@dataclass(frozen=True)
class ScanResult:
    triggers: list[Trigger]
    evidence: list[dict]
    gaps: list[str]
    # The book's total, equities plus anything declared outside IBKR. Keeps
    # the name `nav` so render_alert and write_state keep working and last
    # run's state file stays readable.
    nav: Decimal = Decimal(0)
    # Equities only: the sole input to compute_bands. Separate because
    # target_count counts equities, so a combined NAV would move the floor and
    # the cap and distort the equity sleeve's sizing discipline.
    nav_equity: Decimal = Decimal(0)
    # Loans secured on declared holdings, already subtracted from `nav`.
    nav_debt: Decimal = Decimal(0)
    # One evidence row per loan: debt, health factor, room to liquidation.
    loans: list[dict] = field(default_factory=list)

    @property
    def fired(self) -> bool:
        """A data gap breaks silence: we cannot claim a quiet day we did not verify."""
        return bool(self.triggers) or bool(self.gaps)


def currency_mismatch(position, quote) -> bool:
    """True when a quote is denominated in a different currency than the holding.

    Only three exchanges carry a Yahoo suffix, so every other foreign listing
    falls through `yahoo_symbol` unsuffixed and can resolve to a US ADR of the
    same root symbol - LSE:BP becomes plain `BP`, the NYSE line, quoting USD.
    Comparing the two currencies is the only thing standing between that and a
    confidently wrong P&L. A source that returns no currency at all (Finnhub
    hardcodes one; only Yahoo populates it) is trusted rather than rejected.
    """
    if quote is None or not quote.currency or not position.currency:
        return False
    return quote.currency.strip().upper() != position.currency.strip().upper()


def update_peaks(peaks: dict[str, str], quotes: dict) -> dict[str, str]:
    """Running maximum, so the trigger does not reset as old highs age out."""
    updated = dict(peaks)
    for symbol, quote in quotes.items():
        previous = Decimal(updated.get(symbol, "0"))
        if quote.price > previous:
            updated[symbol] = str(quote.price)
    return updated


def fired_at(previous_state: dict | None, ticker: str, key: str) -> Decimal | None:
    """The level a latched trigger last actually fired at, or None.

    Read from the previous scan's *evidence*, not its triggers: once a trigger
    is suppressed it stops appearing in `triggers`, so the triggers list would
    forget the level after a single quiet day and the condition would re-fire
    the day after that. The evidence row is written every run and carries the
    latch forward.
    """
    for row in (previous_state or {}).get("evidence") or ():
        if row.get("ticker") == ticker and row.get(key) is not None:
            try:
                return Decimal(str(row[key]))
            except InvalidOperation:
                return None
    return None


def should_fire(level: Decimal, last: Decimal | None, renotify_pct: Decimal) -> bool:
    """Fire on entering the condition, and again only on material deterioration.

    `level` is normalised so that lower is always worse, whatever the trigger
    measures. A latched condition stays quiet until it is `renotify_pct`
    worse than the level it last spoke at.
    """
    if last is None:
        return True
    return level <= last - renotify_pct


def latch(record: dict, key: str, level: Decimal, last: Decimal | None,
          renotify_pct: Decimal, places: Decimal = Decimal("0.1")) -> bool:
    """Decide, then record the decision on the evidence row either way.

    requires silence to be provable. A suppressed trigger therefore
    carries both the live level and the level it last fired at, so a quiet day
    is an attributable decision rather than an absence.
    """
    fire = should_fire(level, last, renotify_pct)
    record[key] = str(level.quantize(places)) if fire else str(last)
    if not fire:
        record[key.replace("_fired_at", "_suppressed")] = True
    return fire


def judge(record: dict, key: str, *, breached: bool, level: Decimal,
          last: Decimal | None, renotify_pct: Decimal, cleared: bool,
          accepted: dt.date | None = None, places: Decimal = Decimal("0.1")) -> bool:
    """The one firing rule every condition with a level goes through.

    Fire on entering the condition, then again only when it is `renotify_pct`
    worse than where it last spoke (see latch). The latch outlives the
    condition until it has `cleared` - recovered past the threshold by the
    rules' rearm margin - so a price hovering around a line does not report
    every dip as news. `accepted` is a ledger date until which the holder has
    already answered this condition: it stays in the evidence, silently, and
    no latch is kept, so the day after the date it fires again if it holds.
    """
    if breached and accepted is not None:
        record[key.replace("_fired_at", "_accepted_until")] = accepted.isoformat()
        return False
    if breached:
        return latch(record, key, level, last, renotify_pct, places)
    if last is not None and not cleared:
        record[key] = str(last)
        record[key.replace("_fired_at", "_rearming")] = True
    return False


def _loan_fired_at(previous_state: dict | None, loan_id: str) -> Decimal | None:
    for row in (previous_state or {}).get("loans") or ():
        if row.get("id") == loan_id and row.get("health_factor_fired_at") is not None:
            return Decimal(str(row["health_factor_fired_at"]))
    return None


def _sleeve_fired_at(previous_state: dict | None, key: str) -> Decimal | None:
    """A sleeve-level latch, stamped on every declared row (there is no sleeve row)."""
    for row in (previous_state or {}).get("evidence") or ():
        if row.get("provenance") == MANUAL_PROVENANCE and row.get(key) is not None:
            return Decimal(str(row[key]))
    return None


def _previous_row(previous_state: dict | None, ticker: str) -> dict:
    for row in (previous_state or {}).get("evidence") or ():
        if row.get("ticker") == ticker:
            return row
    return {}


def _carry_latches(record: dict, previous_state: dict | None, ticker: str) -> None:
    """An unpriced day judges nothing, so it must not forget what was judged.

    Without this one failed quote clears every latch on the ticker and the
    next priced day re-reports all of them as new.
    """
    for key, value in _previous_row(previous_state, ticker).items():
        if key.endswith("_fired_at") or key in ("stale_after", "move_last"):
            record[key] = value


def _pct(value: Decimal) -> str:
    return str(value.quantize(Decimal("0.1")))


def _horizon_row(horizon) -> dict:
    return {
        "days": horizon.days,
        "move_pct": _pct(horizon.move_pct),
        "benchmark_pct": _pct(horizon.benchmark_pct),
        "excess_pct": _pct(horizon.excess_pct),
        "z_raw": None if horizon.z_raw is None else _pct(horizon.z_raw),
        "z_excess": None if horizon.z_excess is None else _pct(horizon.z_excess),
    }


def _previous_move(previous_state: dict | None, ticker: str) -> dict | None:
    """The move a ticker last fired on, carried on its evidence row.

    Evidence rather than triggers, for the reason fired_at gives: a suppressed
    day leaves the triggers list empty, and the latch must outlive it.
    """
    for row in (previous_state or {}).get("evidence") or ():
        if row.get("ticker") == ticker and row.get("move_last"):
            return row["move_last"]
    return None


def _judge_move(ticker: str, price: Decimal, record: dict, closes, benchmark,
                benchmark_symbol: str, move_rules, previous_state, today: dt.date,
                renotify_pct: Decimal, gaps: list[str], specific: str = COIN_SPECIFIC,
                accepted: dt.date | None = None) -> Trigger | None:
    """Measure one ledgered holding's move, latch it (moves.same_run), and
    return the trigger if it speaks.

    `accepted` is the ledger's `accepted: {move: <date>}`: until then a move
    stays in the evidence, silently, and the latch is left where it was, so
    a run still going the day after the date speaks again.
    """
    last = _previous_move(previous_state, ticker)
    if last:
        record["move_last"] = last
    if not closes or not benchmark:
        # Unverified is not quiet: a gap breaks silence like an unpriced coin.
        record["moves"] = None
        gaps.append(f"{ticker} price history")
        return None

    horizons = measure(closes, benchmark, move_rules)
    record["moves"] = [_horizon_row(h) for h in horizons]
    move = strongest(horizons, move_rules, specific)
    if move is None:
        return None

    if accepted is not None:
        record["move_accepted_until"] = accepted.isoformat()
        return None

    if same_run(move, last, today, move_rules, renotify_pct):
        record["move_suppressed"] = True
        return None

    value = move.value_pct
    h = move.horizon
    detail = {
        "date": today.isoformat(),
        "ticker": ticker,
        "price": str(price),
        "horizon_days": h.days,
        "kind": move.kind,
        "direction": move.direction,
        "value_pct": _pct(value),
        "move_pct": _pct(h.move_pct),
        "benchmark": benchmark_symbol,
        "benchmark_pct": _pct(h.benchmark_pct),
        "excess_pct": _pct(h.excess_pct),
        "z": _pct(move.z),
    }
    record["move_last"] = {"date": detail["date"], "direction": move.direction,
                           "value_pct": detail["value_pct"]}
    return Trigger(
        ticker, MOVE,
        f"{ticker}: {h.move_pct:+.1f}% over {h.days}d against "
        f"{benchmark_symbol} {h.benchmark_pct:+.1f}% - {move.kind}, "
        f"{abs(move.z):.1f} sigma. Find the cause and record it in "
        "the ledger",
        detail,
    )


def benchmark_for(entry, move_rules) -> str:
    """The quote symbol a holding's move is measured against: its ledger's
    own `benchmark:`, else the rules' default."""
    if entry is not None and entry.benchmark:
        return entry.benchmark
    return move_rules.benchmark


def evaluate(snapshot, prices: PriceResult, ledger: dict, peaks: dict,
             rules, today: dt.date, previous_state: dict | None = None,
             declared=None, histories: dict | None = None,
             notices: list[Trigger] | None = None) -> ScanResult:
    """Evaluate the book against the rules and return everything the scan reports.

    `declared` is an optional valued book of positions held outside IBKR
    (portfolio_ledger.holdings.ValuedBook). It is duck-typed on purpose: holdings.py
    imports currency_mismatch from here, so importing it back would cycle.

    `histories` maps a ledgered ticker - equity or declared coin - and each
    move benchmark's quote symbol to its daily closes. Only consulted when
    rules.moves or rules.holdings.moves is set.

    `notices` are triggers decided before evaluation, reported with the rest.
    """
    triggers: list[Trigger] = list(notices or [])
    evidence: list[dict] = []
    gaps: list[str] = list(prices.gaps)
    histories = histories or {}

    # Value the book at live prices where we have them, at the broker's mark otherwise,
    # so weights stay meaningful even with a partial price failure.
    values: dict[str, Decimal] = {}
    for position in snapshot.positions:
        quote = prices.quotes.get(position.symbol)
        # A mismatched quote is missing data, not a price - value it at the
        # broker's mark exactly as an unpriced position, so NAV and the sizing
        # bands never inherit a number from the wrong instrument.
        usable = quote is not None and not currency_mismatch(position, quote)
        price = quote.price if usable else position.mark_price
        values[position.ticker] = position.quantity * price * position.fx_rate_to_base

    nav_equity = sum(values.values(), Decimal(0))
    nav_declared = declared.value_base if declared is not None else Decimal(0)
    nav_debt = declared.debt_base if declared is not None else Decimal(0)
    # Exposure: what the book holds, however it was paid for.
    nav_gross = nav_equity + nav_declared
    # What the book is worth: net of anything borrowed against the coins.
    nav_total = nav_gross - nav_debt
    # Equity NAV only. target_count counts equities, so feeding the combined
    # figure in would raise the floor and the cap together - spurious
    # sub_scale alerts on equities while real equity concentration goes
    # unreported.
    bands = compute_bands(nav_equity, rules.sizing.target_count,
                          rules.sizing.floor_mult, rules.sizing.cap_mult)

    for position in snapshot.positions:
        ticker = position.ticker
        quote = prices.quotes.get(position.symbol)

        if quote is None:
            row = {"ticker": ticker, "status": NO_PRICE}
            _carry_latches(row, previous_state, ticker)
            evidence.append(row)
            triggers.append(Trigger(
                ticker, NO_PRICE,
                f"{ticker}: no price from any source - NOT evaluated",
                {"symbol": position.symbol},
            ))
            continue

        if currency_mismatch(position, quote):
            row = {
                "ticker": ticker, "status": NO_PRICE, "reason": "currency_mismatch",
                "quote_currency": quote.currency,
                "position_currency": position.currency,
                "source": quote.source,
            }
            _carry_latches(row, previous_state, ticker)
            evidence.append(row)
            triggers.append(Trigger(
                ticker, NO_PRICE,
                f"{ticker}: quote came back in {quote.currency} but the position is "
                f"held in {position.currency} - wrong listing, NOT evaluated",
                {"symbol": position.symbol, "quote_currency": quote.currency,
                 "position_currency": position.currency},
            ))
            continue

        price = quote.price
        value = values[ticker]
        band = classify(value, bands)
        entry = ledger.get(ticker)

        # IBKR reports a zero cost basis for spinoff and bonus shares. Dividing
        # by it used to raise DivisionByZero out of main() before any state was
        # written - no email, no alert file, a stale last_scan.json and a green
        # workflow. P&L is simply unknown here; everything else is still known.
        has_basis = position.cost_basis_price > 0
        pnl_pct = (price / position.cost_basis_price - 1) * 100 if has_basis else None

        record = {
            "ticker": ticker, "status": "ok", "price": str(price),
            "source": quote.source, "currency": quote.currency,
            "cost_basis_price": str(position.cost_basis_price),
            # What the trailing peak is anchored to. None means the Flex
            # query carries no Lot rows for this book.
            "open_date": position.open_date.isoformat() if position.open_date else None,
            "pnl_pct": str(pnl_pct.quantize(Decimal("0.1"))) if has_basis else None,
            "value_base": str(value.quantize(Decimal("0.01"))),
            # Share of the EQUITY sleeve, not of the total. The band beside
            # it comes off nav_equity, so a weight over nav_total would put
            # the number and the floor it is judged against on two different
            # denominators. 
            "weight_pct": str((value / nav_equity * 100).quantize(Decimal("0.1")))
                          if nav_equity else "0",
            "weight_basis": "equity",
            "band": band,
        }

        if not has_basis:
            triggers.append(Trigger(
                ticker, NO_BASIS,
                f"{ticker}: cost basis price is {position.cost_basis_price} - P&L and "
                f"the {rules.triggers.risk_limit_pct}% risk limit cannot be computed "
                "(IBKR reports a zero basis for spinoff and bonus shares)",
                {"cost_basis_price": str(position.cost_basis_price)},
            ))

        if entry is None:
            triggers.append(Trigger(
                ticker, UNLEDGERED,
                f"{ticker}: held but has no ledger entry - no thesis, no stop on record",
            ))
            record["status"] = "unledgered"
            evidence.append(record)
            continue

        renotify = rules.triggers.renotify_pct
        rearm = rules.triggers.rearm_pct

        if has_basis and judge(
            record, "risk_limit_fired_at",
            breached=pnl_pct <= rules.triggers.risk_limit_pct, level=pnl_pct,
            last=fired_at(previous_state, ticker, "risk_limit_fired_at"),
            renotify_pct=renotify,
            cleared=pnl_pct > rules.triggers.risk_limit_pct + rearm,
            accepted=entry.accepted_until(RISK_LIMIT, today),
        ):
            triggers.append(Trigger(
                ticker, RISK_LIMIT,
                f"{ticker}: {pnl_pct:.0f}% on real basis, past the "
                f"{rules.triggers.risk_limit_pct}% limit - this is a sizing decision, "
                "not a thesis decision",
                {"pnl_pct": str(pnl_pct)},
            ))

        # Normalise so lower is worse for both operators: a "<=" stop worsens as
        # price falls below it, a ">=" stop as price rises above it. The level
        # is the % past the stop, so it is 0 on the line and `rearm` clear of it.
        stop_level = None
        if entry.stop:
            stop_level = ((price / entry.stop.value - 1) * 100 if entry.stop.op == "<="
                          else (entry.stop.value / price - 1) * 100)
        if entry.stop and judge(
            record, "stop_fired_at",
            breached=entry.stop.is_breached(price), level=stop_level,
            last=fired_at(previous_state, ticker, "stop_fired_at"),
            renotify_pct=renotify, cleared=stop_level > rearm,
            accepted=entry.accepted_until(TRIPWIRE, today),
        ):
            triggers.append(Trigger(
                ticker, TRIPWIRE,
                f"{ticker}: price {price} breached stop {entry.stop.op} "
                f"{entry.stop.value} - momentum presumed broken, "
                f"a thesis review of {ticker} is overdue",
                {"price": str(price), "stop": str(entry.stop.value)},
            ))

        # Latched like every other level: it speaks on reaching the target and
        # again `renotify` further above it. Each answer - trim, close, hold and
        # raise - moves the ledger's target, and "hold for now" is `accepted`.
        if entry.target and entry.target.is_breached(price):
            record["target"] = str(entry.target.value)
        target_level = (entry.target.value / price - 1) * 100 if entry.target else None
        if entry.target and judge(
            record, "take_profit_fired_at",
            breached=entry.target.is_breached(price), level=target_level,
            last=fired_at(previous_state, ticker, "take_profit_fired_at"),
            renotify_pct=renotify, cleared=target_level > rearm,
            accepted=entry.accepted_until(TAKE_PROFIT, today),
        ):
            triggers.append(Trigger(
                ticker, TAKE_PROFIT,
                f"{ticker}: price {price} reached target {entry.target.value} - "
                "decide: trim, close, or hold and raise the target. A trim or "
                "close realises a gain",
                {"price": str(price), "target": str(entry.target.value)},
            ))

        peak = Decimal(peaks.get(ticker, "0"))
        if peak > 0:
            from_peak = (price / peak - 1) * 100
            record["from_peak_pct"] = str(from_peak.quantize(Decimal("0.1")))
            if judge(
                record, "trailing_fired_at",
                breached=from_peak <= rules.triggers.trailing_pct, level=from_peak,
                last=fired_at(previous_state, ticker, "trailing_fired_at"),
                renotify_pct=renotify,
                cleared=from_peak > rules.triggers.trailing_pct + rearm,
                accepted=entry.accepted_until(TRIPWIRE, today),
            ):
                triggers.append(Trigger(
                    ticker, TRIPWIRE,
                    f"{ticker}: {from_peak:.0f}% from peak {peak} - trailing tripwire, "
                    f"a thesis review of {ticker} is overdue",
                    {"from_peak_pct": str(from_peak), "peak": str(peak)},
                ))

        # Bands are latched like prices: the floor and cap move with equity NAV,
        # so a position near either line would otherwise flap in and out, and a
        # held decision ("hold it sub-scale") would repeat every run. Levels are
        # the % inside the line, 0 on it, negative past it.
        over_level = (bands.cap / value - 1) * 100 if value else Decimal(0)
        under_level = (value / bands.floor - 1) * 100 if bands.floor else Decimal(0)
        if judge(
            record, "concentration_fired_at",
            breached=band == OVER_CAP, level=over_level,
            last=fired_at(previous_state, ticker, "concentration_fired_at"),
            renotify_pct=renotify, cleared=over_level > rearm,
            accepted=entry.accepted_until(CONCENTRATION, today),
        ):
            triggers.append(Trigger(
                ticker, CONCENTRATION,
                f"{ticker}: {value:.0f} EUR is above the {bands.cap:.0f} cap - trim to cap",
                {"value": str(value), "cap": str(bands.cap)},
            ))
        if judge(
            record, "sub_scale_fired_at",
            breached=band == SUB_SCALE_BAND, level=under_level,
            last=fired_at(previous_state, ticker, "sub_scale_fired_at"),
            renotify_pct=renotify, cleared=under_level > rearm,
            accepted=entry.accepted_until(SUB_SCALE, today),
        ):
            triggers.append(Trigger(
                ticker, SUB_SCALE,
                f"{ticker}: {value:.0f} EUR is below the {bands.floor:.0f} floor - "
                "top up to floor or exit",
                {"value": str(value), "floor": str(bands.floor)},
            ))

        # Unusual moves, up or down. The take-profit and the tripwires are
        # lines; this is the price doing something out of character between
        # them - a 50% run that stops short of the target included.
        if rules.moves is not None:
            bench_symbol = benchmark_for(entry, rules.moves)
            fired = _judge_move(
                ticker, price, record, histories.get(ticker),
                histories.get(bench_symbol), bench_symbol, rules.moves,
                previous_state, today, renotify, gaps, specific=STOCK_SPECIFIC,
                accepted=entry.accepted_until(MOVE, today))
            if fired is not None:
                triggers.append(fired)

        # Reported once per stale_after date, then owned by the review. Read
        # from the previous *evidence*, which carries the elapsed date every
        # run it holds: the previous triggers list only holds what fired, so
        # it read empty after one quiet day and this fired every other scan.
        # Moving stale_after to a new date that later elapses reports again.
        if entry.stale_after.is_elapsed(today):
            record["stale_after"] = str(entry.stale_after.date)
            already = (_previous_row(previous_state, ticker).get("stale_after")
                       == record["stale_after"])
            record["staleness_reported_previously"] = already
            if not already:
                triggers.append(Trigger(
                    ticker, STALENESS,
                    f"{ticker}: thesis stale as of {entry.stale_after.date} - "
                    "due for review",
                    {"stale_after": str(entry.stale_after.date)},
                ))

        evidence.append(record)

    # Declared holdings: reported, not judged. No risk limit, no trailing
    # tripwire, no band classification, no peak. The -25% thresholds were
    # calibrated for equities and on crypto a -25% drawdown is an ordinary week,
    # so firing them here would be exactly the wallpaper the thresholds exist
    # to avoid. Band classification is equally meaningless for a satellite
    # position deliberately held below any equity floor.
    if declared is not None:
        # The field itself, not getattr: Rules.holdings is a declared dataclass
        # field defaulting to None, so there is nothing to defend against here.
        holdings_rules = rules.holdings

        # Computed once, ahead of the per-holding loop, and stamped onto every
        # declared row below. There is no single row that "is" the sleeve, so
        # the flag is carried on each holding's own evidence row instead of a
        # synthetic one - which also keeps a sleeve-level fact out of the
        # manual/verified position counts.
        stale_holdings = (holdings_rules is not None
                          and (today - declared.as_of).days > holdings_rules.stale_after_days)
        move_rules = holdings_rules.moves if holdings_rules is not None else None

        for holding in declared.holdings:
            pnl = holding.pnl_pct
            record = {
                "ticker": holding.ticker,
                "status": "ok",
                "provenance": MANUAL_PROVENANCE,
                "theme": holding.theme,
                "price": str(holding.price),
                "source": holding.source,
                "currency": holding.currency,
                "quantity": str(holding.quantity),
                "cost_basis_price": (None if holding.cost_basis_price is None
                                     else str(holding.cost_basis_price)),
                # None is unknown, not zero. Nothing fires on it either way -
                # in particular not no_basis, which exists to flag a disabled
                # risk limit, and there is no risk limit here to disable.
                "pnl_pct": None if pnl is None else str(pnl.quantize(Decimal("0.1"))),
                "value_base": str(holding.value_base.quantize(Decimal("0.01"))),
                # Share of the declared sleeve. How large the sleeve is
                # against the whole book is crypto_weight's question, and it
                # still asks it against nav_total below.
                "weight_pct": str((holding.value_base / nav_declared * 100)
                                  .quantize(Decimal("0.1"))) if nav_declared else "0",
                "weight_basis": "crypto",
            }
            if stale_holdings:
                # Edge-triggered, like ledger staleness above, and for the same
                # reason read from the evidence rather than the triggers list:
                # this flag is written every run the condition holds, fired or
                # not, so the next run can still see it.
                record["stale_holdings_reported"] = True
            # A ledger is the opt-in. The benchmark and other unledgered coins have none, and their moves
            # are the market rather than an event to research.
            if move_rules is not None and holding.ticker in ledger:
                coin_entry = ledger[holding.ticker]
                bench_symbol = benchmark_for(coin_entry, move_rules)
                fired = _judge_move(
                    holding.ticker, holding.price, record, histories.get(holding.ticker),
                    histories.get(bench_symbol), bench_symbol, move_rules,
                    previous_state, today, rules.triggers.renotify_pct, gaps,
                    accepted=coin_entry.accepted_until(MOVE, today))
                if fired is not None:
                    triggers.append(fired)
            evidence.append(record)

        if holdings_rules is not None:
            # Against the gross book, not the net one. Borrowing to hold a
            # coin does not shrink the exposure to it; dividing by the net
            # figure would also make the weight rise as the debt grew, which
            # reads as more crypto when it is only more leverage.
            if holdings_rules.max_weight_pct is not None and nav_gross:
                weight = nav_declared / nav_gross * 100
                # Points of headroom under the cap: lower is worse, 0 on it.
                headroom = holdings_rules.max_weight_pct - weight
                sleeve: dict = {}
                fire = judge(
                    sleeve, "crypto_weight_fired_at",
                    breached=weight > holdings_rules.max_weight_pct, level=headroom,
                    last=_sleeve_fired_at(previous_state, "crypto_weight_fired_at"),
                    renotify_pct=rules.triggers.renotify_pct,
                    cleared=headroom > rules.triggers.rearm_pct,
                )
                # Stamped on every declared row, as stale_holdings is.
                for row in evidence:
                    if row.get("provenance") == MANUAL_PROVENANCE:
                        row.update(sleeve)
                if fire:
                    triggers.append(Trigger(
                        "DECLARED", CRYPTO_WEIGHT,
                        f"declared holdings are {weight:.0f}% of NAV, above the "
                        f"{holdings_rules.max_weight_pct:.0f}% cap - sleeve-level "
                        "sizing decision",
                        {"weight_pct": str(weight.quantize(Decimal("0.1"))),
                         "max_weight_pct": str(holdings_rules.max_weight_pct),
                         "value_base": str(nav_declared.quantize(Decimal("0.01")))},
                    ))

            # A hand-kept quantity is a fact outside IBKR, so the ledger rule's
            # guarantee that drift is structurally impossible does not cover it.
            # Visible staleness on a known cadence is what replaces it. Fires
            # only on the transition into the condition - see the evidence
            # flag above for why this reads previous *evidence*, not triggers.
            if stale_holdings:
                age = (today - declared.as_of).days
                already = any(
                    row.get("stale_holdings_reported") is True
                    for row in (previous_state or {}).get("evidence") or ()
                )
                if not already:
                    triggers.append(Trigger(
                        "DECLARED", STALE_HOLDINGS,
                        f"declared holdings were last confirmed {declared.as_of} "
                        f"({age} days ago, limit {holdings_rules.stale_after_days}) - "
                        "quantities are hand-kept and cannot be verified against IBKR",
                        {"as_of": declared.as_of.isoformat(), "age_days": str(age)},
                    ))

    loans: list[dict] = []
    for loan in (declared.loans if declared is not None else ()):
        hf = loan.health_factor
        drop = loan.liquidation_drop_pct
        loan_row = {
            "id": loan.id,
            "lender": loan.lender,
            "currency": loan.currency,
            "debt": str(loan.debt),
            "debt_base": str(loan.debt_base.quantize(Decimal("0.01"))),
            "health_factor": None if hf is None else str(hf.quantize(Decimal("0.01"))),
            "liquidation_drop_pct": None if drop is None else str(drop.quantize(Decimal("0.1"))),
        }
        loans.append(loan_row)
        minimum = rules.holdings.min_health_factor if rules.holdings is not None else None
        if minimum is None or hf is None:
            # An unknown health factor fires nothing: its unpriced collateral
            # is already a gap.
            continue
        # Latched on the factor itself: it speaks below the floor and again
        # each `step` lower (a falling loan is news; the same loan at the same
        # factor every night is not). It clears once the factor is `rearm` %
        # above the floor. Under the critical floor it speaks every run.
        step = rules.holdings.health_factor_step
        if step is None:
            step = rules.triggers.renotify_pct / 100
        critical = rules.holdings.critical_health_factor
        fire = judge(
            loan_row, "health_factor_fired_at",
            breached=hf < minimum, level=hf.quantize(Decimal("0.01")),
            last=_loan_fired_at(previous_state, loan.id),
            renotify_pct=step,
            cleared=hf >= minimum * (1 + rules.triggers.rearm_pct / 100),
            places=Decimal("0.01"),
        )
        is_critical = critical is not None and hf < critical
        if is_critical:
            loan_row["health_factor_critical"] = True
            if not fire:
                # The latch keeps its level; this run speaks anyway.
                loan_row["health_factor_fired_at"] = str(hf.quantize(Decimal("0.01")))
                loan_row.pop("health_factor_suppressed", None)
        if fire or is_critical:
            detail = {"health_factor": str(hf.quantize(Decimal("0.01"))),
                      "min_health_factor": str(minimum),
                      "liquidation_drop_pct": str(drop.quantize(Decimal("0.1")))}
            if is_critical:
                detail["critical_health_factor"] = str(critical)
            triggers.append(Trigger(
                loan.id, HEALTH_FACTOR,
                (f"{loan.id}: CRITICAL - health factor {hf:.2f}, below the {critical} "
                 "critical floor, repeated every run until it recovers - "
                 if is_critical else
                 f"{loan.id}: health factor {hf:.2f}, below the {minimum} floor - ")
                + f"the collateral can fall {drop:.0f}% together before "
                f"{loan.lender} liquidates it",
                detail,
            ))

    return ScanResult(triggers=triggers, evidence=evidence,
                      gaps=gaps, nav=nav_total, nav_equity=nav_equity,
                      nav_debt=nav_debt, loans=loans)
