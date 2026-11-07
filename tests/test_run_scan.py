import datetime as dt
import json
from decimal import Decimal
from pathlib import Path

import pytest

from portfolio_ledger import run_scan
from portfolio_ledger.fetch_flex import Position
from portfolio_ledger.portfolio import MANIFEST
from portfolio_ledger.pricefeed import PriceResult, Quote, Split
from portfolio_ledger.run_scan import load_peaks, save_peaks, seed_peaks, write_state
from portfolio_ledger.scan import RISK_LIMIT, SPLIT, TRIPWIRE, ScanResult, Trigger
from tests.conftest import rules_without_holdings

FIXTURES = Path(__file__).resolve().parent / "fixtures"


def test_state_round_trips_with_evidence(tmp_path):
    result = ScanResult(
        triggers=[Trigger("X:A", RISK_LIMIT, "msg", {"pnl_pct": "-30"})],
        evidence=[{"ticker": "X:A", "status": "ok", "price": "7"}],
        gaps=["Y"],
    )
    path = tmp_path / "last_scan.json"
    write_state(result, path, dt.date(2026, 9, 29), Decimal("24000"))
    data = json.loads(path.read_text())
    assert data["date"] == "2026-09-29"
    assert data["nav_eur"] == "24000"
    assert data["gaps"] == ["Y"]
    assert data["triggers"][0]["kind"] == RISK_LIMIT
    assert data["evidence"][0]["ticker"] == "X:A"


def test_peaks_round_trip(tmp_path):
    path = tmp_path / "peaks.json"
    assert load_peaks(path) == {}
    save_peaks({"X:A": "12.5"}, path)
    assert load_peaks(path) == {"X:A": "12.5"}


def _pos(ticker, mark="10", cost="1", opened=dt.date(2026, 1, 1)):
    exch, sym = ticker.split(":")
    return Position(
        ticker=ticker, symbol=sym, conid="1", currency="USD", description="",
        listing_exchange=exch, quantity=Decimal("1"), cost_basis_price=Decimal(cost),
        cost_basis_money=Decimal(cost), mark_price=Decimal(mark),
        fx_rate_to_base=Decimal("1"), open_date=opened,
    )


def _quotes(**prices):
    return {sym: Quote(sym, Decimal(price), "USD", "fake") for sym, price in prices.items()}


def _never(position, since):
    raise AssertionError("no history lookup expected")


def test_the_peak_is_anchored_to_the_highest_close_since_the_open_date():
    """A 52-week high from before the position existed can put a holding at
    -68% the day after it was bought - a drawdown nobody ever held."""
    opened = dt.date(2026, 10, 19)
    seen = {}

    def high_since(position, since):
        seen["since"] = since
        return Decimal("12")

    peaks, anchors, fallback = seed_peaks(
        {}, {}, [_pos("X:A", opened=opened)], _quotes(A="10"), high_since)
    assert peaks["X:A"] == "12"
    assert seen["since"] == opened
    assert anchors == {"X:A": "2026-10-19"}
    assert fallback == []


def test_anchoring_replaces_a_peak_seeded_from_before_the_open_date():
    """The one case where a peak goes down: a legacy 52-week seed is not a
    high this holding ever reached, so the running maximum must not keep it."""
    peaks, anchors, _ = seed_peaks(
        {"X:A": "73.5"}, {}, [_pos("X:A")], _quotes(A="10"), lambda p, s: Decimal("12"))
    assert peaks["X:A"] == "12"
    assert anchors["X:A"] == "2026-01-01"


def test_todays_price_counts_when_history_has_not_caught_up():
    peaks, _, _ = seed_peaks(
        {}, {}, [_pos("X:A")], _quotes(A="15"), lambda p, s: Decimal("12"))
    assert peaks["X:A"] == "15"


def test_an_anchored_peak_is_left_to_update_peaks():
    """update_peaks owns the running maximum once the anchor is set."""
    peaks, anchors, _ = seed_peaks(
        {"X:A": "99"}, {"X:A": "2026-01-01"}, [_pos("X:A")], _quotes(A="10"), _never)
    assert peaks["X:A"] == "99"
    assert anchors == {"X:A": "2026-01-01"}


def test_a_new_open_date_re_anchors_the_peak():
    """A full exit and a later re-entry is a new holding with a new peak."""
    peaks, anchors, _ = seed_peaks(
        {"X:A": "99"}, {"X:A": "2025-05-05"}, [_pos("X:A")], _quotes(A="10"),
        lambda p, s: Decimal("11"))
    assert peaks["X:A"] == "11"
    assert anchors["X:A"] == "2026-01-01"


