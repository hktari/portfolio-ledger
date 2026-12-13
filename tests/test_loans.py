"""Loans secured on declared holdings - a borrow against two declared coins.

A loan is a fact outside IBKR exactly like the coins it is secured on, so it
lives in the same hand-kept holdings.yml, under the same `as_of`. NAV is the
book net of it; the collateral's health factor is recomputed every run from
live prices, because the loan is only as safe as the coins under it are today.
"""
import datetime as dt
from dataclasses import replace
from decimal import Decimal

import pytest

from portfolio_ledger.holdings import (
    Collateral, DeclaredLoan, HoldingsError, ValuedBook, ValuedHolding, ValuedLoan,
    load_holdings, value_book,
)
from portfolio_ledger.pricefeed import Quote
from portfolio_ledger.rules import HoldingsRules, load_rules
from portfolio_ledger.scan import HEALTH_FACTOR, evaluate
from tests.conftest import rules_without_holdings
from tests.test_scan import RULES, TODAY, equity_book

BOOK = """\
as_of: 2026-10-29
positions:
  - ticker: CRYPTO:XCN
    quantity: "2"
    quote_symbol: XCN-USD
    currency: USD
    theme: Crypto
  - ticker: CRYPTO:XEN
    quantity: "30"
    quote_symbol: XEN-USD
    currency: USD
    theme: Crypto L1
loans:
  - id: example-loan
    lender: Example Lending Protocol
    currency: USD
    debt: "5000"
    collateral:
      - {ticker: CRYPTO:XCN, liquidation_threshold_pct: "70"}
      - {ticker: CRYPTO:XEN, quantity: "25", liquidation_threshold_pct: "80"}
"""

RATES = {"USD": Decimal("0.9"), "EUR": Decimal(1)}
QUOTES = {
    "XCN-USD": Quote("XCN-USD", Decimal("5000"), "USD", "fake"),
    "XEN-USD": Quote("XEN-USD", Decimal("100"), "USD", "fake"),
}


def write(tmp_path, body=BOOK):
    path = tmp_path / "holdings.yml"
    path.write_text(body)
    return path


def with_loan(body: str) -> str:
    """BOOK with its loans block replaced by `body`."""
    return BOOK.split("loans:")[0] + body


# --- loader ----------------------------------------------------------------

def test_a_book_without_loans_has_none(tmp_path):
    """Every existing holdings.yml has no loans block and must load unchanged."""
    book = load_holdings(write(tmp_path, BOOK.split("loans:")[0]))
    assert book.loans == ()


def test_parses_a_loan_and_its_collateral(tmp_path):
    book = load_holdings(write(tmp_path))
    assert book.loans == (DeclaredLoan(
        id="example-loan", lender="Example Lending Protocol", currency="USD",
        debt=Decimal("5000"),
        collateral=(
            Collateral("CRYPTO:XCN", None, Decimal("70")),
            Collateral("CRYPTO:XEN", Decimal("25"), Decimal("80")),
        ),
    ),)


def test_collateral_must_be_a_declared_position(tmp_path):
    """A loan secured on a coin the book does not hold has no price to value
    the collateral at - the health factor would silently ignore it."""
    body = with_loan("""loans:
  - id: x
    lender: L
    currency: USD
    debt: "1"
    collateral:
      - {ticker: CRYPTO:XZZ, liquidation_threshold_pct: "70"}
""")
    with pytest.raises(HoldingsError, match="CRYPTO:XZZ"):
        load_holdings(write(tmp_path, body))


def test_pledged_quantity_cannot_exceed_the_holding(tmp_path):
    body = BOOK.replace('quantity: "25"', 'quantity: "31"')
    with pytest.raises(HoldingsError, match="more than"):
        load_holdings(write(tmp_path, body))


@pytest.mark.parametrize("bad", ['"0"', '"101"', '"-5"'])
def test_liquidation_threshold_must_be_a_percentage(tmp_path, bad):
    body = BOOK.replace('liquidation_threshold_pct: "70"',
                        f"liquidation_threshold_pct: {bad}")
    with pytest.raises(HoldingsError, match="liquidation_threshold_pct"):
        load_holdings(write(tmp_path, body))


COLLATERAL_BLOCK = BOOK[BOOK.index("    collateral:"):]
WITHOUT = {
    "id": ("  - id: example-loan\n    lender:", "  - lender:"),
    "lender": ("    lender: Example Lending Protocol\n", ""),
    "currency": ("    currency: USD\n    debt", "    debt"),
    "debt": ('    debt: "5000"\n', ""),
    "collateral": (COLLATERAL_BLOCK, ""),
}


