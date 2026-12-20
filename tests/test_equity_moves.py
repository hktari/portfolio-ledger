"""The move check on ledgered equities: the same machinery as the coins',
on a weekday-only price history and a top-level `moves:` block."""
import datetime as dt
import json
import re
from dataclasses import replace
from decimal import Decimal

import pytest

from portfolio_ledger.moves import (
    STOCK_SPECIFIC, WITH_MARKET, MoveRules, measure, replay, strongest,
)
from portfolio_ledger.scan import MOVE, evaluate
from tests.test_scan import RULES as SCAN_RULES, entry, position, prices, snapshot

D = Decimal
# A Thursday, so the week around it has a weekend in it.
END = dt.date(2026, 12, 17)
TICKER = "NYSE:XJMP"
SYMBOL = "XJMP"
RULES = MoveRules(benchmark="XSPY", lookback_days=365, horizons_days=(1, 7, 30),
                  z_threshold=D("3"), min_move_pct=D("20"))


def weekdays(final_moves=(), sessions=300, wobble=0.02, end=END) -> dict[dt.date, Decimal]:
    """A calm weekday-only zig-zag ending on `end`, then `final_moves` on the
    last sessions. No Saturday or Sunday close, as for any listed stock."""
    days, day = [], end
    while len(days) < sessions:
        if day.weekday() < 5:
            days.append(day)
        day -= dt.timedelta(days=1)
    days.reverse()
    calm = len(days) - len(final_moves)
    closes, price = {}, D(100)
    for i, day in enumerate(days):
        if i < calm:
            price *= D(1 + (wobble if i % 2 else -wobble))
        else:
            price *= D(1 + final_moves[i - calm])
        closes[day] = price
    return closes


def index(final_moves=(), end=END):
    return weekdays(final_moves, wobble=0.005, end=end)


# --- measure ---------------------------------------------------------------

def test_a_weekday_history_measures_every_horizon():
    horizons = measure(weekdays(), index(), RULES)
    assert [h.days for h in horizons] == [1, 7, 30]
    assert all(h.z_raw is not None for h in horizons)
    assert strongest(horizons, RULES, STOCK_SPECIFIC) is None


def test_mondays_one_day_move_is_measured_from_fridays_close():
    monday = dt.date(2026, 12, 14)
    closes, bench = weekdays(end=monday), index(end=monday)
    horizon = measure(closes, bench, RULES)[0]
    friday = monday - dt.timedelta(days=3)
    assert horizon.days == 1
    assert horizon.move_pct == (closes[monday] / closes[friday] - 1) * 100


def test_a_gap_longer_than_a_long_weekend_is_not_stretched_over():
    closes = weekdays()
    # A week-long hole before END: the 1-day window has nothing to start from.
    for back in range(1, 8):
        closes.pop(END - dt.timedelta(days=back), None)
    assert 1 not in [h.days for h in measure(closes, index(), RULES)]


def test_a_stock_only_jump_is_stock_specific():
    move = strongest(measure(weekdays([0.40]), index(), RULES), RULES, STOCK_SPECIFIC)
    assert move.kind == STOCK_SPECIFIC and move.direction == "up"
    assert move.value_pct == move.horizon.excess_pct


def test_a_jump_the_index_shares_is_with_the_market():
    move = strongest(measure(weekdays([0.40]), weekdays([0.40]), RULES), RULES,
                     STOCK_SPECIFIC)
    assert move.kind == WITH_MARKET and move.value_pct == move.horizon.move_pct


def test_a_slow_run_short_of_any_line_is_caught_on_the_month():
    # Twenty sessions of +2.5%: no day is unusual, the month is (+64%).
    move = strongest(measure(weekdays([0.025] * 20, wobble=0.01), index(), RULES),
                     RULES, STOCK_SPECIFIC)
    assert move is not None and move.horizon.days in (7, 30)