def test_without_an_open_date_a_new_ticker_starts_at_its_cost():
    """No Lot rows in the Flex query (a Summary-only query). The scan sees a new buy
    the night it fills, so max(cost, today) is the high since open, near enough."""
    peaks, anchors, fallback = seed_peaks(
        {}, {}, [_pos("X:A", cost="30", opened=None)], _quotes(A="25"), _never)
    assert peaks["X:A"] == "30"
    assert anchors == {}
    assert fallback == []


def test_without_an_open_date_a_price_above_cost_is_the_start():
    peaks, _, _ = seed_peaks(
        {}, {}, [_pos("X:A", cost="20", opened=None)], _quotes(A="25"), _never)
    assert peaks["X:A"] == "25"


def test_without_an_open_date_a_known_peak_is_kept():
    peaks, _, _ = seed_peaks(
        {"X:A": "99"}, {}, [_pos("X:A", opened=None)], _quotes(A="10"), _never)
    assert peaks["X:A"] == "99"


def test_a_failed_history_lookup_is_not_recorded_as_an_anchor():
    """Leave the anchor unset so the next run tries again."""
    peaks, anchors, _ = seed_peaks(
        {}, {}, [_pos("X:A", cost="30")], _quotes(A="25"), lambda p, s: None)
    assert peaks["X:A"] == "30"
    assert anchors == {}
    known, anchors, _ = seed_peaks(
        {"X:A": "99"}, {}, [_pos("X:A")], _quotes(A="25"), lambda p, s: None)
    assert known["X:A"] == "99"
    assert anchors == {}


def test_a_zero_basis_falls_back_to_todays_price_and_is_recorded():
    """A suppressed tripwire must be a dated, visible fact, not an absence."""
    peaks, _, fallback = seed_peaks(
        {}, {}, [_pos("X:A", cost="0", opened=None)], _quotes(A="10"), _never)
    assert peaks["X:A"] == "10"
    assert fallback == ["X:A"]


def test_an_unpriced_ticker_with_no_basis_is_left_unseeded():
    """Better an absent peak than a fabricated one."""
    peaks, _, fallback = seed_peaks(
        {}, {}, [_pos("X:A", cost="0", opened=None)], {}, _never)
    assert "X:A" not in peaks
    assert fallback == []


def test_a_short_snapshot_does_not_truncate_peak_history():
    """save_peaks used to rebuild the dict from snapshot.positions only, so any
    snapshot that came back short permanently dropped the missing tickers. The
    running maximum is the only record there is - there is no recovery."""
    quotes = _quotes(A="10")
    peaks, anchors, _ = seed_peaks(
        {"X:A": "20", "X:GONE": "99"}, {"X:A": "2026-01-01", "X:GONE": "2025-01-01"},
        [_pos("X:A")], quotes, _never)
    kept = run_scan.update_peaks(peaks, {"X:A": quotes["A"]})
    assert kept["X:GONE"] == "99"
    assert kept["X:A"] == "20"
    assert anchors["X:GONE"] == "2025-01-01"


def test_state_records_the_fallback_seeded_tickers(tmp_path):
    result = ScanResult(triggers=[], evidence=[], gaps=[])
    path = tmp_path / "last_scan.json"
    write_state(result, path, dt.date(2026, 9, 29), Decimal("1"), peaks_seeded=["X:A"])
    assert json.loads(path.read_text())["peaks_seeded"] == ["X:A"]


def test_a_split_reaches_the_scan_restated_end_to_end(monkeypatch, tmp_path):
    """The night after a 4-for-1: the fixture's Flex statement is pre-split and
    the quote is post-split. Unhandled, 62.50 sits under the 150 stop, far under
    the 300 peak, and the position reads as three quarters gone."""
    monkeypatch.setattr(run_scan, "fetch_prices", lambda symbols, sources: PriceResult(
        quotes={"XMEM": Quote("XMEM", Decimal("62.50"), "USD", "fake"),
                "XDRN.AX": Quote("XDRN.AX", Decimal("2.00"), "AUD", "fake")},
        gaps=[]))
    monkeypatch.setattr(run_scan, "fetch_high_since", lambda symbol, since, sources: None)
    monkeypatch.setattr(run_scan, "fetch_splits", lambda symbol, since, sources: (
        [Split(dt.date.today(), Decimal(4))] if symbol == "XMEM" else []))

    root = make_root(tmp_path)
    state = portfolio_dir(root) / "state"
    (state / "peaks.json").write_text(json.dumps({"NASDAQ:XMEM": "300"}))
    (state / "peak_anchors.json").write_text(json.dumps({"NASDAQ:XMEM": "2026-03-02"}))
    (state / "splits.json").write_text(
        json.dumps({"NASDAQ:XMEM": {"since": "2026-03-02", "applied": []}}))

    run_scan.main(["--portfolio", "test",
                   "--flex-xml", str(FIXTURES / "flex_sample_balanced.xml"), "--no-email"],
                  root=root)

    data = json.loads((state / "last_scan.json").read_text())
    xmem = next(row for row in data["evidence"] if row["ticker"] == "NASDAQ:XMEM")
    kinds = {t["kind"] for t in data["triggers"] if t["ticker"] == "NASDAQ:XMEM"}
    assert TRIPWIRE not in kinds
    assert SPLIT in kinds
    assert Decimal(xmem["from_peak_pct"]) == Decimal("-16.7")
    assert Decimal(xmem["value_base"]) == pytest.approx(Decimal("675"), abs=Decimal("1"))
    assert Decimal(json.loads((state / "peaks.json").read_text())["NASDAQ:XMEM"]) == Decimal(75)
    assert json.loads((state / "splits.json").read_text())["NASDAQ:XMEM"]["applied"]


