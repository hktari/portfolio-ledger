"""Stock splits: keeping absolute prices comparable across one.

A split changes the price and nothing else, but the book stores prices in three
places that do not move with it: the ledger's stop and target, the running peak
in peaks.json, and the Flex position for the night it lags the quote. Left alone
each reads as a crash, or a target far overhead.

The ledger is restated here in memory, never on disk. It is hand-kept decisions
and the workflow only commits state/ and reviews/. One alert gives the new
levels; once they are written down, `split_adjusted_through` in the ledger says
so and the scaling stops. Until then the scan stays correct on its own.

state/splits.json records, per ticker, when tracking began and which splits have
been applied. It is what makes scaling the peak happen exactly once.
"""
from __future__ import annotations

import datetime as dt
import json
from dataclasses import dataclass, replace
from decimal import Decimal
from pathlib import Path
from typing import Callable

from portfolio_ledger.fetch_flex import Position, Snapshot
from portfolio_ledger.ledger import LedgerEntry, Limit
from portfolio_ledger.pricefeed import Quote, Split
from portfolio_ledger.scan import SPLIT, Trigger

# How long after a split a statement may still predate it. A broker can post the
# corporate action a few days late; beyond that a mark far above the quote is a
# crash, not a stale position.
POSTING_LAG_DAYS = 5


@dataclass(frozen=True)
class Adjusted:
    snapshot: Snapshot
    ledger: dict[str, LedgerEntry]
    peaks: dict[str, str]
    book: dict[str, dict]
    triggers: list[Trigger]


def load_book(path: Path) -> dict[str, dict]:
    return json.loads(path.read_text()) if path.exists() else {}


def save_book(book: dict[str, dict], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(book, indent=1, sort_keys=True))


def _mark_predates(split: Split, position: Position, quote: Quote) -> bool:
    """Is the broker's mark on the far side of the split from the quote?

    Compared by price because neither date can say. Flex is the last business
    day, and runs land after midnight UTC, so on the split date a quote may be
    either side of it. Log distance, so a reverse split works the same way.
    """
    if position.mark_price <= 0:
        return False
    to_scaled = abs((position.mark_price / (quote.price * split.ratio)).ln())
    to_quote = abs((position.mark_price / quote.price).ln())
    return to_scaled < to_quote


def _in_effect(split: Split, position: Position, quote: Quote, report_date: dt.date) -> bool:
    """The mark and the quote agree either side of a split: only a statement
    dated on or after it puts them both past it."""
    return _mark_predates(split, position, quote) or report_date >= split.ex_date


def _restate_position(position: Position, ratio: Decimal) -> Position:
    # cost_basis_money stays: a split changes the share count, not what was paid.
    return replace(
        position,
        quantity=position.quantity * ratio,
        cost_basis_price=position.cost_basis_price / ratio,
        mark_price=position.mark_price / ratio,
    )


def _scale(limit: Limit | None, ratio: Decimal) -> Limit | None:
    return None if limit is None else replace(limit, value=limit.value / ratio)


def _restate_entry(entry: LedgerEntry, splits: list[Split]) -> LedgerEntry:
    through = entry.split_adjusted_through
    for split in splits:
        if through is None or split.ex_date > through:
            entry = replace(entry, stop=_scale(entry.stop, split.ratio),
                            target=_scale(entry.target, split.ratio))
    return entry


def _report(ticker: str, split: Split, original: LedgerEntry | None,
            restated: LedgerEntry | None, peak: str | None) -> Trigger:
    levels = []
    if original is not None and original.stop is not None:
        levels.append(f"stop {original.stop.value} -> {restated.stop.value}")
    if original is not None and original.target is not None:
        levels.append(f"target {original.target.value} -> {restated.target.value}")
    if peak is not None:
        levels.append(f"peak {peak} -> {Decimal(peak) / split.ratio}")
    return Trigger(
        ticker, SPLIT,
        f"{ticker}: {split.ratio}-for-1 split on {split.ex_date}, levels restated by "
        f"the scan: {', '.join(levels) or 'none held'}. Write them into the ledger "
        f"with split_adjusted_through: {split.ex_date}",
        {"ex_date": split.ex_date.isoformat(), "ratio": str(split.ratio)},
    )


def apply_splits(snapshot: Snapshot, ledger: dict[str, LedgerEntry], peaks: dict[str, str],
                 quotes: dict[str, Quote], book: dict[str, dict],
                 lookup: Callable[[Position, dt.date], list[Split] | None],
                 today: dt.date) -> Adjusted:
    """Restate everything for splits in effect. Inputs are left untouched.

    A ticker's first sighting only starts tracking: a split before that is
    already in the peak and the ledger. A split the quote has not reached, or a
    failed lookup, changes nothing and is picked up on the next run, because
    the lookup always runs from the same date.
    """
    ledger, peaks = dict(ledger), dict(peaks)
    book = {ticker: {"since": rec["since"], "applied": list(rec["applied"])}
            for ticker, rec in book.items()}
    positions, triggers = [], []

    for position in snapshot.positions:
        ticker = position.ticker
        quote = quotes.get(position.symbol)
        record = book.get(ticker)
        if record is None:
            book[ticker] = {"since": today.isoformat(), "applied": []}
            positions.append(position)
            continue

        since = dt.date.fromisoformat(record["since"])
        if position.open_date is not None:
            since = max(since, position.open_date)
        applied = [Split(dt.date.fromisoformat(row["ex_date"]), Decimal(row["ratio"]))
                   for row in record["applied"]]

        fresh = []
        if quote is not None:
            for split in lookup(position, since) or ():
                if (split not in applied and split.ex_date <= today
                        and _in_effect(split, position, quote, snapshot.report_date)):
                    fresh.append(split)

        for split in fresh:
            original, peak = ledger.get(ticker), peaks.get(ticker)
            restated = _restate_entry(original, [split]) if original else None
            triggers.append(_report(ticker, split, original, restated, peak))
            if peak is not None:
                peaks[ticker] = str(Decimal(peak) / split.ratio)
            record["applied"].append({"ex_date": split.ex_date.isoformat(),
                                      "ratio": str(split.ratio)})
        applied += fresh

        if ticker in ledger:
            ledger[ticker] = _restate_entry(ledger[ticker], applied)

        recent = snapshot.report_date - dt.timedelta(days=POSTING_LAG_DAYS)
        for split in applied:
            if (quote is not None and split.ex_date >= recent
                    and _mark_predates(split, position, quote)):
                position = _restate_position(position, split.ratio)
        positions.append(position)

    return Adjusted(replace(snapshot, positions=positions), ledger, peaks, book, triggers)