def test_a_drop_fires_down():
    move = strongest(measure(weekdays([-0.40]), index(), RULES), RULES, STOCK_SPECIFIC)
    assert move.direction == "down"


# --- replay ----------------------------------------------------------------

def test_replay_fires_on_the_jump_and_again_only_when_it_goes_further():
    # +40% on Thursday, then +30% more on Friday: the second day is 10+ points
    # further than the first spoke (renotify_pct), so it speaks again; a quiet
    # Monday after it does not.
    end = END + dt.timedelta(days=4)  # the Monday after
    closes = weekdays([0.40, 0.30, 0.0], end=end)
    fired = replay(closes, index(end=end), RULES, D("10"),
                   since=END - dt.timedelta(days=30), specific=STOCK_SPECIFIC)
    assert [day for day, _ in fired] == [END, END + dt.timedelta(days=1)]
    assert all(move.kind == STOCK_SPECIFIC for _, move in fired)


# --- rules -----------------------------------------------------------------

MOVES_BLOCK = """
moves:
  benchmark: XSPY
  lookback_days: 365
  horizons_days: [1, 7, 30]
  z_threshold: 3
  min_move_pct: 20
"""


def _rules_file(tmp_path, extra):
    from tests.conftest import rules_without_holdings
    import yaml
    raw = yaml.safe_load(rules_without_holdings())
    raw.pop("moves", None)
    path = tmp_path / "rules.yml"
    path.write_text(yaml.safe_dump(raw, sort_keys=False) + extra)
    return path


def test_the_top_level_moves_block_is_parsed_and_marked_as_chosen(tmp_path):
    from portfolio_ledger.rules import load_rules
    rules = load_rules(_rules_file(tmp_path, MOVES_BLOCK))
    assert rules.moves == RULES and rules.moves_declared


def test_a_null_moves_block_is_a_choice(tmp_path):
    from portfolio_ledger.rules import load_rules
    rules = load_rules(_rules_file(tmp_path, "moves: null\n"))
    assert rules.moves is None and rules.moves_declared


def test_an_absent_moves_block_is_no_choice(tmp_path):
    from portfolio_ledger.rules import load_rules
    rules = load_rules(_rules_file(tmp_path, ""))
    assert rules.moves is None and not rules.moves_declared


def test_a_moves_block_missing_a_threshold_fails_loudly(tmp_path):
    from portfolio_ledger.rules import load_rules
    with pytest.raises(KeyError):
        load_rules(_rules_file(tmp_path, MOVES_BLOCK.replace("  z_threshold: 3\n", "")))


# --- ledger ----------------------------------------------------------------

LEDGER = """---
ticker: NYSE:XJMP
currency: USD
theme: t
conviction: 5
stale_after: "2027-06-01"
{extra}---
## Thesis
Fixture.
"""


def test_a_ledger_may_name_its_own_benchmark_and_accept_a_move(tmp_path):
    from portfolio_ledger.ledger import load_ledger
    (tmp_path / "XJMP.md").write_text(LEDGER.format(
        extra="benchmark: XSMH\naccepted:\n  move: 2026-12-31\n"))
    found = load_ledger(tmp_path)[TICKER]
    assert found.benchmark == "XSMH"
    assert found.accepted_until("move", END) == dt.date(2026, 12, 31)


def test_a_blank_benchmark_is_refused(tmp_path):
    from portfolio_ledger.ledger import LedgerError, load_ledger
    (tmp_path / "XJMP.md").write_text(LEDGER.format(extra='benchmark: ""\n'))
    with pytest.raises(LedgerError, match="benchmark"):
        load_ledger(tmp_path)


# --- scan ------------------------------------------------------------------