def test_an_empty_book_is_a_failure_not_a_clean_day(monkeypatch, capsys, tmp_path):
    """positions == [] with stock_nav == 0 reconciles trivially, so the run
    used to report "clean: 0 positions verified, nothing fired" at exit 0."""
    monkeypatch.setattr(
        run_scan, "fetch_prices", lambda symbols, sources: PriceResult(quotes={}, gaps=[])
    )
    monkeypatch.setattr(run_scan, "fetch_high_since", lambda symbol, since, sources: None)

    exit_code = run_scan.main(
        ["--portfolio", "test",
         "--flex-xml", str(FIXTURES / "flex_sample_empty.xml"), "--no-email"],
        root=make_root(tmp_path),
    )
    assert exit_code == 2
    assert "clean" not in capsys.readouterr().out


def test_an_arithmetic_fault_in_evaluate_is_exit_2_not_a_traceback(monkeypatch, tmp_path):
    """evaluate() used to be called outside main()'s try/except, so a fault in
    it escaped main() entirely - skipping write_state, save_peaks, the alert
    file and send_email, and still leaving the workflow green."""
    def fake_fetch_prices(symbols, sources):
        return PriceResult(quotes={}, gaps=list(symbols))

    def boom(*args, **kwargs):
        raise ZeroDivisionError("division by zero")

    monkeypatch.setattr(run_scan, "fetch_prices", fake_fetch_prices)
    monkeypatch.setattr(run_scan, "fetch_high_since", lambda symbol, since, sources: None)
    monkeypatch.setattr(run_scan, "evaluate", boom)

    root = make_root(tmp_path)
    exit_code = run_scan.main(
        ["--portfolio", "test",
         "--flex-xml", str(FIXTURES / "flex_sample_balanced.xml"), "--no-email"],
        root=root,
    )
    assert exit_code == 2
    # The fault must not be mistaken for a completed scan.
    assert not (portfolio_dir(root) / "state" / "last_scan.json").exists()


LEDGER_XMEM = """---
ticker: NASDAQ:XMEM
currency: USD
theme: AI Bottlenecks
conviction: 7
stop: { op: "<=", value: 150 }
target: null
stale_after: "2026-12-31"
---
## Thesis
Fixture entry for the end-to-end wiring test.

## Decisions
- 2026-09-29 - fixture, not a real decision
"""


MANIFEST_BODY = """\
enabled: true
ibkr:
  token_env: IBKR_FLEX_TOKEN_TEST
  query_id_env: IBKR_FLEX_QUERY_ID_TEST
sheet_id: null
"""


def make_root(tmp_path, ledger_files=(("XMEM.md", LEDGER_XMEM),), name="test"):
    """A self-contained repo root: main() builds every path off it.

    The layout mirrors production - portfolios/<name>/ holding the manifest,
    config, ledger, state and reviews - so these tests exercise the same path
    resolution the real scan uses rather than a simplified stand-in.
    """
    pdir = tmp_path / "portfolios" / name
    (pdir / "config").mkdir(parents=True)
    # The sample config minus any holdings block: a test portfolio starts with
    # no declared sleeve, and the tests that want one add the thresholds
    # themselves.
    (pdir / "config" / "rules.yml").write_text(rules_without_holdings())
    (pdir / MANIFEST).write_text(MANIFEST_BODY)
    (pdir / "ledger").mkdir()
    for name_, body in ledger_files:
        (pdir / "ledger" / name_).write_text(body)
    (pdir / "state").mkdir()
    (pdir / "reviews").mkdir()
    return tmp_path


def portfolio_dir(root, name="test"):
    """Where make_root put the portfolio, for assertions about written state."""
    return root / "portfolios" / name


