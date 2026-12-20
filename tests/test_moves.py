import datetime as dt
import re
from decimal import Decimal

import pytest

from portfolio_ledger.moves import COIN_SPECIFIC, WITH_MARKET, MoveRules, measure, strongest

D = Decimal
END = dt.date(2026, 6, 30)
RULES = MoveRules(benchmark="XBM-USD", lookback_days=90, horizons_days=(1, 3, 7),
                  z_threshold=D("3"), min_move_pct=D("15"))


def series(final_moves: list[float], days=120, wobble=0.02) -> dict[dt.date, Decimal]:
    """A calm zig-zag of +/-`wobble` a day, then `final_moves` on the last days."""
    closes, price = {}, D(100)
    start = END - dt.timedelta(days=days - 1)
    for i in range(days - len(final_moves)):
        price *= D(1 + (wobble if i % 2 else -wobble))
        closes[start + dt.timedelta(days=i)] = price
    for j, move in enumerate(final_moves):
        price *= D(1 + move)
        closes[start + dt.timedelta(days=days - len(final_moves) + j)] = price
    return closes


def bench(final_moves=(), days=120):
    """A benchmark that does not zig-zag in lockstep with the coin, so the
    coin's excess over it has a history with some spread to it."""
    return series(list(final_moves), days=days, wobble=0.01)


def test_a_calm_day_measures_but_does_not_fire():
    horizons = measure(series([]), bench(), RULES)
    assert [h.days for h in horizons] == [1, 3, 7]
    assert strongest(horizons, RULES) is None


def test_a_coin_only_jump_is_coin_specific():
    move = strongest(measure(series([0.30]), bench(), RULES), RULES)
    assert move.kind == COIN_SPECIFIC
    assert move.direction == "up"
    assert move.value_pct == move.horizon.excess_pct


def test_a_jump_the_benchmark_shares_is_with_the_market():
    # Both up 30%: nothing coin-specific, but still out of the ordinary.
    move = strongest(measure(series([0.30]), series([0.30]), RULES), RULES)
    assert move.kind == WITH_MARKET
    assert move.value_pct == move.horizon.move_pct


def test_a_drop_is_direction_down():
    move = strongest(measure(series([-0.30]), bench(), RULES), RULES)
    assert move.direction == "down"


def test_a_steady_run_is_caught_on_a_longer_horizon():
    # Six +5% days: no single day is unusual, the week is.
    move = strongest(measure(series([0.05] * 6, wobble=0.04), bench(), RULES), RULES)
    assert move is not None and move.horizon.days in (3, 7)


def test_an_unusual_but_small_move_does_not_fire():
    # Very calm history makes +8% a huge z-score, but it is under the 15% floor.
    move = strongest(measure(series([0.08], wobble=0.002), series([], wobble=0.002),
                             RULES), RULES)
    assert move is None


def test_too_little_history_gives_no_z_score():
    horizons = measure(series([0.30], days=20), series([], days=20), RULES)
    assert all(h.z_raw is None and h.z_excess is None for h in horizons)
    assert strongest(horizons, RULES) is None


def test_a_missing_benchmark_day_skips_that_horizon():
    bench = series([])
    del bench[END]
    assert measure(series([0.30]), bench, RULES) == []


@pytest.mark.parametrize("field", ["move_pct", "benchmark_pct", "excess_pct"])
def test_horizon_figures_are_decimal(field):
    horizon = measure(series([0.30]), series([]), RULES)[0]
    assert isinstance(getattr(horizon, field), Decimal)


# --- rules -----------------------------------------------------------------

