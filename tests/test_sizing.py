from decimal import Decimal
import pytest
from portfolio_ledger.sizing import compute_bands, classify


def bands_for_live_book():
    # Golden numbers for a EUR 24,000 book with a 10-position target.
    return compute_bands(
        nav=Decimal("24000"),
        target_count=10,
        floor_mult=Decimal("0.5"),
        cap_mult=Decimal("2.0"),
    )


def test_bands_match_the_live_book():
    b = bands_for_live_book()
    assert b.natural == Decimal("2400")
    assert b.floor == Decimal("1200")
    assert b.cap == Decimal("4800")


def test_bands_scale_with_nav():
    b = compute_bands(Decimal("60000"), 10, Decimal("0.5"), Decimal("2.0"))
    assert b.natural == Decimal("6000")
    assert b.floor == Decimal("3000")
    assert b.cap == Decimal("12000")


def test_bands_scale_with_count():
    b = compute_bands(Decimal("24000"), 8, Decimal("0.5"), Decimal("2.0"))
    assert b.natural == Decimal("3000")


@pytest.mark.parametrize(
    "value,expected",
    [
        (Decimal("90"), "sub_scale"),     # EUR 90
        (Decimal("1199.99"), "sub_scale"),  # one cent under the floor
        (Decimal("1200"), "normal"),     # exactly at the floor is NOT sub-scale
        (Decimal("2500"), "normal"),      # mid-band
        (Decimal("4800"), "normal"),    # exactly at the cap is NOT over cap
        (Decimal("4800.01"), "over_cap"),  # one cent over
    ],
)
def test_classify_boundaries(value, expected):
    assert classify(value, bands_for_live_book()) == expected


def test_no_floats_leak_in():
    b = compute_bands(Decimal("24000"), 10, Decimal("0.5"), Decimal("2.0"))
    for field in (b.nav, b.floor, b.natural, b.cap):
        assert isinstance(field, Decimal)