def test_main_end_to_end_smoke(monkeypatch, tmp_path):
    """Offline, hermetic smoke test of main()'s wiring.

    main() takes a root parameter, so this runs entirely inside tmp_path with
    its own ledger and its own copy of config/rules.yml. It no longer writes
    into the real state/ and reviews/ and restores them in a finally, and it is
    no longer coupled to a particular file existing in the real ledger.

    Network-free: fetch_prices and fetch_high_since are both monkeypatched so no
    source is ever hit, and --no-email skips SmtpConfig/send_email entirely.
    """
    def fake_fetch_prices(symbols, sources):
        # Keyed by Yahoo symbol, matching the real fetch_prices contract -
        # main() re-keys these back to raw IBKR symbols before scan.evaluate.
        return PriceResult(
            quotes={
                "XMEM": Quote("XMEM", Decimal("250.00"), "USD", "fake"),
                "XDRN.AX": Quote("XDRN.AX", Decimal("2.00"), "AUD", "fake"),
            },
            gaps=[],
        )

    monkeypatch.setattr(run_scan, "fetch_prices", fake_fetch_prices)
    monkeypatch.setattr(
        run_scan, "fetch_high_since",
        lambda symbol, since, sources: {"XMEM": Decimal("300"), "XDRN.AX": Decimal("4")}.get(symbol),
    )

    root = make_root(tmp_path)
    today = dt.date.today()

    exit_code = run_scan.main(
        ["--portfolio", "test",
         "--flex-xml", str(FIXTURES / "flex_sample_balanced.xml"), "--no-email"],
        root=root,
    )
    # ASX:XDRN has no ledger entry here, so evaluate fires `unledgered` for it
    # regardless of price - the scan cannot be clean.
    assert exit_code == 1

    pdir = portfolio_dir(root)
    data = json.loads((pdir / "state" / "last_scan.json").read_text())
    assert data["date"] == today.isoformat()
    assert {row["ticker"] for row in data["evidence"]} == {"ASX:XDRN", "NASDAQ:XMEM"}

    # The trailing tripwire is live on the very first run: anchored to the
    # high since the open date, not to today's price.
    assert json.loads((pdir / "state" / "peaks.json").read_text())["NASDAQ:XMEM"] == "300"
    anchors = json.loads((pdir / "state" / "peak_anchors.json").read_text())
    assert anchors["NASDAQ:XMEM"] == "2026-03-02"
    # The open date is evidence: it is how a run shows the Lot rows arrived.
    xmem = next(row for row in data["evidence"] if row["ticker"] == "NASDAQ:XMEM")
    assert xmem["open_date"] == "2026-03-02"
    assert (pdir / "reviews" / f"{today.isoformat()}-daily-alert.md").exists()


def test_staleness_does_not_refire_across_two_consecutive_runs(monkeypatch, tmp_path):
    """The end-to-end half of the edge trigger: the state written by run one
    must suppress the same staleness trigger in run two."""
    stale = LEDGER_XMEM.replace('stale_after: "2026-12-31"', 'stale_after: "2020-01-01"')
    monkeypatch.setattr(
        run_scan, "fetch_prices",
        lambda symbols, sources: PriceResult(
            quotes={
                "XMEM": Quote("XMEM", Decimal("250.00"), "USD", "fake"),
                "XDRN.AX": Quote("XDRN.AX", Decimal("2.00"), "AUD", "fake"),
            },
            gaps=[],
        ),
    )
    monkeypatch.setattr(run_scan, "fetch_high_since", lambda symbol, since, sources: None)

    root = make_root(tmp_path, ledger_files=(("XMEM.md", stale),))
    argv = ["--portfolio", "test",
            "--flex-xml", str(FIXTURES / "flex_sample_balanced.xml"), "--no-email"]
    pdir = portfolio_dir(root)

    run_scan.main(argv, root=root)
    first = json.loads((pdir / "state" / "last_scan.json").read_text())
    assert any(t["kind"] == "staleness" and t["ticker"] == "NASDAQ:XMEM"
               for t in first["triggers"])

    run_scan.main(argv, root=root)
    second = json.loads((pdir / "state" / "last_scan.json").read_text())
    assert not any(t["kind"] == "staleness" for t in second["triggers"])
    # ...but the condition is still provable in the evidence.
    row = next(r for r in second["evidence"] if r["ticker"] == "NASDAQ:XMEM")
    assert row["stale_after"] == "2020-01-01"


def test_portfolio_is_required(tmp_path):
    """No default. With two books an implicit default means a run intended for
    one silently scans the other and reports a plausible clean result."""
    with pytest.raises(SystemExit):
        run_scan.main(["--no-email"], root=make_root(tmp_path))