def scan(final_moves=(), previous=None, today=END, moves=RULES, ledger_entry=None,
         histories=None, quoted=True):
    snap = snapshot([position(TICKER, "10", "20", "20")])
    pr = prices(**{SYMBOL: "30"}) if quoted else prices()
    rules = replace(SCAN_RULES, moves=moves, moves_declared=True)
    if histories is None:
        histories = {TICKER: weekdays(list(final_moves), end=today),
                     "XSPY": index(end=today), "XSMH": index(end=today)}
    return evaluate(snap, pr, {TICKER: ledger_entry or entry(TICKER)}, {}, rules, today,
                    previous_state=previous, histories=histories)


def moves_fired(result):
    return [t for t in result.triggers if t.kind == MOVE]


def row(result):
    return next(r for r in result.evidence if r["ticker"] == TICKER)


def as_previous(result):
    return {"evidence": result.evidence,
            "triggers": [{"ticker": t.ticker, "kind": t.kind} for t in result.triggers]}


def test_an_unusual_move_on_a_ledgered_equity_fires():
    fired = moves_fired(scan([0.40]))
    assert len(fired) == 1
    detail = fired[0].detail
    assert detail["kind"] == STOCK_SPECIFIC and detail["direction"] == "up"
    assert detail["benchmark"] == "XSPY" and detail["ticker"] == TICKER
    # Generic wording: no slash command, no book or tool named.
    assert not re.search(r"(^|\s)/[a-z]", fired[0].message)
    assert "stock-specific" in fired[0].message


def test_a_calm_day_fires_nothing_but_records_every_horizon():
    result = scan()
    assert not moves_fired(result)
    assert [h["days"] for h in row(result)["moves"]] == [1, 7, 30]


def test_null_moves_rules_watch_no_equity():
    result = scan([0.40], moves=None)
    assert not moves_fired(result) and "moves" not in row(result)


def test_the_ledgers_benchmark_replaces_the_rules_default():
    own = replace(entry(TICKER), benchmark="XSMH")
    fired = moves_fired(scan([0.40], ledger_entry=own))
    assert fired[0].detail["benchmark"] == "XSMH"
    assert "against XSMH" in fired[0].message


def test_the_same_run_is_quiet_the_next_session():
    first = scan([0.40])
    second = scan([0.40, 0.0], previous=as_previous(first),
                  today=END + dt.timedelta(days=1))
    assert not moves_fired(second)
    assert row(second)["move_suppressed"] is True


def test_an_accepted_move_is_silent_and_leaves_the_latch_alone():
    held = replace(entry(TICKER), accepted={"move": END})
    result = scan([0.40], ledger_entry=held)
    assert not moves_fired(result)
    assert row(result)["move_accepted_until"] == END.isoformat()
    assert "move_last" not in row(result)


def test_an_acceptance_lapses_the_day_after_its_date():
    held = replace(entry(TICKER), accepted={"move": END})
    nxt = END + dt.timedelta(days=1)
    result = scan([0.40, 0.05], ledger_entry=held, today=nxt)
    assert moves_fired(result)


def test_an_unpriced_day_keeps_the_move_latch():
    first = scan([0.40])
    unpriced = scan([0.40, 0.0], previous=as_previous(first), quoted=False,
                    today=END + dt.timedelta(days=1))
    assert row(unpriced)["move_last"] == row(first)["move_last"]


def test_missing_history_is_a_gap_not_a_quiet_day():
    result = scan(histories={})
    assert f"{TICKER} price history" in result.gaps
    assert row(result)["moves"] is None


# --- end to end ------------------------------------------------------------

def _equity_root(tmp_path, moves_block):
    from tests.test_run_scan import make_root, portfolio_dir
    import yaml
    root = make_root(tmp_path)
    pdir = portfolio_dir(root)
    rules_path = pdir / "config" / "rules.yml"
    raw = yaml.safe_load(rules_path.read_text())
    raw.pop("moves", None)
    rules_path.write_text(yaml.safe_dump(raw, sort_keys=False) + moves_block)
    return root, pdir


