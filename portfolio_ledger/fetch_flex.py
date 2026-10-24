"""IBKR Flex Query snapshot: the system's only source of facts.

Replaces the hand-rolled Activity Statement CSV parser, which derived FX rates
by dividing paired total rows and broke three times on format changes. Every
field read is guarded by required() so a mis-ticked Flex checkbox fails loudly
instead of yielding None.
"""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path

from ibflex import client, parser


class FlexError(Exception):
    pass


def required(value, field_name: str):
    """Fail loudly on a missing field rather than propagating None."""
    if value is None:
        raise FlexError(
            f"Flex statement is missing {field_name!r} - check the Flex Query "
            "configuration includes this field"
        )
    return value


@dataclass(frozen=True)
class Position:
    ticker: str
    symbol: str
    conid: str
    currency: str
    description: str
    listing_exchange: str
    quantity: Decimal
    cost_basis_price: Decimal
    cost_basis_money: Decimal
    mark_price: Decimal
    fx_rate_to_base: Decimal
    open_date: dt.date | None

    @property
    def market_value_base(self) -> Decimal:
        return self.quantity * self.mark_price * self.fx_rate_to_base

    @property
    def pnl_pct(self) -> Decimal:
        """Currency-neutral: both legs share the local currency."""
        if self.cost_basis_price == 0:
            raise FlexError(f"{self.ticker}: zero cost basis price")
        return (self.mark_price / self.cost_basis_price - 1) * 100


@dataclass(frozen=True)
class Snapshot:
    account_id: str
    report_date: dt.date
    positions: list[Position]
    stock_nav_base: Decimal
    conversion_rates: dict[str, Decimal]

    def reconcile(self, tolerance: Decimal | None = None) -> Decimal:
        """Return the delta between summed positions and the broker's stock NAV.

        IBKR rounds each position's `positionValue` to 2dp before it ever reaches
        the row we read - summing N independently-rounded rows and comparing
        against IBKR's own `stock` total therefore carries up to +/-0.005 * N of
        pure rounding noise (RMS ~EUR 0.024 for a ~20-position book). A flat
        cent-level tolerance false-positives as the position count grows, so the
        default scales with the number of rows instead. Do not tighten this back
        to a fixed cent value - it will start failing on real accounts again.
        """
        if tolerance is None:
            tolerance = max(Decimal("0.05"), Decimal("0.01") * len(self.positions))
        total = sum((p.market_value_base for p in self.positions), Decimal(0))
        delta = total - self.stock_nav_base
        if abs(delta) > tolerance:
            raise FlexError(
                f"positions sum to {total:.2f} but broker reports stock NAV "
                f"{self.stock_nav_base:.2f} (delta {delta:.2f}, tolerance {tolerance:.2f})"
            )
        return delta


def _as_date(value: dt.date | dt.datetime) -> dt.date:
    return value.date() if isinstance(value, dt.datetime) else value


def parse_snapshot(xml_path: Path) -> Snapshot:
    statement = parser.parse(str(xml_path)).FlexStatements[0]

    # The Summary row's openDateTime comes back empty; only Lot rows date a
    # position. The earliest open lot is when the current holding began - a
    # top-up adds a later lot, a full exit removes them all. Anchors
    # the trailing peak there.
    first_lot: dict[str, dt.date] = {}
    for raw in statement.OpenPositions:
        if (raw.levelOfDetail or "").upper() == "LOT" and raw.openDateTime:
            opened = _as_date(raw.openDateTime)
            if raw.conid not in first_lot or opened < first_lot[raw.conid]:
                first_lot[raw.conid] = opened

    positions = []
    for raw in statement.OpenPositions:
        # A Flex query may emit both SUMMARY and LOT rows; summing both double-counts.
        if raw.levelOfDetail and raw.levelOfDetail.upper() != "SUMMARY":
            continue
        exchange = required(raw.listingExchange, "OpenPosition.listingExchange")
        symbol = required(raw.symbol, "OpenPosition.symbol")
        open_dt = first_lot.get(raw.conid) or raw.openDateTime
        positions.append(
            Position(
                ticker=f"{exchange}:{symbol}",
                symbol=symbol,
                conid=required(raw.conid, "OpenPosition.conid"),
                currency=required(raw.currency, "OpenPosition.currency"),
                description=raw.description or "",
                listing_exchange=exchange,
                quantity=required(raw.position, "OpenPosition.position"),
                cost_basis_price=required(raw.costBasisPrice, "OpenPosition.costBasisPrice"),
                cost_basis_money=required(raw.costBasisMoney, "OpenPosition.costBasisMoney"),
                mark_price=required(raw.markPrice, "OpenPosition.markPrice"),
                fx_rate_to_base=required(raw.fxRateToBase, "OpenPosition.fxRateToBase"),
                open_date=_as_date(open_dt) if open_dt else None,
            )
        )

    summaries = required(statement.EquitySummaryInBase, "EquitySummaryInBase")
    latest = sorted(summaries, key=lambda s: s.reportDate)[-1]
    # 'total' also contains cash and dividend accruals - only 'stock' is comparable.
    stock_nav = required(latest.stock, "EquitySummaryInBase.stock")

    rates: dict[str, Decimal] = {}
    for rate in statement.ConversionRates or ():
        to_currency = required(rate.toCurrency, "ConversionRate.toCurrency")
        if to_currency == "EUR":
            rates[required(rate.fromCurrency, "ConversionRate.fromCurrency")] = required(
                rate.rate, "ConversionRate.rate"
            )
    rates["EUR"] = Decimal(1)

    return Snapshot(
        account_id=required(statement.accountId, "FlexStatement.accountId"),
        report_date=required(latest.reportDate, "EquitySummaryInBase.reportDate"),
        positions=positions,
        stock_nav_base=stock_nav,
        conversion_rates=rates,
    )


def download_snapshot(token: str, query_id: str, dest: Path) -> Path:
    """Fetch a Flex statement over the Flex Web Service and write it to dest."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(client.download(token, query_id))
    return dest
