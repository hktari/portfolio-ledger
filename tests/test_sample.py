"""The shipped sample portfolio must run end to end, offline."""
import datetime as dt
import json
import shutil
from decimal import Decimal
from pathlib import Path

from portfolio_ledger import run_scan
from portfolio_ledger.ledger import load_ledger
from portfolio_ledger.pricefeed import StaticSource
from portfolio_ledger.scan import (
    CONCENTRATION, RISK_LIMIT, STALENESS, SUB_SCALE, TAKE_PROFIT, TRIPWIRE,
)

SAMPLE = Path(__file__).resolve().parent.parent / "portfolios" / "sample"


def test_static_source_prices_and_highs():
    src = StaticSource({"XMEM": {"price": "250.00", "currency": "USD", "high_since": "262"}})
    quote = src.get_latest("XMEM")
    assert quote.price == Decimal("250.00") and quote.currency == "USD"
    assert quote.source == "static"
    assert src.get_high_since("XMEM", dt.date(2026, 1, 1)) == Decimal("262")


def test_static_source_treats_an_unknown_symbol_as_a_gap():
    src = StaticSource({})
    assert src.get_latest("NOPE") is None
    assert src.get_high_since("NOPE", dt.date(2026, 1, 1)) is None


def test_every_sample_ledger_parses():
    assert len(load_ledger(SAMPLE / "ledger")) == 12


def test_the_sample_runs_offline_and_fires_all_five_tripwires(tmp_path, capsys):
    # Copy, so the run writes its state into tmp_path and not the checkout.
    root = tmp_path
    shutil.copytree(SAMPLE, root / "portfolios" / "sample",
                    ignore=shutil.ignore_patterns("last_scan.json", "peaks.json",
                                                  "peak_anchors.json", "*-daily-alert.md"))
    pdir = root / "portfolios" / "sample"
    code = run_scan.main(
        ["--portfolio", "sample",
         "--flex-xml", str(pdir / "sample-flex.xml"),
         "--prices-json", str(pdir / "sample-prices.json"),
         "--no-email"],
        root=root,
    )
    assert code == 1
    state = json.loads((pdir / "state" / "last_scan.json").read_text())
    assert state["gaps"] == []
    assert len(state["evidence"]) == 12
    fired = {(t["ticker"], t["kind"]) for t in state["triggers"]}
    assert ("NASDAQ:XCHP", TRIPWIRE) in fired          # stop breached
    assert ("ASX:XDRN", TRIPWIRE) in fired             # trailing drop from peak
    assert ("NASDAQ:XBOT", RISK_LIMIT) in fired        # -30% on cost
    assert ("NYSE:XGRD", CONCENTRATION) in fired       # over cap
    assert ("NYSE:XTNY", SUB_SCALE) in fired           # under floor
    assert ("NASDAQ:XLAB", STALENESS) in fired         # stale thesis
    # The quiet positions are quiet, and their evidence says why.
    quiet = {"NASDAQ:XMEM", "NYSE:XORB", "NASDAQ:XGNM", "IBIS2:XWND",
             "NYSE:XURN", "NASDAQ:XPMT"}
    assert not quiet & {ticker for ticker, _ in fired}
    row = next(r for r in state["evidence"] if r["ticker"] == "NASDAQ:XMEM")
    assert row["status"] == "ok" and row["band"] == "normal"


def test_sample_target_fires_take_profit(tmp_path):
    """XGRD trades at 220 against a ledger target of 200: level-triggered."""
    root = tmp_path
    shutil.copytree(SAMPLE, root / "portfolios" / "sample",
                    ignore=shutil.ignore_patterns("last_scan.json", "peaks.json",
                                                  "peak_anchors.json", "*-daily-alert.md"))
    pdir = root / "portfolios" / "sample"
    run_scan.main(
        ["--portfolio", "sample",
         "--flex-xml", str(pdir / "sample-flex.xml"),
         "--prices-json", str(pdir / "sample-prices.json"),
         "--no-email"],
        root=root,
    )
    state = json.loads((pdir / "state" / "last_scan.json").read_text())
    fired = {(t["ticker"], t["kind"]) for t in state["triggers"]}
    assert ("NYSE:XGRD", TAKE_PROFIT) in fired
    assert not any(kind == TAKE_PROFIT and ticker != "NYSE:XGRD" for ticker, kind in fired)
