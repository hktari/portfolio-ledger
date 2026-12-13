import datetime as dt
from decimal import Decimal

import pytest

from portfolio_ledger.ledger import LedgerError, Limit, parse_entry, load_ledger

VALID = """---
ticker: ASX:XDRN
currency: AUD
theme: Military Drones
conviction: 4
stop: { op: "<=", value: 1.45 }
target: null
stale_after: "2026-11-15 or next earnings"
next_catalyst: "EU counter-UAS budget vote, Q4 2026"
wiki: "[[companies/xdrn-drone-co]]"
---
## Thesis
Counter-UAS pure play; EU spend inflection expected H2-2026.

## Decisions
- 2026-09-27 - review - momentum=BROKEN
"""


def write(tmp_path, text, name="XDRN.md"):
    p = tmp_path / name
    p.write_text(text)
    return p


def test_parses_a_valid_entry(tmp_path):
    e = parse_entry(write(tmp_path, VALID))
    assert e.ticker == "ASX:XDRN"
    assert e.conviction == 4
    assert e.stop.op == "<="
    assert e.stop.value == Decimal("1.45")
    assert isinstance(e.stop.value, Decimal)
    assert e.target is None
    assert "Counter-UAS pure play" in e.thesis


def test_stale_after_parses_date_and_event(tmp_path):
    e = parse_entry(write(tmp_path, VALID))
    assert e.stale_after.date == dt.date(2026, 11, 15)
    assert "next earnings" in e.stale_after.event


def test_stale_after_keeps_events_beginning_with_o_or_r(tmp_path):
    """Regression: str.strip(' or') would turn 'reorg' into 'eorg'."""
    text = VALID.replace('"2026-11-15 or next earnings"', '"2026-11-15 or reorg"')
    e = parse_entry(write(tmp_path, text))
    assert e.stale_after.event == "reorg"


def test_stale_after_accepts_a_bare_event(tmp_path):
    text = VALID.replace('"2026-11-15 or next earnings"', '"next earnings"')
    e = parse_entry(write(tmp_path, text))
    assert e.stale_after.date is None
    assert e.stale_after.event == "next earnings"
    # An event-only staleness can never elapse on a clock.
    assert e.stale_after.is_elapsed(dt.date(2030, 1, 1)) is False


def test_stale_after_elapses_on_its_date(tmp_path):
    e = parse_entry(write(tmp_path, VALID))
    assert e.stale_after.is_elapsed(dt.date(2026, 11, 14)) is False
    assert e.stale_after.is_elapsed(dt.date(2026, 11, 15)) is True


@pytest.mark.parametrize(
    "bad,fragment",
    [
        ('stop: { op: "<", value: 1.45 }', "operator"),
        ("conviction: 0", "conviction"),
        ("conviction: 11", "conviction"),
        ('stale_after: ""', "stale_after"),
        ("ticker: ASX:XDRN\nticker2: x", "currency"),  # currency removed below
    ],
)
def test_invalid_entries_raise(tmp_path, bad, fragment):
    text = VALID
    if fragment == "operator":
        text = text.replace('stop: { op: "<=", value: 1.45 }', bad)
    elif fragment == "conviction":
        text = text.replace("conviction: 4", bad)
    elif fragment == "stale_after":
        text = text.replace('stale_after: "2026-11-15 or next earnings"', bad)
    else:
        text = text.replace("currency: AUD\n", "")
    with pytest.raises(LedgerError) as exc:
        parse_entry(write(tmp_path, text))
    assert fragment in str(exc.value).lower()


def test_missing_frontmatter_raises(tmp_path):
    with pytest.raises(LedgerError):
        parse_entry(write(tmp_path, "# just a heading\n"))


def test_ledger_never_stores_facts(tmp_path):
    """Quantity/cost/market value in a ledger file is a design violation."""
    text = VALID.replace("conviction: 4", "conviction: 4\nquantity: 250")
    with pytest.raises(LedgerError) as exc:
        parse_entry(write(tmp_path, text))
    assert "quantity" in str(exc.value).lower()


def test_load_ledger_keys_by_ticker(tmp_path):
    write(tmp_path, VALID, "XDRN.md")
    write(tmp_path, VALID.replace("ASX:XDRN", "NASDAQ:XMEM"), "XMEM.md")
    entries = load_ledger(tmp_path)
    assert set(entries) == {"ASX:XDRN", "NASDAQ:XMEM"}


