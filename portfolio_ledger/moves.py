"""Out-of-the-ordinary price moves on declared holdings that have a ledger.

Each horizon's move is judged against the coin's own recent history of moves
over that same horizon, twice: raw, and in excess of a benchmark (say a major coin). The
excess reading separates a coin-specific event - a listing, an unlock, a
headline - from the market carrying everything with it, and that is the first
thing anyone researching the cause needs to know. A raw reading still fires on its
own, labelled as moving with the market, because a 30% day is worth recording
whatever caused it.

A z-score alone is not enough: on a quiet coin an 8% day can be a 5-sigma
event and still not be worth an email. So a move must clear both the z-score
and a minimum size, and both come from rules.yml.

Horizons are calendar days on daily closes. Crypto trades through the weekend
and the scan does not run then, so the multi-day horizons are also what lets
Monday's scan see a Saturday move.
"""
from __future__ import annotations

import datetime as dt
import statistics
from dataclasses import dataclass
from decimal import Decimal

# Fewer prior windows than this and a standard deviation says nothing useful.
MIN_SAMPLES = 30

COIN_SPECIFIC = "coin-specific"
WITH_MARKET = "with the market"


@dataclass(frozen=True)
class MoveRules:
    benchmark: str
    lookback_days: int
    horizons_days: tuple[int, ...]
    z_threshold: Decimal
    min_move_pct: Decimal


@dataclass(frozen=True)
class Horizon:
    days: int
    move_pct: Decimal
    benchmark_pct: Decimal
    excess_pct: Decimal
    # None when the history is too short to say what ordinary looks like.
    z_raw: Decimal | None
    z_excess: Decimal | None


@dataclass(frozen=True)
class Move:
    horizon: Horizon
    kind: str
    z: Decimal

    @property
    def value_pct(self) -> Decimal:
        """The figure that fired: the excess for a coin-specific move, else the raw one."""
        return self.horizon.excess_pct if self.kind == COIN_SPECIFIC else self.horizon.move_pct

    @property
    def direction(self) -> str:
        return "up" if self.value_pct > 0 else "down"


def _returns(closes: dict[dt.date, Decimal], days: int) -> dict[dt.date, Decimal]:
    step = dt.timedelta(days=days)
    return {d: (closes[d] / closes[d - step] - 1) * 100
            for d in closes if d - step in closes}


def _z(value: Decimal, history: list[Decimal]) -> Decimal | None:
    if len(history) < MIN_SAMPLES:
        return None
    spread = statistics.stdev(history)
    if not spread:
        return None
    return (value - statistics.mean(history)) / spread


def measure(closes: dict[dt.date, Decimal], benchmark: dict[dt.date, Decimal],
            rules: MoveRules) -> list[Horizon]:
    """Every horizon's move ending on the coin's latest close.

    A horizon the benchmark cannot match on the same dates is skipped rather
    than measured raw-only: half a reading would be labelled as if it had been
    compared with the market when it had not.
    """
    if not closes:
        return []
    today = max(closes)
    horizons = []
    for days in rules.horizons_days:
        coin, bench = _returns(closes, days), _returns(benchmark, days)
        if today not in coin or today not in bench:
            continue
        # Windows ending no later than `days` before today, so none of them
        # overlaps the move being judged and the move cannot dilute its own
        # baseline.
        earliest = today - dt.timedelta(days=rules.lookback_days)
        latest = today - dt.timedelta(days=days)
        prior = [d for d in coin if earliest < d <= latest and d in bench]
        move, bench_move = coin[today], bench[today]
        horizons.append(Horizon(
            days=days,
            move_pct=move,
            benchmark_pct=bench_move,
            excess_pct=move - bench_move,
            z_raw=_z(move, [coin[d] for d in prior]),
            z_excess=_z(move - bench_move, [coin[d] - bench[d] for d in prior]),
        ))
    return horizons


def _fires(z: Decimal | None, value: Decimal, rules: MoveRules) -> bool:
    return (z is not None and abs(z) >= rules.z_threshold
            and abs(value) >= rules.min_move_pct)


def strongest(horizons: list[Horizon], rules: MoveRules) -> Move | None:
    """The most unusual firing horizon, or None on an ordinary day.

    Coin-specific is checked first on each horizon: when both readings fire,
    the one that says the coin did it alone is the more informative label.
    """
    best = None
    for horizon in horizons:
        if _fires(horizon.z_excess, horizon.excess_pct, rules):
            move = Move(horizon, COIN_SPECIFIC, horizon.z_excess)
        elif _fires(horizon.z_raw, horizon.move_pct, rules):
            move = Move(horizon, WITH_MARKET, horizon.z_raw)
        else:
            continue
        if best is None or abs(move.z) > abs(best.z):
            best = move
    return best