@pytest.mark.parametrize("field", list(WITHOUT))
def test_a_missing_loan_field_fails_loudly(tmp_path, field):
    old, new = WITHOUT[field]
    assert old in BOOK
    with pytest.raises(HoldingsError, match=field):
        load_holdings(write(tmp_path, BOOK.replace(old, new)))


def test_a_non_positive_debt_fails_loudly(tmp_path):
    """A repaid loan is deleted from the file, not left at zero - 'no debt'
    keeps exactly one representation, as an empty positions list does."""
    with pytest.raises(HoldingsError, match="debt"):
        load_holdings(write(tmp_path, BOOK.replace('debt: "5000"', 'debt: "0"')))


def test_duplicate_loan_ids_fail_loudly(tmp_path):
    loan = BOOK.split("loans:\n")[1]
    with pytest.raises(HoldingsError, match="twice"):
        load_holdings(write(tmp_path, BOOK + loan))


# --- valuation -------------------------------------------------------------

def test_health_factor_is_threshold_weighted_collateral_over_debt(tmp_path):
    """The standard definition. Only the 25 XEN pledged count, not all 30 held."""
    valued, gaps = value_book(load_holdings(write(tmp_path)), QUOTES, RATES)
    assert gaps == []
    loan = valued.loans[0]
    # (2 * 5000 * 0.70 + 25 * 100 * 0.80) / 5000 = (7000 + 2000) / 5000
    assert loan.health_factor == Decimal("1.8")
    assert loan.debt_base == Decimal("4500.0")


def test_health_factor_does_not_move_with_fx(tmp_path):
    """Collateral and debt are both USD; converting both to EUR must cancel."""
    book = load_holdings(write(tmp_path))
    a, _ = value_book(book, QUOTES, {"USD": Decimal("0.8")})
    b, _ = value_book(book, QUOTES, {"USD": Decimal("0.95")})
    assert a.loans[0].health_factor == b.loans[0].health_factor


def test_liquidation_drop_is_how_far_collateral_can_fall_together(tmp_path):
    """At HF 1.8 every pledged coin can lose 1 - 1/1.8 of its price."""
    valued, _ = value_book(load_holdings(write(tmp_path)), QUOTES, RATES)
    drop = valued.loans[0].liquidation_drop_pct
    assert drop.quantize(Decimal("0.01")) == Decimal("44.44")


def test_unpriced_collateral_leaves_the_health_factor_unknown(tmp_path):
    """The debt is still known and still subtracted; the health factor is
    unknown, never computed from part of the collateral - that would read
    worse than reality, or, with the debt missing, better."""
    quotes = {"XCN-USD": QUOTES["XCN-USD"]}
    valued, gaps = value_book(load_holdings(write(tmp_path)), quotes, RATES)
    assert gaps == ["XEN-USD"]
    loan = valued.loans[0]
    assert loan.health_factor is None
    assert loan.liquidation_drop_pct is None
    assert loan.debt_base == Decimal("4500.0")


def test_valued_book_debt_total(tmp_path):
    valued, _ = value_book(load_holdings(write(tmp_path)), QUOTES, RATES)
    assert valued.debt_base == Decimal("4500.0")
    assert ValuedBook(as_of=TODAY, holdings=[]).debt_base == Decimal(0)


# --- rules -----------------------------------------------------------------

def test_min_health_factor_is_parsed_and_marked_as_chosen(tmp_path):
    path = tmp_path / "rules.yml"
    path.write_text(rules_without_holdings() + """
holdings:
  stale_after_days: 30
  max_weight_pct: null
  min_health_factor: 2.0
""")
    rules = load_rules(path).holdings
    assert rules.min_health_factor == Decimal("2.0")
    assert rules.min_health_factor_declared


def test_an_absent_min_health_factor_is_not_a_choice(tmp_path):
    """Absent and null both mean no alert, but only null was chosen. run_scan
    refuses a book with loans whose rules made no choice."""
    path = tmp_path / "rules.yml"
    path.write_text(rules_without_holdings() + """
holdings:
  stale_after_days: 30
  max_weight_pct: null
""")
    rules = load_rules(path).holdings
    assert rules.min_health_factor is None
    assert not rules.min_health_factor_declared


def test_health_factor_step_and_critical_floor_are_parsed(tmp_path):
    path = tmp_path / "rules.yml"
    path.write_text(rules_without_holdings() + """
holdings:
  stale_after_days: 30
  max_weight_pct: null
  min_health_factor: 2.0
  health_factor_step: 0.05
  critical_health_factor: 1.3
""")
    rules = load_rules(path).holdings
    assert rules.health_factor_step == Decimal("0.05")
    assert rules.critical_health_factor == Decimal("1.3")


