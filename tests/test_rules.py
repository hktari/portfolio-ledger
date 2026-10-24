from decimal import Decimal
from pathlib import Path
import pytest
from portfolio_ledger.rules import load_rules
from tests.conftest import SAMPLE_RULES, rules_without_holdings


def test_loads_the_sample_config():
    r = load_rules(SAMPLE_RULES)
    assert r.sizing.target_count == 10
    assert r.sizing.floor_mult == Decimal("0.5")
    assert r.sizing.cap_mult == Decimal("2.0")
    assert r.triggers.risk_limit_pct == Decimal("-25")
    assert r.triggers.trailing_pct == Decimal("-25")
    # Deliberately absent: a price target is a decision to sell, and the scan
    # only ever raises reviews.
    assert r.triggers.profit_target is None
    assert r.notify.to == "you@example.com"


def test_notify_addresses_can_come_from_the_environment(monkeypatch):
    monkeypatch.setenv("NOTIFY_TO", "someone@example.org")
    monkeypatch.setenv("NOTIFY_FROM", "scanner@example.org")
    r = load_rules(SAMPLE_RULES)
    assert r.notify.to == "someone@example.org"
    assert r.notify.sender == "scanner@example.org"


def test_a_missing_notify_block_leaves_the_addresses_unset(tmp_path):
    """No address is ever guessed; delivery fails loudly instead."""
    import yaml
    raw = yaml.safe_load(rules_without_holdings())
    raw.pop("notify")
    path = tmp_path / "rules.yml"
    path.write_text(yaml.safe_dump(raw))
    r = load_rules(path)
    assert r.notify.to is None and r.notify.sender is None


def test_numeric_fields_are_decimal_not_float():
    r = load_rules(SAMPLE_RULES)
    assert isinstance(r.sizing.floor_mult, Decimal)
    assert isinstance(r.harvest.withdrawal_rate, Decimal)
    # 0.04 via float would be 0.04000000000000000083...
    assert r.harvest.withdrawal_rate == Decimal("0.04")


def test_holdings_block_is_parsed(tmp_path):
    path = tmp_path / "rules.yml"
    path.write_text(rules_without_holdings() + """
holdings:
  stale_after_days: 30
  max_weight_pct: 30
""")
    rules = load_rules(path)
    assert rules.holdings.stale_after_days == 30
    assert rules.holdings.max_weight_pct == Decimal("30")
    assert isinstance(rules.holdings.max_weight_pct, Decimal)


def test_a_null_max_weight_disables_the_check(tmp_path):
    path = tmp_path / "rules.yml"
    path.write_text(rules_without_holdings() + """
holdings:
  stale_after_days: 30
  max_weight_pct: null
""")
    assert load_rules(path).holdings.max_weight_pct is None


def test_no_holdings_block_means_none(tmp_path):
    """A portfolio holding only equities needs no holdings block, and must
    behave exactly as it did before the block existed."""
    path = tmp_path / "rules.yml"
    path.write_text(rules_without_holdings())
    assert load_rules(path).holdings is None


def test_a_holdings_block_without_stale_after_days_fails_loudly(tmp_path):
    """No default. the design rule is that no threshold is hardcoded in a
    module, and a default in rules.py would be exactly that."""
    path = tmp_path / "rules.yml"
    path.write_text(rules_without_holdings() + """
holdings:
  max_weight_pct: 30
""")
    with pytest.raises(KeyError):
        load_rules(path)


def test_a_holdings_block_without_max_weight_pct_fails_loudly(tmp_path):
    """An omitted key must be loud, exactly like stale_after_days above.
    `.get()` would silently turn the sleeve-weight check off - a threshold
    decided in a module, which the design forbids. Disabling it on purpose
    takes a deliberate `max_weight_pct: null`, not an absent key."""
    path = tmp_path / "rules.yml"
    path.write_text(rules_without_holdings() + """
holdings:
  stale_after_days: 30
""")
    with pytest.raises(KeyError):
        load_rules(path)