def test_an_unknown_portfolio_name_is_exit_2_not_a_half_empty_scan(tmp_path, capsys):
    """Verified by hand once and never automated - load-bearing, because a
    typo'd --portfolio must not resolve to an empty directory and report a
    clean day for a book nobody actually scanned."""
    exit_code = run_scan.main(
        ["--portfolio", "does-not-exist", "--no-email"], root=make_root(tmp_path)
    )
    assert exit_code == 2
    err = capsys.readouterr().err
    assert "does-not-exist" in err


HOLDINGS_BTC = """\
as_of: {as_of}
positions:
  - ticker: CRYPTO:XCN
    quantity: "0.5"
    quote_symbol: XCN-USD
    currency: USD
    cost_basis_price: "40000"
    theme: Crypto
"""

HOLDINGS_RULES = """
holdings:
  stale_after_days: 30
  max_weight_pct: 30
"""


def test_a_declared_holding_reaches_nav_and_the_evidence(monkeypatch, tmp_path):
    """The whole Phase 2 wiring, offline: holdings.yml -> priced -> NAV ->
    evidence, with the equity bands untouched."""
    root = make_root(tmp_path)
    pdir = portfolio_dir(root)
    (pdir / "holdings.yml").write_text(
        HOLDINGS_BTC.format(as_of=dt.date.today().isoformat()))
    rules_path = pdir / "config" / "rules.yml"
    rules_path.write_text(rules_path.read_text() + HOLDINGS_RULES)

    def fake_fetch_prices(symbols, sources):
        # XCN-USD must be in the requested symbol list, or the declared
        # holding could never be priced.
        assert "XCN-USD" in symbols
        return PriceResult(
            quotes={
                "XMEM": Quote("XMEM", Decimal("250.00"), "USD", "fake"),
                "XDRN.AX": Quote("XDRN.AX", Decimal("2.00"), "AUD", "fake"),
                "XCN-USD": Quote("XCN-USD", Decimal("60000"), "USD", "fake"),
            },
            gaps=[],
        )

    monkeypatch.setattr(run_scan, "fetch_prices", fake_fetch_prices)
    monkeypatch.setattr(
        run_scan, "fetch_high_since",
        lambda symbol, since, sources: {"XMEM": Decimal("300"), "XDRN.AX": Decimal("4")}.get(symbol),
    )

    exit_code = run_scan.main(
        ["--portfolio", "test",
         "--flex-xml", str(FIXTURES / "flex_sample_balanced.xml"), "--no-email"],
        root=root,
    )
    assert exit_code == 1  # ASX:XDRN is unledgered in this fixture

    data = json.loads((pdir / "state" / "last_scan.json").read_text())
    row = next(r for r in data["evidence"] if r["ticker"] == "CRYPTO:XCN")
    assert row["provenance"] == "manual"
    assert row["pnl_pct"] == "50.0"  # 60000/40000 - 1
    assert Decimal(data["nav_eur"]) > Decimal(data["nav_equity_eur"])
    # No peak was seeded for the coin: peaks.json stays equity-only.
    assert "CRYPTO:XCN" not in json.loads((pdir / "state" / "peaks.json").read_text())


def test_holdings_without_a_rules_block_is_exit_2_not_a_silent_skip(
        monkeypatch, tmp_path, capsys):
    """A declared sleeve with no thresholds must stop the scan. Skipping it
    would silently drop the positions from NAV, which is the failure this
    whole feature exists to prevent."""
    root = make_root(tmp_path)
    pdir = portfolio_dir(root)
    (pdir / "holdings.yml").write_text(
        HOLDINGS_BTC.format(as_of=dt.date.today().isoformat()))
    # Deliberately NOT adding the holdings: block to rules.yml.

    monkeypatch.setattr(run_scan, "fetch_prices",
                        lambda symbols, sources: PriceResult(quotes={}, gaps=[]))
    monkeypatch.setattr(run_scan, "fetch_high_since", lambda symbol, since, sources: None)

    exit_code = run_scan.main(
        ["--portfolio", "test",
         "--flex-xml", str(FIXTURES / "flex_sample_balanced.xml"), "--no-email"],
        root=root,
    )
    assert exit_code == 2
    assert "holdings" in capsys.readouterr().err


