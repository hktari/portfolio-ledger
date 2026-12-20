"""Daily scan entrypoint.

Exit codes: 0 clean and verified, 1 something fired, 2 the scan itself failed.
Silence is only claimed when every position was actually priced.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import sys
from decimal import Decimal
from pathlib import Path

from portfolio_ledger.fetch_flex import FlexError, download_snapshot, parse_snapshot
from portfolio_ledger.holdings import HoldingsError, load_holdings, value_book
from portfolio_ledger.ledger import load_ledger
from portfolio_ledger.notify import deliver, render_alert
from portfolio_ledger.pricefeed import (
    FinnhubSource, StaticSource, YahooSource, fetch_closes, fetch_high_since, fetch_prices,
    fetch_splits, yahoo_symbol,
)
from portfolio_ledger.portfolio import load as load_portfolio
from portfolio_ledger.rules import load_rules
from portfolio_ledger.scan import (
    MANUAL_PROVENANCE, MOVE, benchmark_for, currency_mismatch, evaluate, update_peaks,
)
from portfolio_ledger.splits import apply_splits, load_book, save_book


def load_peaks(path: Path) -> dict[str, str]:
    return json.loads(path.read_text()) if path.exists() else {}


# The anchor file is the same shape - ticker to string - so it shares the
# loader and the writer.
load_anchors = load_peaks


def load_state(path: Path) -> dict:
    """The previous scan's state. Absent (a first run) means no previous state.

    Read before write_state overwrites it. Edge-triggered staleness depends on
    it, so a corrupt file is left to raise into the guarded block (exit 2)
    rather than being caught and read as "nothing fired yesterday", which would
    silently re-fire every suppressed trigger.
    """
    return json.loads(path.read_text()) if path.exists() else {}


def save_peaks(peaks: dict[str, str], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(peaks, indent=1, sort_keys=True))


def seed_peaks(peaks: dict[str, str], anchors: dict[str, str], positions,
               quotes: dict, high_since,
               ) -> tuple[dict[str, str], dict[str, str], list[str]]:
    """Anchor each peak to the current holding, not to the market.

    The peak is the highest close since the position was opened. Seeding it
    from a 52-week high instead can put a position at -68% from peak the day
    after it was bought, from a high a year before the holding existed: a
    drawdown nobody held, firing a tripwire that meant nothing.

    `anchors` records the open date each peak was computed from. A position
    whose open date (from the Flex Lot rows) differs from its anchor - never
    anchored, or exited and re-entered - is recomputed from that date, and
    this is the one place a peak may go down. After that, update_peaks owns
    the monotonic running maximum. A failed history lookup sets no anchor,
    so the next run tries again.

    With no open date (a Flex query without Lot rows) only an unknown ticker
    is seeded, at max(cost, today's price): the scan runs nightly, so a new
    buy is seen the night it fills and that is the high since open, near
    enough. Only with neither a basis nor a high does it fall back to today's
    price alone, and that ticker is returned so the caller records the
    suppression as a dated fact. A ticker with nothing at all to go on is
    left unseeded - better an absent peak, which evaluate simply skips, than
    a fabricated one.
    """
    seeded = dict(peaks)
    anchored = dict(anchors)
    fell_back: list[str] = []
    for position in positions:
        ticker = position.ticker
        quote = quotes.get(position.symbol)
        today = quote.price if quote is not None else None
        opened = position.open_date
        if opened is not None and anchored.get(ticker) != opened.isoformat():
            high = high_since(position, opened)
            if high is not None:
                seeded[ticker] = str(max(high, today) if today is not None else high)
                anchored[ticker] = opened.isoformat()
                continue
        if ticker in seeded:
            continue
        basis = position.cost_basis_price if position.cost_basis_price > 0 else None
        candidates = [v for v in (basis, today) if v is not None]
        if not candidates:
            continue
        if basis is None:
            fell_back.append(ticker)
        seeded[ticker] = str(max(candidates))
    return seeded, anchored, fell_back


def write_state(result, path: Path, today: dt.date, nav: Decimal,
                peaks_seeded: list[str] | None = None,
                nav_equity: Decimal | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({
        "date": today.isoformat(),
        # The book's total. Keeps the key name so last run's file stays
        # readable and the edge-triggered staleness comparison is unaffected.
        "nav_eur": str(nav),
        # Equities only - the figure the sizing bands came from. Separate
        # because target_count counts equities.
        "nav_equity_eur": str(nav if nav_equity is None else nav_equity),
        # Owed against declared holdings, already subtracted from nav_eur.
        # Reported separately so a reader can add it back to the declared
        # sleeve and list the coins and the loan each once, on their own side.
        "nav_debt_eur": str(result.nav_debt),
        "loans": result.loans,
        "gaps": result.gaps,
        # Tickers whose peak had to be seeded from today's price: their
        # trailing tripwire is suppressed until a real high accumulates.
        "peaks_seeded": peaks_seeded or [],
        "triggers": [
            {"ticker": t.ticker, "kind": t.kind, "message": t.message, "detail": t.detail}
            for t in result.triggers
        ],
        "evidence": result.evidence,
    }, indent=1, sort_keys=True))


def main(argv=None, root: Path | None = None) -> int:
    """Run one scan for one portfolio. `root` is the repository root.

    Per-portfolio paths - config, ledger, state, reviews - hang off
    `portfolio.root`, which is `root/portfolios/<name>`. `root` is `--root`
    when given, else the current directory; it stays a parameter so a test can
    point a whole run at a tmp_path with its own manifest, ledger and rules
    instead of writing into the real tree.
    """
    parser = argparse.ArgumentParser(
        prog="portfolio-ledger", description="Daily portfolio trigger scan")
    parser.add_argument("--portfolio", required=True,
                        help="which portfolio under portfolios/ to scan")
    parser.add_argument("--root", type=Path, default=None,
                        help="directory holding portfolios/ (default: current directory)")
    parser.add_argument("--flex-xml", type=Path, help="use a local Flex XML instead of downloading")
    parser.add_argument("--prices-json", type=Path,
                        help="price from a local JSON file instead of Yahoo/Finnhub "
                             "(offline runs and demos; see portfolios/sample)")
    parser.add_argument("--no-email", action="store_true")
    args = parser.parse_args(argv)
    if root is None:
        root = args.root if args.root is not None else Path.cwd()

    today = dt.date.today()

    # Everything that can raise lives inside this block. evaluate() used to sit
    # outside it, so a DivisionByZero on a spinoff's zero cost basis propagated
    # straight out of main() - past write_state, save_peaks, the alert file and
    # send_email, none of which ran. The result was no email, no alert, a
    # last_scan.json frozen at yesterday's content, and a green workflow.
    try:
        portfolio = load_portfolio(root / "portfolios", args.portfolio)
        pdir = portfolio.root
        rules = load_rules(pdir / "config" / "rules.yml")

        if args.flex_xml:
            xml_path = args.flex_xml
        else:
            xml_path = download_snapshot(
                os.environ[portfolio.token_env],
                os.environ[portfolio.query_id_env],
                pdir / "state" / "flex_latest.xml",
            )
        snapshot = parse_snapshot(xml_path)
        # An empty book is a failure, never a clean day. With positions == []
        # and stock_nav == 0 reconcile() passes trivially and the run reports
        # "clean: 0 positions verified, nothing fired" at exit 0, silently -
        # a truncated or mis-scoped Flex statement reading as a calm market.
        if not snapshot.positions:
            raise FlexError(
                "Flex statement contains no open positions - refusing to report "
                "an empty book as a clean scan; check the Flex Query scope"
            )
        snapshot.reconcile()
        ledger = load_ledger(pdir / "ledger")

        declared_book = load_holdings(pdir / "holdings.yml")
        # A declared sleeve with no thresholds must stop the run. Skipping it
        # would silently drop those positions from NAV - the exact failure
        # this whole feature exists to prevent - and defaulting a threshold in
        # code is exactly what the design forbids.
        if declared_book is not None and rules.holdings is None:
            raise HoldingsError(
                f"{pdir / 'holdings.yml'} declares positions but "
                f"{pdir / 'config' / 'rules.yml'} has no 'holdings:' block - add "
                "stale_after_days and max_weight_pct rather than letting the scan "
                "guess at them"
            )
        # The same rule for a loan's alert floor: a book that borrows must
        # state the health factor it tolerates, or write null on purpose.
        if (declared_book is not None and declared_book.loans
                and not rules.holdings.min_health_factor_declared):
            raise HoldingsError(
                f"{pdir / 'holdings.yml'} declares a loan but "
                f"{pdir / 'config' / 'rules.yml'} sets no holdings.min_health_factor - "
                "set the floor, or null to report the loan without alerting"
            )

        # And for the move check: ledgering a declared coin opts it in, so a
        # book that does must say what counts as an unusual move, or null.
        ledgered_declared = ([h for h in declared_book.holdings if h.ticker in ledger]
                             if declared_book is not None else [])
        if ledgered_declared and not rules.holdings.moves_declared:
            raise HoldingsError(
                f"{pdir / 'ledger'} has entries for declared holdings "
                f"({', '.join(h.ticker for h in ledgered_declared)}) but "
                f"{pdir / 'config' / 'rules.yml'} sets no holdings.moves - set the "
                "thresholds, or null to keep the ledger without move alerts"
            )

        # And for equities, where every held name is meant to have a ledger:
        # a book holding one must say what counts as an unusual move, or null.
        ledgered_equities = [p for p in snapshot.positions if p.ticker in ledger]
        if ledgered_equities and not rules.moves_declared:
            raise ValueError(
                f"{pdir / 'config' / 'rules.yml'} sets no 'moves:' block for the "
                "ledgered equities - set the thresholds, or null to scan without "
                "move alerts"
            )

        if args.prices_json:
            # Offline: the file is the only source, so nothing reaches the
            # network and a symbol missing from it is a gap like any other.
            sources = [StaticSource.from_file(args.prices_json)]
        else:
            sources = [YahooSource()]
            if os.environ.get("FINNHUB_API_KEY"):
                sources.append(FinnhubSource(os.environ["FINNHUB_API_KEY"]))

        symbol_for = {p.symbol: yahoo_symbol(p.ticker) for p in snapshot.positions}
        # Declared holdings carry an explicit quote_symbol because
        # yahoo_symbol("CRYPTO:XCN") would strip the namespace to "XCN", which
        # Yahoo does not resolve. Fetched in the same call as the equities.
        declared_symbols = ([h.quote_symbol for h in declared_book.holdings]
                            if declared_book else [])
        prices = fetch_prices(list(symbol_for.values()) + declared_symbols, sources)

        declared_quotes = {sym: prices.quotes[sym] for sym in declared_symbols
                           if sym in prices.quotes}
        # Re-key from Yahoo symbols back to IBKR symbols so evaluate can look them up.
        prices = type(prices)(
            quotes={
                ibkr: prices.quotes[yahoo]
                for ibkr, yahoo in symbol_for.items()
                if yahoo in prices.quotes
            },
            gaps=prices.gaps,
        )

        declared = None
        if declared_book is not None:
            declared, declared_gaps = value_book(
                declared_book, declared_quotes, snapshot.conversion_rates)
            # A gap breaks silence via ScanResult.fired, so an unpriced coin
            # cannot be reported as a clean verified day while invisibly
            # understating NAV.
            #
            # Deduplicate: fetch_prices already gapped any declared symbol it
            # could not resolve, since declared quote_symbols share its request
            # list, while value_book independently reports both that case and a
            # currency-mismatched quote - which fetch_prices does NOT gap,
            # because it did get a quote. So the two lists overlap on unpriced
            # symbols and must not double-report, but neither can be dropped.
            prices = type(prices)(
                quotes=prices.quotes,
                gaps=list(dict.fromkeys(list(prices.gaps) + declared_gaps)),
            )

        # A quote in the wrong currency must never reach peaks.json: the peak
        # is a monotonic running maximum, so one wrong-instrument price would
        # raise it permanently and suppress the tripwire for good.
        verified = {
            p.symbol: prices.quotes[p.symbol]
            for p in snapshot.positions
            if p.symbol in prices.quotes
            and not currency_mismatch(p, prices.quotes[p.symbol])
        }

        peaks_path = pdir / "state" / "peaks.json"
        anchors_path = pdir / "state" / "peak_anchors.json"
        splits_path = pdir / "state" / "splits.json"
        # Before seeding: a peak re-anchored below comes from Yahoo's history,
        # which is already split-adjusted, so it must replace the scaled value.
        adjusted = apply_splits(
            snapshot, ledger, load_peaks(peaks_path), verified, load_book(splits_path),
            lambda p, since: fetch_splits(symbol_for[p.symbol], since, sources), today,
        )
        snapshot, ledger = adjusted.snapshot, adjusted.ledger
        # Seed before evaluating, or the trailing tripwire is inert on a cold start.
        peaks, anchors, seeded_from_price = seed_peaks(
            adjusted.peaks, load_anchors(anchors_path), snapshot.positions,
            verified,
            lambda p, since: fetch_high_since(symbol_for[p.symbol], since, sources),
        )

        # Daily closes for each ledgered holding and the benchmark it is judged
        # against. A failed fetch is left out, and evaluate reports it as a gap.
        # Keyed by ticker for holdings and by quote symbol for benchmarks.
        wanted: dict[str, tuple[str, int]] = {}

        def want(key: str, symbol: str, move_rules) -> None:
            days = move_rules.lookback_days + max(move_rules.horizons_days) + 1
            _, known = wanted.get(key, (symbol, 0))
            wanted[key] = (symbol, max(days, known))

        coin_rules = rules.holdings.moves if rules.holdings is not None else None
        if coin_rules is not None:
            for h in ledgered_declared:
                want(h.ticker, h.quote_symbol, coin_rules)
                bench = benchmark_for(ledger.get(h.ticker), coin_rules)
                want(bench, bench, coin_rules)
        if rules.moves is not None:
            for p in snapshot.positions:
                if p.ticker in ledger:
                    want(p.ticker, symbol_for[p.symbol], rules.moves)
                    bench = benchmark_for(ledger.get(p.ticker), rules.moves)
                    want(bench, bench, rules.moves)
        histories = {}
        for key, (symbol, days) in wanted.items():
            closes = fetch_closes(symbol, days, sources)
            if closes:
                histories[key] = closes

        state_path = pdir / "state" / "last_scan.json"
        # Read before writing: edge-triggered staleness needs yesterday's state.
        previous_state = load_state(state_path)
        result = evaluate(snapshot, prices, ledger, peaks, rules, today,
                          previous_state=previous_state, declared=declared,
                          histories=histories, notices=adjusted.triggers)

        # Use the scan's own NAV: recomputing from evidence would silently drop
        # unpriced positions and report a different figure than the bands used.
        nav = result.nav
        write_state(result, state_path, today, nav, peaks_seeded=seeded_from_price,
                    nav_equity=result.nav_equity)
        # Carry forward every known peak, including tickers absent from this
        # snapshot: the running maximum is the only record there is, so one
        # short snapshot would otherwise truncate peaks.json permanently.
        save_peaks(update_peaks(
            peaks,
            {p.ticker: verified[p.symbol] for p in snapshot.positions
             if p.symbol in verified},
        ), peaks_path)
        save_peaks(anchors, anchors_path)
        save_book(adjusted.book, splits_path)
        # Append-only: last_scan.json is overwritten every run, so a move
        # nobody looked at that week would otherwise be gone by the next one.
        fired_moves = [t.detail for t in result.triggers if t.kind == MOVE]
        if fired_moves:
            with (pdir / "state" / "moves.jsonl").open("a") as log:
                for detail in fired_moves:
                    log.write(json.dumps(detail, sort_keys=True) + "\n")

        if not result.fired:
            # Declared holdings are asserted, not verified - the
            # whole reason the `manual` provenance tag exists. Counting them
            # as "verified" in the one line a clean day produces would
            # contradict that on the single output a reader is most likely to
            # skim without opening last_scan.json.
            manual = sum(1 for row in result.evidence
                        if row.get("provenance") == MANUAL_PROVENANCE)
            verified = len(result.evidence) - manual
            if manual:
                print(f"clean [{portfolio.name}]: {verified} positions "
                      f"verified, {manual} declared, nothing fired")
            else:
                # Unchanged wording for an equity-only book: no declared rows
                # means verified == len(result.evidence), exactly as before.
                print(f"clean [{portfolio.name}]: {verified} positions "
                      "verified, nothing fired")
            return 0

        body = render_alert(result, nav, today, portfolio=portfolio.name)
        alert_path = pdir / "reviews" / f"{today.isoformat()}-daily-alert.md"
        alert_path.parent.mkdir(parents=True, exist_ok=True)
        alert_path.write_text(body)
        print(body)

        if not args.no_email:
            # Which channel carried it is part of the run's evidence: a silent
            # fallback to SMTP today is the warning that Resend is degraded,
            # well before the day neither works.
            channel = deliver(
                f"[portfolio:{portfolio.name}] {len(result.triggers)} trigger(s) "
                f"- {today.isoformat()}",
                body,
                rules.notify,
            )
            print(f"alert delivered via {channel}")
        return 1
    except Exception as exc:
        # args.portfolio, not portfolio.name: the resolution itself can fail,
        # and a failure that cannot say which book it was about is nearly
        # useless when two are scanned in one run.
        print(f"scan failed [{args.portfolio}]: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