def same_run(move: Move, last: dict | None, today: dt.date, rules: MoveRules,
             renotify_pct: Decimal) -> bool:
    """Is this the move that already spoke, still in view?

    The longest horizon keeps a move in view for that many days, so without
    this one run would alert on every scan until it aged out. It speaks again
    inside that window only on a reversal, or once it has gone `renotify_pct`
    points further than when it last spoke - the re-opening rule the equity
    tripwires use. `last` is {"date", "direction", "value_pct"}.
    """
    if last is None:
        return False
    age = (today - dt.date.fromisoformat(last["date"])).days
    return (last["direction"] == move.direction
            and age <= max(rules.horizons_days)
            and abs(move.value_pct) < abs(Decimal(last["value_pct"])) + renotify_pct)


def replay(closes: dict[dt.date, Decimal], benchmark: dict[dt.date, Decimal],
           rules: MoveRules, renotify_pct: Decimal,
           since: dt.date | None = None) -> list[tuple[dt.date, Move]]:
    """What the nightly scan would have alerted on, day by day, over a history.

    Weekdays only, because that is when the scan runs, so the record a replay
    seeds is the one the scan would have kept. For starting a ledger's Moves
    section, never for tuning a threshold until it fits the past.
    """
    fired, last = [], None
    for today in sorted(closes):
        if today.weekday() > 4 or (since is not None and today < since):
            continue
        visible = {d: c for d, c in closes.items() if d <= today}
        move = strongest(measure(visible, benchmark, rules), rules)
        if move is None or same_run(move, last, today, rules, renotify_pct):
            continue
        last = {"date": today.isoformat(), "direction": move.direction,
                "value_pct": str(move.value_pct)}
        fired.append((today, move))
    return fired


def main(argv=None) -> int:
    """Replay a ledgered coin's history: `python -m portfolio_ledger.moves --portfolio sample
    --ticker CRYPTO:XCN --days 365`. Read-only - prints, writes nothing."""
    import argparse
    from pathlib import Path

    from portfolio_ledger.holdings import load_holdings
    from portfolio_ledger.portfolio import PortfolioError, load as load_portfolio
    from portfolio_ledger.pricefeed import StaticSource, YahooSource, fetch_closes
    from portfolio_ledger.rules import load_rules

    parser = argparse.ArgumentParser(description=main.__doc__)
    parser.add_argument("--portfolio", required=True)
    parser.add_argument("--ticker", required=True)
    parser.add_argument("--days", type=int, default=365)
    parser.add_argument("--root", type=Path, default=None,
                        help="directory holding portfolios/ (default: current directory)")
    parser.add_argument("--prices-json", type=Path,
                        help="read closes from a local JSON file instead of Yahoo "
                             "(see StaticSource)")
    args = parser.parse_args(argv)

    root = args.root if args.root is not None else Path.cwd()
    try:
        pdir = load_portfolio(root / "portfolios", args.portfolio).root
    except PortfolioError as exc:
        print(exc)
        return 2
    rules = load_rules(pdir / "config" / "rules.yml")
    move_rules = rules.holdings.moves if rules.holdings is not None else None
    if move_rules is None:
        print(f"{pdir}/config/rules.yml sets no holdings.moves - nothing to replay")
        return 2
    book = load_holdings(pdir / "holdings.yml")
    holding = next((h for h in (book.holdings if book else ())
                    if h.ticker == args.ticker), None)
    if holding is None:
        print(f"{args.ticker} is not declared in {pdir}/holdings.yml")
        return 2

    span = args.days + move_rules.lookback_days + max(move_rules.horizons_days)
    sources = [StaticSource.from_file(args.prices_json) if args.prices_json
               else YahooSource()]
    closes = fetch_closes(holding.quote_symbol, span, sources)
    benchmark = fetch_closes(move_rules.benchmark, span, sources)
    if not closes or not benchmark:
        print("no price history for the coin or the benchmark")
        return 2
    since = max(closes) - dt.timedelta(days=args.days)
    for day, move in replay(closes, benchmark, move_rules,
                            rules.triggers.renotify_pct, since=since):
        h = move.horizon
        print(f"{day} · {h.move_pct:+.1f}% {h.days}d ({move_rules.benchmark} "
              f"{h.benchmark_pct:+.1f}%, {move.kind}, {abs(move.z):.1f}σ) "
              f"· close {closes[day]:.4f}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