def _run(monkeypatch, root, fake_closes):
    from portfolio_ledger import run_scan
    from tests.test_run_scan import FIXTURES, _coin_prices
    monkeypatch.setattr(run_scan, "fetch_prices", _coin_prices)
    monkeypatch.setattr(run_scan, "fetch_high_since", lambda symbol, since, sources: None)
    monkeypatch.setattr(run_scan, "fetch_closes", fake_closes)
    return run_scan.main(
        ["--portfolio", "test",
         "--flex-xml", str(FIXTURES / "flex_sample_balanced.xml"), "--no-email"],
        root=root,
    )


def test_ledgered_equities_without_a_moves_choice_stop_the_scan(monkeypatch, tmp_path,
                                                                capsys):
    root, _ = _equity_root(tmp_path, "")
    assert _run(monkeypatch, root, lambda *a: None) == 2
    assert "'moves:'" in capsys.readouterr().err


def test_an_equity_move_alerts_and_is_logged(monkeypatch, tmp_path):
    root, pdir = _equity_root(tmp_path, MOVES_BLOCK)
    # The last session on or before today: a weekend run judges Friday's close.
    last = dt.date.today()
    while last.weekday() > 4:
        last -= dt.timedelta(days=1)
    requested = []

    def fake_closes(symbol, days, sources):
        requested.append(symbol)
        return weekdays([0.40], end=last) if symbol == "XMEM" else index(end=last)

    assert _run(monkeypatch, root, fake_closes) == 1
    # The ledgered equity and the benchmark; the unledgered one is not fetched.
    assert sorted(requested) == ["XMEM", "XSPY"]
    logged = [json.loads(line) for line in
              (pdir / "state" / "moves.jsonl").read_text().splitlines()]
    assert [entry["ticker"] for entry in logged] == ["NASDAQ:XMEM"]
    assert logged[0]["kind"] == STOCK_SPECIFIC


def test_the_replay_cli_replays_a_ledgered_equity(tmp_path, capsys):
    from portfolio_ledger.moves import main
    root, _ = _equity_root(tmp_path, MOVES_BLOCK)
    table = {
        "XMEM": {"closes": {d.isoformat(): str(c) for d, c in weekdays([0.40]).items()}},
        "XSPY": {"closes": {d.isoformat(): str(c) for d, c in index().items()}},
    }
    prices_path = tmp_path / "prices.json"
    prices_path.write_text(json.dumps(table))
    code = main(["--portfolio", "test", "--ticker", "NASDAQ:XMEM", "--days", "30",
                 "--root", str(root), "--prices-json", str(prices_path)])
    assert code == 0
    out = capsys.readouterr().out
    assert out.startswith(END.isoformat()) and STOCK_SPECIFIC in out


def test_the_replay_cli_with_null_moves_says_so(tmp_path, capsys):
    from portfolio_ledger.moves import main
    root, _ = _equity_root(tmp_path, "moves: null\n")
    assert main(["--portfolio", "test", "--ticker", "NASDAQ:XMEM",
                 "--root", str(root)]) == 2
    assert "sets no moves" in capsys.readouterr().out


# --- price feed ------------------------------------------------------------

def test_a_listing_east_of_utc_is_dated_in_its_own_time():
    from portfolio_ledger.pricefeed import YahooSource, fetch_closes
    # An ASX-style session opening 23:00 UTC on Sunday is Monday's bar.
    sunday_2300 = int(dt.datetime(2026, 12, 13, 23, tzinfo=dt.timezone.utc).timestamp())
    payload = {"chart": {"result": [{
        "meta": {"currency": "AUD", "gmtoffset": 39600},
        "timestamp": [sunday_2300],
        "indicators": {"quote": [{"close": [1.25]}]},
    }]}}
    closes = fetch_closes("XDRN.AX", 10, [YahooSource(fetch_json=lambda url: payload)])
    assert closes == {dt.date(2026, 12, 14): D("1.25")}