def test_both_are_optional(tmp_path):
    path = tmp_path / "rules.yml"
    path.write_text(rules_without_holdings() + """
holdings:
  stale_after_days: 30
  max_weight_pct: null
  min_health_factor: 2.0
""")
    rules = load_rules(path).holdings
    assert rules.health_factor_step is None and rules.critical_health_factor is None


@pytest.mark.parametrize("block, fragment", [
    ("min_health_factor: 2.0\n  critical_health_factor: 2.0\n", "below"),
    ("min_health_factor: null\n  critical_health_factor: 1.3\n", "below"),
    ("min_health_factor: 2.0\n  health_factor_step: 0\n", "positive"),
])
def test_health_factor_settings_that_cannot_work_are_refused(tmp_path, block, fragment):
    path = tmp_path / "rules.yml"
    path.write_text(rules_without_holdings()
                    + "\nholdings:\n  stale_after_days: 30\n  max_weight_pct: null\n  "
                    + block)
    with pytest.raises(ValueError, match=fragment):
        load_rules(path)


# --- scan ------------------------------------------------------------------

def loan_book(health_factor: Decimal, debt=Decimal("10000")) -> ValuedBook:
    """One coin worth 40000, one loan of `debt`, threshold 100% so the health
    factor is exactly collateral / debt and the test reads in round numbers."""
    coin = ValuedHolding(ticker="CRYPTO:XCN", quantity=Decimal(1), currency="USD",
                         theme="Crypto", price=Decimal("40000"),
                         fx_rate_to_base=Decimal(1), source="fake")
    loan = ValuedLoan(
        id="example", lender="Example Lending Protocol", currency="USD", debt=debt,
        fx_rate_to_base=Decimal(1),
        collateral=(Collateral("CRYPTO:XCN", None, Decimal("100")),),
        weighted_collateral_base=debt * health_factor,
    )
    return ValuedBook(as_of=TODAY, holdings=[coin], loans=(loan,))


def rules_hf(minimum):
    return replace(RULES, holdings=HoldingsRules(
        stale_after_days=30, max_weight_pct=None, min_health_factor=minimum,
        min_health_factor_declared=True))


def test_nav_is_net_of_the_loan_and_the_bands_do_not_move():
    snap, pr, ledger = equity_book()
    result = evaluate(snap, pr, ledger, {}, rules_hf(None), TODAY,
                      declared=loan_book(Decimal("3")))
    assert result.nav_equity == Decimal("10000")
    assert result.nav_debt == Decimal("10000")
    assert result.nav == Decimal("40000"), "10000 equity + 40000 coin - 10000 loan"


def test_crypto_weight_measures_gross_exposure():
    """Borrowing to hold a coin does not shrink the exposure to it. 40000 of a
    50000 gross book is 80%, not 40000 of the 40000 net."""
    from portfolio_ledger.scan import CRYPTO_WEIGHT
    snap, pr, ledger = equity_book()
    rules = replace(RULES, holdings=HoldingsRules(
        stale_after_days=30, max_weight_pct=Decimal("50"),
        min_health_factor=None, min_health_factor_declared=True))
    result = evaluate(snap, pr, ledger, {}, rules, TODAY,
                      declared=loan_book(Decimal("3")))
    fired = [t for t in result.triggers if t.kind == CRYPTO_WEIGHT]
    assert fired[0].detail["weight_pct"] == "80.0"


def test_health_factor_fires_below_the_floor():
    snap, pr, ledger = equity_book()
    result = evaluate(snap, pr, ledger, {}, rules_hf(Decimal("2.0")), TODAY,
                      declared=loan_book(Decimal("1.6")))
    fired = [t for t in result.triggers if t.kind == HEALTH_FACTOR]
    assert len(fired) == 1
    assert fired[0].detail["health_factor"] == "1.60"
    assert "38%" in fired[0].message, "1 - 1/1.6 = 37.5%, the room left"


def _next(result):
    return {"evidence": result.evidence, "loans": result.loans,
            "triggers": [{"ticker": t.ticker, "kind": t.kind} for t in result.triggers]}


def test_health_factor_fires_once_at_the_same_level():
    """The same loan at the same factor every night is not news."""
    snap, pr, ledger = equity_book()
    first = evaluate(snap, pr, ledger, {}, rules_hf(Decimal("2.0")), TODAY,
                     declared=loan_book(Decimal("1.6")))
    second = evaluate(snap, pr, ledger, {}, rules_hf(Decimal("2.0")), TODAY,
                      previous_state=_next(first), declared=loan_book(Decimal("1.6")))
    assert not [t for t in second.triggers if t.kind == HEALTH_FACTOR]
    assert second.loans[0]["health_factor_suppressed"] is True