def test_an_unpriced_declared_symbol_appears_exactly_once_in_the_gaps(monkeypatch, tmp_path):
    """fetch_prices already gaps a symbol no source could resolve, and
    declared quote_symbols share its request list - so value_book must not
    report that same gap a second time. An `in` assertion would pass against
    the bug; only a count proves it."""
    root = make_root(tmp_path)
    pdir = portfolio_dir(root)
    (pdir / "holdings.yml").write_text(
        HOLDINGS_BTC.format(as_of=dt.date.today().isoformat()))
    rules_path = pdir / "config" / "rules.yml"
    rules_path.write_text(rules_path.read_text() + HOLDINGS_RULES)

    def fake_fetch_prices(symbols, sources):
        assert "XCN-USD" in symbols
        # XCN-USD could not be resolved by any source - exactly what the real
        # fetch_prices does: it is in gaps, and absent from quotes.
        return PriceResult(
            quotes={
                "XMEM": Quote("XMEM", Decimal("250.00"), "USD", "fake"),
                "XDRN.AX": Quote("XDRN.AX", Decimal("2.00"), "AUD", "fake"),
            },
            gaps=["XCN-USD"],
        )

    monkeypatch.setattr(run_scan, "fetch_prices", fake_fetch_prices)
    monkeypatch.setattr(
        run_scan, "fetch_high_since",
        lambda symbol, since, sources: {"XMEM": Decimal("300"), "XDRN.AX": Decimal("4")}.get(symbol),
    )

    run_scan.main(
        ["--portfolio", "test",
         "--flex-xml", str(FIXTURES / "flex_sample_balanced.xml"), "--no-email"],
        root=root,
    )

    data = json.loads((pdir / "state" / "last_scan.json").read_text())
    assert data["gaps"].count("XCN-USD") == 1


def test_clean_path_print_is_unchanged_for_an_equity_only_book(monkeypatch, tmp_path, capsys):
    """No declared rows at all: the clean-day print must read exactly as it
    did before declared holdings existed, with no "0 declared" clause."""
    monkeypatch.setattr(
        run_scan, "fetch_prices",
        lambda symbols, sources: PriceResult(quotes={}, gaps=[]),
    )
    monkeypatch.setattr(run_scan, "fetch_high_since", lambda symbol, since, sources: None)

    clean_result = ScanResult(
        triggers=[], gaps=[],
        evidence=[{"ticker": "NASDAQ:XMEM", "status": "ok"},
                  {"ticker": "ASX:XDRN", "status": "ok"}],
        nav=Decimal("1"), nav_equity=Decimal("1"),
    )
    monkeypatch.setattr(run_scan, "evaluate", lambda *a, **kw: clean_result)

    root = make_root(tmp_path)
    exit_code = run_scan.main(
        ["--portfolio", "test",
         "--flex-xml", str(FIXTURES / "flex_sample_balanced.xml"), "--no-email"],
        root=root,
    )
    assert exit_code == 0
    out = capsys.readouterr().out
    assert "clean [test]: 2 positions verified, nothing fired" in out
    assert "declared" not in out


def test_clean_path_print_splits_verified_from_declared(monkeypatch, tmp_path, capsys):
    """Declared rows are asserted, not verified - the clean-day
    print must not fold a manual row into "positions verified"."""
    monkeypatch.setattr(
        run_scan, "fetch_prices",
        lambda symbols, sources: PriceResult(quotes={}, gaps=[]),
    )
    monkeypatch.setattr(run_scan, "fetch_high_since", lambda symbol, since, sources: None)

    clean_result = ScanResult(
        triggers=[], gaps=[],
        evidence=[
            {"ticker": "NASDAQ:XMEM", "status": "ok"},
            {"ticker": "ASX:XDRN", "status": "ok"},
            {"ticker": "CRYPTO:XCN", "status": "ok", "provenance": "manual"},
        ],
        nav=Decimal("1"), nav_equity=Decimal("1"),
    )
    monkeypatch.setattr(run_scan, "evaluate", lambda *a, **kw: clean_result)

    root = make_root(tmp_path)
    exit_code = run_scan.main(
        ["--portfolio", "test",
         "--flex-xml", str(FIXTURES / "flex_sample_balanced.xml"), "--no-email"],
        root=root,
    )
    assert exit_code == 0
    out = capsys.readouterr().out
    assert "clean [test]: 2 positions verified, 1 declared, nothing fired" in out