MOVES_YML = """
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


def test_the_moves_block_is_parsed_and_marked_as_chosen(tmp_path):
    from portfolio_ledger.rules import load_rules
    from tests.conftest import rules_without_holdings
    path = tmp_path / "rules.yml"
    path.write_text(rules_without_holdings() + MOVES_YML)
    holdings = load_rules(path).holdings
    assert holdings.moves == RULES
    assert holdings.moves_declared


def test_a_null_moves_block_is_a_choice(tmp_path):
    from portfolio_ledger.rules import load_rules
    from tests.conftest import rules_without_holdings
    path = tmp_path / "rules.yml"
    path.write_text(rules_without_holdings() + MOVES_YML.split("  moves:")[0]
                    + "  moves: null\n")
    holdings = load_rules(path).holdings
    assert holdings.moves is None and holdings.moves_declared


def test_a_moves_block_missing_a_threshold_fails_loudly(tmp_path):
    from portfolio_ledger.rules import load_rules
    from tests.conftest import rules_without_holdings
    path = tmp_path / "rules.yml"
    path.write_text(rules_without_holdings() + MOVES_YML.replace("    min_move_pct: 15\n", ""))
    with pytest.raises(KeyError):
        load_rules(path)


# --- scan ------------------------------------------------------------------

from dataclasses import replace  # noqa: E402

from portfolio_ledger.holdings import ValuedBook, ValuedHolding  # noqa: E402
from portfolio_ledger.rules import HoldingsRules  # noqa: E402
from portfolio_ledger.scan import MOVE, evaluate  # noqa: E402
from tests.test_scan import RULES as SCAN_RULES, entry, equity_book  # noqa: E402

COIN = "CRYPTO:XQT"


def coin_book(price="1") -> ValuedBook:
    return ValuedBook(as_of=END, holdings=[ValuedHolding(
        ticker=COIN, quantity=D(1000), currency="USD", theme="Crypto",
        price=D(price), fx_rate_to_base=D(1), source="fake")])


def scan_rules(moves=RULES):
    return replace(SCAN_RULES, holdings=HoldingsRules(
        stale_after_days=30, max_weight_pct=None, moves=moves, moves_declared=True))


def scan(final_moves, ledgered=True, previous=None, today=END, moves=RULES):
    snap, pr, ledger = equity_book()
    if ledgered:
        ledger = {**ledger, COIN: entry(COIN)}
    histories = {COIN: series(final_moves), "XBM-USD": bench()}
    return evaluate(snap, pr, ledger, {}, scan_rules(moves), today,
                    previous_state=previous, declared=coin_book(), histories=histories)


def moves_fired(result):
    return [t for t in result.triggers if t.kind == MOVE]


def coin_row(result):
    return next(row for row in result.evidence if row["ticker"] == COIN)


def as_previous(result):
    return {"evidence": result.evidence,
            "triggers": [{"ticker": t.ticker, "kind": t.kind} for t in result.triggers]}


def test_an_unusual_move_on_a_ledgered_coin_fires():
    fired = moves_fired(scan([0.30]))
    assert len(fired) == 1
    detail = fired[0].detail
    assert detail["kind"] == COIN_SPECIFIC and detail["direction"] == "up"
    assert detail["date"] == END.isoformat()
    assert not re.search(r"(^|\s)/[a-z]", fired[0].message)  # the alert names no slash command


def test_an_unledgered_coin_is_not_watched():
    """Unledgered coins have no ledger and must stay quiet: a ledger is the opt-in."""
    result = scan([0.30], ledgered=False)
    assert not moves_fired(result)
    assert "moves" not in coin_row(result)


def test_a_null_moves_block_watches_nothing():
    assert not moves_fired(scan([0.30], moves=None))


def test_every_horizon_is_on_the_evidence_row_on_a_quiet_day():
    row = coin_row(scan([]))
    assert [h["days"] for h in row["moves"]] == [1, 3, 7]


def test_the_same_run_does_not_fire_again_the_next_day():
    first = scan([0.30])
    second = scan([0.30, 0.0], previous=as_previous(first),
                  today=END + dt.timedelta(days=1))
    assert not moves_fired(second)
    assert coin_row(second)["move_suppressed"] is True


def test_a_reversal_fires_even_inside_the_cooldown():
    first = scan([0.30])
    second = scan([0.30, -0.40], previous=as_previous(first),
                  today=END + dt.timedelta(days=1))
    assert moves_fired(second)[0].detail["direction"] == "down"


def test_the_latch_survives_a_quiet_day():
    first = scan([0.30])
    quiet = scan([], previous=as_previous(first), today=END + dt.timedelta(days=1))
    assert coin_row(quiet)["move_last"] == coin_row(first)["move_last"]


def test_missing_history_is_a_gap_not_a_quiet_day():
    snap, pr, ledger = equity_book()
    result = evaluate(snap, pr, {**ledger, COIN: entry(COIN)}, {}, scan_rules(), END,
                      declared=coin_book(), histories={})
    assert result.gaps
    assert coin_row(result)["moves"] is None


# --- replay ----------------------------------------------------------------

def test_replay_fires_once_per_run_on_weekdays():
    from portfolio_ledger.moves import replay
    # END (2026-06-30) is a Tuesday: the jump is visible Tue..the following Tue.
    fired = replay(series([0.30]), bench(), RULES, D("10"))
    assert [day for day, _ in fired] == [END]
    assert all(day.weekday() < 5 for day, _ in fired)


def _replay_root(tmp_path, moves=True):
    from tests.test_run_scan import HOLDINGS_COIN, MOVES_RULES, make_root, portfolio_dir
    root = make_root(tmp_path)
    pdir = portfolio_dir(root)
    (pdir / "holdings.yml").write_text(HOLDINGS_COIN.format(as_of="2026-06-30"))
    rules_path = pdir / "config" / "rules.yml"
    rules_path.write_text(rules_path.read_text() + (
        MOVES_RULES if moves else "\nholdings:\n  stale_after_days: 30\n  max_weight_pct: null\n"))
    return root


def _prices_file(tmp_path):
    import json
    table = {
        "XQT-USD": {"closes": {d.isoformat(): str(c) for d, c in series([0.30]).items()}},
        "XBM-USD": {"closes": {d.isoformat(): str(c) for d, c in bench().items()}},
    }
    path = tmp_path / "prices.json"
    path.write_text(json.dumps(table))
    return path


def test_the_replay_cli_reads_the_public_layout(tmp_path, capsys):
    from portfolio_ledger.moves import main
    root = _replay_root(tmp_path)
    code = main(["--portfolio", "test", "--ticker", COIN, "--days", "30",
                 "--root", str(root), "--prices-json", str(_prices_file(tmp_path))])
    assert code == 0
    out = capsys.readouterr().out
    assert out.startswith(END.isoformat()) and "coin-specific" in out


def test_the_replay_cli_without_a_moves_block_says_so(tmp_path, capsys):
    from portfolio_ledger.moves import main
    root = _replay_root(tmp_path, moves=False)
    code = main(["--portfolio", "test", "--ticker", COIN, "--root", str(root)])
    assert code == 2
    assert "holdings.moves" in capsys.readouterr().out


def test_the_replay_cli_rejects_an_unknown_portfolio(tmp_path, capsys):
    from portfolio_ledger.moves import main
    assert main(["--portfolio", "nope", "--ticker", COIN, "--root", str(tmp_path)]) == 2


def test_an_accepted_move_on_a_coin_is_silent():
    snap, pr, ledger = equity_book()
    held = replace(entry(COIN), accepted={"move": END})
    result = evaluate(snap, pr, {**ledger, COIN: held}, {}, scan_rules(), END,
                      declared=coin_book(),
                      histories={COIN: series([0.30]), "XBM-USD": bench()})
    assert not moves_fired(result)
    assert coin_row(result)["move_accepted_until"] == END.isoformat()
