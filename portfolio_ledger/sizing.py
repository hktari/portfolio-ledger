"""NAV-relative position sizing bands.

Bands are derived from live NAV on every run and never stored as euro amounts,
so they tighten automatically as the portfolio grows.
"""
from dataclasses import dataclass
from decimal import Decimal

SUB_SCALE = "sub_scale"
NORMAL = "normal"
OVER_CAP = "over_cap"


@dataclass(frozen=True)
class SizingBands:
    nav: Decimal
    target_count: int
    floor: Decimal
    natural: Decimal
    cap: Decimal


def compute_bands(
    nav: Decimal, target_count: int, floor_mult: Decimal, cap_mult: Decimal
) -> SizingBands:
    if target_count <= 0:
        raise ValueError("target_count must be positive")
    natural = nav / Decimal(target_count)
    return SizingBands(
        nav=nav,
        target_count=target_count,
        floor=natural * floor_mult,
        natural=natural,
        cap=natural * cap_mult,
    )


def classify(value: Decimal, bands: SizingBands) -> str:
    """Classify a position's EUR market value against the bands.

    Boundaries are inclusive-normal: exactly at the floor is not sub-scale,
    exactly at the cap is not over cap.
    """
    if value < bands.floor:
        return SUB_SCALE
    if value > bands.cap:
        return OVER_CAP
    return NORMAL