def test_a_currency_mismatched_declared_quote_still_becomes_a_gap(monkeypatch, tmp_path):
    """fetch_prices never gaps a symbol it DID get a quote for, so a
    wrong-currency quote is only caught by value_book's own currency check.
    Deduplicating the two gap lists must not swallow this case - the coin
    would otherwise vanish from NAV with nothing reported."""
    root = make_root(tmp_path)
    pdir = portfolio_dir(root)
    (pdir / "holdings.yml").write_text(
        HOLDINGS_BTC.format(as_of=dt.date.today().isoformat()))
    rules_path = pdir / "config" / "rules.yml"
    rules_path.write_text(rules_path.read_text() + HOLDINGS_RULES)

    def fake_fetch_prices(symbols, sources):
        assert "XCN-USD" in symbols
        return PriceResult(
            quotes={
                "XMEM": Quote("XMEM", Decimal("250.00"), "USD", "fake"),
                "XDRN.AX": Quote("XDRN.AX", Decimal("2.00"), "AUD", "fake"),
                # Wrong currency: the holding declares USD. fetch_prices did
                # find a quote, so it is not in fetch_prices's own gaps.
                "XCN-USD": Quote("XCN-USD", Decimal("60000"), "EUR", "fake"),
            },
            gaps=[],
        )

    monkeypatch.setattr(run_scan, "fetch_prices", fake_fetch_prices)
    monkeypatch.setattr(
        run_scan, "fetch_high_since",
        lambda symbol, since, sources: {"XMEM": Decimal("300"), "XDRN.AX": Decimal("4")}.get(symbol),
    )

    exit_code = run_scan.main(
        ["--portfolio", "test",
         "--flex-xml", str(FIXTURES / "flex_sample_balanced.xml"), "--no-email"],
        root=root,
    )
    assert exit_code == 1  # never a clean day while a gap is unreported

    data = json.loads((pdir / "state" / "last_scan.json").read_text())
    assert data["gaps"].count("XCN-USD") == 1
    assert not any(r["ticker"] == "CRYPTO:XCN" for r in data["evidence"])


HOLDINGS_LOAN = """
loans:
  - id: example-loan
    lender: Example Lending Protocol
    currency: USD
    debt: "10000"
    collateral:
      - {ticker: CRYPTO:XCN, liquidation_threshold_pct: "78"}
"""


def _xcn_prices(monkeypatch):
    monkeypatch.setattr(run_scan, "fetch_prices", lambda symbols, sources: PriceResult(
        quotes={
            "XMEM": Quote("XMEM", Decimal("250.00"), "USD", "fake"),
            "XDRN.AX": Quote("XDRN.AX", Decimal("2.00"), "AUD", "fake"),
            "XCN-USD": Quote("XCN-USD", Decimal("60000"), "USD", "fake"),
        },
        gaps=[],
    ))
    monkeypatch.setattr(run_scan, "fetch_high_since", lambda symbol, since, sources: None)


def test_a_loan_nets_nav_and_reaches_the_state(monkeypatch, tmp_path):
    """0.5 XCN at 60000 against 10000 owed at a 78% threshold: health factor
    2.34. The state carries the debt so a reader can show it as a liability."""
    root = make_root(tmp_path)
    pdir = portfolio_dir(root)
    (pdir / "holdings.yml").write_text(
        HOLDINGS_BTC.format(as_of=dt.date.today().isoformat()) + HOLDINGS_LOAN)
    rules_path = pdir / "config" / "rules.yml"
    rules_path.write_text(rules_path.read_text() + HOLDINGS_RULES
                          + "  min_health_factor: 2.5\n")
    _xcn_prices(monkeypatch)

    run_scan.main(["--portfolio", "test",
                   "--flex-xml", str(FIXTURES / "flex_sample_balanced.xml"), "--no-email"],
                  root=root)

    data = json.loads((pdir / "state" / "last_scan.json").read_text())
    loan = data["loans"][0]
    assert loan["id"] == "example-loan"
    # The equities are priced now, so NAV is built from real values, not zeros.
    assert not data["gaps"]
    assert Decimal(data["nav_equity_eur"]) > 0
    assert loan["health_factor"] == "2.34"
    debt = Decimal(loan["debt_base"])
    assert Decimal(data["nav_debt_eur"]) == debt
    coin = Decimal(next(r for r in data["evidence"]
                        if r["ticker"] == "CRYPTO:XCN")["value_base"])
    # nav = equity + coin - debt, to the cent the evidence was rounded to.
    assert abs(Decimal(data["nav_eur"])
               - (Decimal(data["nav_equity_eur"]) + coin - debt)) < Decimal("0.01")
    assert any(t["kind"] == "health_factor" for t in data["triggers"])


def test_loans_without_a_min_health_factor_choice_is_exit_2(monkeypatch, tmp_path, capsys):
    """A book that borrows must say what health factor it tolerates, or say
    null on purpose. Silence would be an alert threshold decided in code."""
    root = make_root(tmp_path)
    pdir = portfolio_dir(root)
    (pdir / "holdings.yml").write_text(
        HOLDINGS_BTC.format(as_of=dt.date.today().isoformat()) + HOLDINGS_LOAN)
    rules_path = pdir / "config" / "rules.yml"
    rules_path.write_text(rules_path.read_text() + HOLDINGS_RULES)
    _xcn_prices(monkeypatch)

    exit_code = run_scan.main(
        ["--portfolio", "test",
         "--flex-xml", str(FIXTURES / "flex_sample_balanced.xml"), "--no-email"],
        root=root,
    )
    assert exit_code == 2
    assert "min_health_factor" in capsys.readouterr().err