def test_limit_breach_semantics():
    assert Limit("<=", Decimal("1.45")).is_breached(Decimal("1.44")) is True
    assert Limit("<=", Decimal("1.45")).is_breached(Decimal("1.45")) is True
    assert Limit("<=", Decimal("1.45")).is_breached(Decimal("1.46")) is False
    assert Limit(">=", Decimal("10")).is_breached(Decimal("11")) is True
    assert Limit(">=", Decimal("10")).is_breached(Decimal("9")) is False


def test_conviction_rejects_float(tmp_path):
    """Conviction must be an integer, not a float."""
    text = VALID.replace("conviction: 4", "conviction: 4.5")
    with pytest.raises(LedgerError) as exc:
        parse_entry(write(tmp_path, text))
    assert "conviction" in str(exc.value).lower()


def test_conviction_rejects_bool(tmp_path):
    """Conviction must be an integer, not a bool (since isinstance(True, int) is True)."""
    text = VALID.replace("conviction: 4", "conviction: true")
    with pytest.raises(LedgerError) as exc:
        parse_entry(write(tmp_path, text))
    assert "conviction" in str(exc.value).lower()


def test_stale_after_rejects_invalid_date(tmp_path):
    """stale_after must contain a valid calendar date."""
    text = VALID.replace('"2026-11-15 or next earnings"', '"2026-13-45"')
    with pytest.raises(LedgerError) as exc:
        parse_entry(write(tmp_path, text))
    assert "invalid date" in str(exc.value).lower() or "stale_after" in str(exc.value).lower()


def test_target_must_be_an_upper_level(tmp_path):
    """A '<=' target is a second stop under another name - reject it."""
    text = VALID.replace("target: null", 'target: { op: "<=", value: 5 }')
    with pytest.raises(LedgerError, match="target"):
        parse_entry(write(tmp_path, text))


def test_target_parses_as_an_upper_limit(tmp_path):
    text = VALID.replace("target: null", 'target: { op: ">=", value: 5.25 }')
    e = parse_entry(write(tmp_path, text))
    assert e.target == Limit(">=", Decimal("5.25"))


def test_split_adjusted_through_is_optional_and_parsed(tmp_path):
    assert parse_entry(write(tmp_path, VALID)).split_adjusted_through is None
    text = VALID.replace("wiki:", "split_adjusted_through: 2026-11-19\nwiki:")
    entry = parse_entry(write(tmp_path, text))
    assert entry.split_adjusted_through == dt.date(2026, 11, 19)


def test_a_bad_split_adjusted_through_is_refused(tmp_path):
    text = VALID.replace("wiki:", "split_adjusted_through: soon\nwiki:")
    with pytest.raises(LedgerError, match="split_adjusted_through"):
        parse_entry(write(tmp_path, text))


def with_front(text, block):
    return text.replace("---\n## Thesis", block + "---\n## Thesis")


def test_accepted_parses_kinds_to_dates(tmp_path):
    path = write(tmp_path, with_front(VALID, "accepted:\n  sub_scale: 2027-01-27\n  tripwire: 2026-12-31\n"))
    entry = parse_entry(path)
    assert entry.accepted == {"sub_scale": dt.date(2027, 1, 27),
                              "tripwire": dt.date(2026, 12, 31)}
    assert entry.accepted_until("sub_scale", dt.date(2027, 1, 27)) == dt.date(2027, 1, 27)
    assert entry.accepted_until("sub_scale", dt.date(2027, 1, 28)) is None


@pytest.mark.parametrize("block, fragment", [
    ("accepted:\n  staleness: 2027-01-01\n", "stale_after"),
    ("accepted:\n  no_price: 2027-01-01\n", "must be one of"),
    ("accepted:\n  sub_scale: someday\n", "not a date"),
    ("accepted: [sub_scale]\n", "map a trigger kind"),
])
def test_accepted_refuses_what_it_cannot_honour(tmp_path, block, fragment):
    with pytest.raises(LedgerError, match=fragment):
        parse_entry(write(tmp_path, with_front(VALID, block)))