def rules_hf_full(minimum=Decimal("2.0"), step=None, critical=None, rearm="0"):
    base = rules_hf(minimum)
    return replace(base,
                   triggers=replace(base.triggers, rearm_pct=Decimal(rearm)),
                   holdings=replace(base.holdings, health_factor_step=step,
                                    critical_health_factor=critical))


def hf_run(hf, rules, previous=None):
    snap, pr, ledger = equity_book()
    return evaluate(snap, pr, ledger, {}, rules, TODAY, previous_state=previous,
                    declared=loan_book(Decimal(hf)))


def hf_fired(result):
    return [t for t in result.triggers if t.kind == HEALTH_FACTOR]


def test_health_factor_refires_each_tenth_lower_by_default():
    """renotify_pct 10 is read as 0.1 of health factor when no step is set."""
    rules = rules_hf_full()
    first = hf_run("1.60", rules)
    assert first.loans[0]["health_factor_fired_at"] == "1.60"
    assert not hf_fired(hf_run("1.51", rules, _next(first)))
    assert hf_fired(hf_run("1.50", rules, _next(first)))


def test_an_explicit_step_overrides_the_default():
    rules = rules_hf_full(step=Decimal("0.05"))
    first = hf_run("1.60", rules)
    assert hf_fired(hf_run("1.55", rules, _next(first)))


def test_a_quiet_night_keeps_the_level_it_last_spoke_at():
    """1.60 -> 1.55 (quiet) -> 1.50: 0.1 below 1.60, so it speaks."""
    rules = rules_hf_full()
    first = hf_run("1.60", rules)
    quiet = hf_run("1.55", rules, _next(first))
    assert quiet.loans[0]["health_factor_fired_at"] == "1.60"
    assert hf_fired(hf_run("1.50", rules, _next(quiet)))


def test_below_the_critical_floor_it_speaks_every_run():
    rules = rules_hf_full(critical=Decimal("1.3"))
    state = None
    for _ in range(3):
        result = hf_run("1.25", rules, state)
        [t] = hf_fired(result)
        assert t.message.startswith("example: CRITICAL")
        assert t.detail["critical_health_factor"] == "1.3"
        assert result.loans[0]["health_factor_critical"] is True
        state = _next(result)


def test_above_the_critical_floor_the_latch_applies_again():
    rules = rules_hf_full(critical=Decimal("1.3"))
    critical = hf_run("1.25", rules)
    recovered = hf_run("1.32", rules, _next(critical))
    assert not hf_fired(recovered), "1.32 is above 1.25, the level it last spoke at"
    assert "health_factor_critical" not in recovered.loans[0]


def test_a_shallow_recovery_over_the_floor_keeps_the_latch():
    rules = rules_hf_full(rearm="5")
    first = hf_run("1.90", rules)
    # 2.05 is over the 2.0 floor but under 2.10, the floor plus 5%.
    bobbed = hf_run("2.05", rules, _next(first))
    assert bobbed.loans[0]["health_factor_rearming"] is True
    assert not hf_fired(hf_run("1.95", rules, _next(bobbed)))


def test_a_real_recovery_clears_the_latch():
    rules = rules_hf_full(rearm="5")
    first = hf_run("1.90", rules)
    clear = hf_run("2.20", rules, _next(first))
    assert "health_factor_fired_at" not in clear.loans[0]
    assert hf_fired(hf_run("1.95", rules, _next(clear)))


def test_health_factor_is_quiet_at_or_above_the_floor():
    snap, pr, ledger = equity_book()
    for hf in (Decimal("2.0"), Decimal("2.6")):
        result = evaluate(snap, pr, ledger, {}, rules_hf(Decimal("2.0")), TODAY,
                          declared=loan_book(hf))
        assert not [t for t in result.triggers if t.kind == HEALTH_FACTOR]


def test_a_null_floor_disables_the_alert_but_still_reports_the_loan():
    snap, pr, ledger = equity_book()
    result = evaluate(snap, pr, ledger, {}, rules_hf(None), TODAY,
                      declared=loan_book(Decimal("1.1")))
    assert not [t for t in result.triggers if t.kind == HEALTH_FACTOR]
    assert result.loans == [{
        "id": "example", "lender": "Example Lending Protocol", "currency": "USD", "debt": "10000",
        "debt_base": "10000.00", "health_factor": "1.10",
        "liquidation_drop_pct": "9.1",
    }]