HOLDINGS_COIN = """\
as_of: {as_of}
positions:
  - ticker: CRYPTO:XBM
    quantity: "0.5"
    quote_symbol: XBM-USD
    currency: USD
    theme: Crypto
  - ticker: CRYPTO:XQT
    quantity: "3000"
    quote_symbol: XQT-USD
    currency: USD
    theme: Crypto
"""

LEDGER_COIN = """---
ticker: CRYPTO:XQT
currency: USD
theme: Crypto - identity
conviction: 5
stale_after: "2027-01-01"
---
## Thesis
Fixture.
"""

MOVES_RULES = """
holdings:
  stale_after_days: 30
  max_weight_pct: null
  moves:
    benchmark: XBM-USD
    lookback_days: 90
    horizons_days: [1, 3, 7]
    z_threshold: 3
    min_move_pct: 15
"""


def _calm_then(final_move, wobble):
    """120 daily closes ending today: a zig-zag, then `final_move` on the last day."""
    today = dt.date.today()
    closes, price = {}, Decimal(100)
    for i in range(120, 0, -1):
        price *= Decimal(1 + (wobble if i % 2 else -wobble))
        closes[today - dt.timedelta(days=i)] = price
    closes[today] = price * Decimal(1 + final_move)
    return closes


def _coin_root(tmp_path, rules=MOVES_RULES):
    root = make_root(tmp_path, ledger_files=(("XMEM.md", LEDGER_XMEM),
                                             ("CRYPTO-XQT.md", LEDGER_COIN)))
    pdir = portfolio_dir(root)
    (pdir / "holdings.yml").write_text(
        HOLDINGS_COIN.format(as_of=dt.date.today().isoformat()))
    rules_path = pdir / "config" / "rules.yml"
    rules_path.write_text(rules_path.read_text() + rules)
    return root, pdir


def _coin_prices(symbols, sources):
    return PriceResult(quotes={
        "XMEM": Quote("XMEM", Decimal("250.00"), "USD", "fake"),
        "XDRN.AX": Quote("XDRN.AX", Decimal("2.00"), "AUD", "fake"),
        "XBM-USD": Quote("XBM-USD", Decimal("80000"), "USD", "fake"),
        "XQT-USD": Quote("XQT-USD", Decimal("0.40"), "USD", "fake"),
    }, gaps=[])


def test_a_ledgered_coins_move_alerts_and_is_logged(monkeypatch, tmp_path):
    root, pdir = _coin_root(tmp_path)
    requested = []

    def fake_closes(symbol, days, sources):
        requested.append(symbol)
        return _calm_then(0.30, 0.02) if symbol == "XQT-USD" else _calm_then(0, 0.01)

    monkeypatch.setattr(run_scan, "fetch_prices", _coin_prices)
    monkeypatch.setattr(run_scan, "fetch_high_since", lambda symbol, since, sources: None)
    monkeypatch.setattr(run_scan, "fetch_closes", fake_closes)

    exit_code = run_scan.main(
        ["--portfolio", "test",
         "--flex-xml", str(FIXTURES / "flex_sample_balanced.xml"), "--no-email"],
        root=root,
    )
    assert exit_code == 1
    # The coin and the benchmark, never the unledgered XBM position as a coin.
    assert sorted(requested) == ["XBM-USD", "XQT-USD"]
    data = json.loads((pdir / "state" / "last_scan.json").read_text())
    assert any(t["kind"] == "move" and t["ticker"] == "CRYPTO:XQT" for t in data["triggers"])
    logged = [json.loads(line) for line in
              (pdir / "state" / "moves.jsonl").read_text().splitlines()]
    assert len(logged) == 1 and logged[0]["ticker"] == "CRYPTO:XQT"
    assert logged[0]["direction"] == "up"


def test_a_ledgered_coin_without_a_moves_choice_is_exit_2(monkeypatch, tmp_path, capsys):
    root, _ = _coin_root(tmp_path, rules=MOVES_RULES.split("  moves:")[0])
    monkeypatch.setattr(run_scan, "fetch_prices", _coin_prices)
    monkeypatch.setattr(run_scan, "fetch_high_since", lambda symbol, since, sources: None)
    exit_code = run_scan.main(
        ["--portfolio", "test",
         "--flex-xml", str(FIXTURES / "flex_sample_balanced.xml"), "--no-email"],
        root=root,
    )
    assert exit_code == 2
    assert "holdings.moves" in capsys.readouterr().err
