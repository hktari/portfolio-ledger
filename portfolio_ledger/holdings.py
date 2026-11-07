"""Positions held outside IBKR, declared by hand.

The Flex statement is authoritative for everything it covers, but it cannot
see crypto held on an exchange. NAV without those positions is simply wrong,
and every weight percentage computed from it is wrong with it - and three
triggers are NAV-relative, so the bands would be wrong for the equities too.

Only the quantity and (optionally) the cost basis are declared. The price
comes from the normal price sources, and the FX rate from the Flex statement's
own conversion table, so a declared holding is valued on exactly the same
basis as the equities beside it.

The cost: a hand-maintained quantity IS a fact living outside IBKR, so the
ledger rule's guarantee that drift is structurally impossible does not extend
to it. There is no way to have that guarantee without an API. What replaces it
is visible staleness - `as_of` is required, and the scan fires on it.
"""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path

import yaml

from portfolio_ledger.pricefeed import Quote
from portfolio_ledger.scan import currency_mismatch

# Provenance tag on a declared holding's evidence row, so a reader can always
# tell which positions IBKR verified and which the user asserted.
MANUAL = "manual"

REQUIRED_FIELDS = ("quote_symbol", "currency", "theme")
LOAN_REQUIRED_FIELDS = ("lender", "currency", "debt", "collateral")


class HoldingsError(Exception):
    pass


@dataclass(frozen=True)
class DeclaredHolding:
    ticker: str
    quantity: Decimal
    quote_symbol: str
    currency: str
    theme: str
    # Average entry price PER UNIT, in the holding's own currency - not a
    # base-currency total. That is how the equity path does it: pnl_pct is
    # currency-neutral because both legs share the local currency, so the
    # return is not contaminated by EUR/USD having moved. Optional: absent,
    # P&L is simply unknown, exactly as it is for the zero-basis spinoff
    # shares IBKR reports.
    cost_basis_price: Decimal | None = None


@dataclass(frozen=True)
class Collateral:
    ticker: str
    # The pledged amount, when only part of the declared holding is posted.
    # None pledges all of it.
    quantity: Decimal | None
    # The lender's own figure for this asset, in percent: the share of the
    # collateral's value that counts toward the health factor. Declared, not
    # looked up, because it is a governance parameter that changes.
    liquidation_threshold_pct: Decimal


@dataclass(frozen=True)
class DeclaredLoan:
    """A borrow secured on declared holdings, e.g. a stablecoin borrowed against
    coins held outside IBKR.

    The debt is hand-kept like the quantities beside it and shares the book's
    `as_of`, so stale_holdings covers it too. A repaid loan is deleted from the
    file, never left at zero.
    """
    id: str
    lender: str
    currency: str
    debt: Decimal
    collateral: tuple[Collateral, ...]


@dataclass(frozen=True)
class DeclaredBook:
    as_of: dt.date
    holdings: list[DeclaredHolding]
    loans: tuple[DeclaredLoan, ...] = ()


def _positive(value, field: str, where: str) -> Decimal:
    """Re-read through Decimal from the string form, never as a float.

    PyYAML yields a float for an unquoted 0.4213, which cannot be represented
    exactly. str() then round-trips the shortest exact repr, so the Decimal is
    the number the user wrote.
    """
    try:
        result = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise HoldingsError(f"{where}: {field} {value!r} is not a number") from exc
    if result <= 0:
        raise HoldingsError(f"{where}: {field} must be positive, got {result}")
    return result


def load_holdings(path: Path) -> DeclaredBook | None:
    """Parse holdings.yml, or None when there is no such file.

    None is the normal case and must stay cheap: a portfolio holding only
    equities has no declared holdings and must behave exactly as it did before
    this module existed.
    """
    if not path.is_file():
        return None
    raw = yaml.safe_load(path.read_text()) or {}
    if not isinstance(raw, dict):
        raise HoldingsError(f"{path}: expected a mapping at the top level")

    as_of = raw.get("as_of")
    # PyYAML parses an unquoted YYYY-MM-DD into a date. Anything else - a
    # quoted string, a word, a missing key - is rejected rather than coerced:
    # as_of is the only thing standing between a hand-kept quantity and silent
    # drift, so it must be a real date the scan can compare against today.
    #
    # dt.datetime subclasses dt.date, so `2026-10-05 09:00:00` (unquoted,
    # PyYAML parses it as a datetime) would pass a bare isinstance(as_of,
    # dt.date) check here and then blow up as a bare, opaque TypeError at
    # `today - declared.as_of` during trigger evaluation - loud, but far from
    # the error message that already exists right here at parse time.
    if isinstance(as_of, dt.datetime) or not isinstance(as_of, dt.date):
        raise HoldingsError(
            f"{path}: 'as_of' must be an unquoted date (YYYY-MM-DD), got {as_of!r} - "
            "it is what makes a stale quantity a visible fact rather than a "
            "silent error"
        )

    holdings: list[DeclaredHolding] = []
    seen: set[str] = set()
    for entry in raw.get("positions") or []:
        if not isinstance(entry, dict) or not entry.get("ticker"):
            raise HoldingsError(f"{path}: a position is missing 'ticker': {entry!r}")
        ticker = str(entry["ticker"])
        where = f"{path}: {ticker}"
        if ticker in seen:
            raise HoldingsError(
                f"{where} is declared twice - evidence and peaks are keyed by "
                "ticker, so a duplicate would silently drop one from NAV"
            )
        seen.add(ticker)
        for field in REQUIRED_FIELDS:
            if not entry.get(field):
                raise HoldingsError(f"{where} is missing {field!r}")
        basis = entry.get("cost_basis_price")
        holdings.append(DeclaredHolding(
            ticker=ticker,
            quantity=_positive(entry.get("quantity"), "quantity", where),
            quote_symbol=str(entry["quote_symbol"]),
            currency=str(entry["currency"]),
            theme=str(entry["theme"]),
            cost_basis_price=(None if basis is None
                              else _positive(basis, "cost_basis_price", where)),
        ))

    if not holdings:
        raise HoldingsError(
            f"{path}: exists but declares no positions - delete the file rather "
            "than leaving an empty one, so 'no declared holdings' has exactly "
            "one representation"
        )
    loans = _loans(raw.get("loans") or [], {h.ticker: h for h in holdings}, path)
    return DeclaredBook(as_of=as_of, holdings=holdings, loans=loans)


def _loans(raw_loans, held: dict[str, DeclaredHolding], path: Path) -> tuple[DeclaredLoan, ...]:
    loans: list[DeclaredLoan] = []
    seen: set[str] = set()
    for entry in raw_loans:
        if not isinstance(entry, dict) or not entry.get("id"):
            raise HoldingsError(f"{path}: a loan is missing 'id': {entry!r}")
        loan_id = str(entry["id"])
        where = f"{path}: loan {loan_id}"
        if loan_id in seen:
            raise HoldingsError(f"{where} is declared twice")
        seen.add(loan_id)
        for name in LOAN_REQUIRED_FIELDS:
            if not entry.get(name):
                raise HoldingsError(f"{where} is missing {name!r}")

        collateral: list[Collateral] = []
        for pledge in entry["collateral"]:
            ticker = str((pledge or {}).get("ticker", ""))
            # The health factor is computed from the declared position's live
            # price. Collateral the book does not hold has no price, and
            # leaving it out would understate the health factor silently.
            if ticker not in held:
                raise HoldingsError(
                    f"{where}: collateral {ticker or pledge!r} is not a declared position")
            pledged = pledge.get("quantity")
            quantity = None if pledged is None else _positive(pledged, "quantity", where)
            if quantity is not None and quantity > held[ticker].quantity:
                raise HoldingsError(
                    f"{where}: pledges {quantity} {ticker}, more than the "
                    f"{held[ticker].quantity} declared")
            threshold = _positive(pledge.get("liquidation_threshold_pct"),
                                  "liquidation_threshold_pct", where)
            if threshold > 100:
                raise HoldingsError(
                    f"{where}: liquidation_threshold_pct is a percentage, got {threshold}")
            collateral.append(Collateral(ticker, quantity, threshold))

        loans.append(DeclaredLoan(
            id=loan_id,
            lender=str(entry["lender"]),
            currency=str(entry["currency"]),
            debt=_positive(entry["debt"], "debt", where),
            collateral=tuple(collateral),
        ))
    return tuple(loans)


@dataclass(frozen=True)
class ValuedHolding:
    ticker: str
    quantity: Decimal
    currency: str
    theme: str
    price: Decimal
    fx_rate_to_base: Decimal
    source: str
    cost_basis_price: Decimal | None = None

    @property
    def value_base(self) -> Decimal:
        return self.quantity * self.price * self.fx_rate_to_base

    @property
    def pnl_pct(self) -> Decimal | None:
        """Currency-neutral: both legs share the holding's local currency.

        None when no basis was declared - unknown, not zero. Nothing fires on
        this either way; the scan reports the sleeve, it does not judge it.
        """
        if self.cost_basis_price is None:
            return None
        return (self.price / self.cost_basis_price - 1) * 100


@dataclass(frozen=True)
class ValuedLoan:
    id: str
    lender: str
    currency: str
    debt: Decimal
    fx_rate_to_base: Decimal
    collateral: tuple[Collateral, ...]
    # Sum of each pledge's base value times its liquidation threshold. None
    # when any pledged coin is unpriced: a health factor from part of the
    # collateral would read worse than the truth, so it is unknown instead.
    weighted_collateral_base: Decimal | None

    @property
    def debt_base(self) -> Decimal:
        return self.debt * self.fx_rate_to_base

    @property
    def health_factor(self) -> Decimal | None:
        """The usual definition: threshold-weighted collateral over debt.

        Both legs are in the base currency, so the FX rate cancels whenever
        collateral and debt share a currency, as USD-quoted coins against a
        USD stablecoin do.
        """
        if self.weighted_collateral_base is None:
            return None
        return self.weighted_collateral_base / self.debt_base

    @property
    def liquidation_drop_pct(self) -> Decimal | None:
        """How far every pledged coin can fall together before liquidation."""
        hf = self.health_factor
        if hf is None:
            return None
        return (1 - 1 / hf) * 100


@dataclass(frozen=True)
class ValuedBook:
    as_of: dt.date
    holdings: list[ValuedHolding]
    loans: tuple[ValuedLoan, ...] = ()

    @property
    def value_base(self) -> Decimal:
        return sum((h.value_base for h in self.holdings), Decimal(0))

    @property
    def debt_base(self) -> Decimal:
        return sum((loan.debt_base for loan in self.loans), Decimal(0))


def fx_rate_for(conversion_rates: dict[str, Decimal], currency: str) -> Decimal:
    """The statement's own rate from `currency` into the reporting base.

    Taken from the Flex statement's ConversionRates table rather than quoted
    from a market source, for three reasons: the declared holdings are then
    valued on exactly the same FX basis as the USD equities beside them rather
    than introducing a second rate into one NAV; the rate arrives with the
    snapshot that was downloaded anyway, so it costs no network call; and
    EURUSD=X is quoted as USD per EUR and would need inverting, which is a
    classic silent sign error.

    parse_snapshot already sets rates["EUR"] = 1, so a base-currency holding
    needs no special case here.

    Fails loudly rather than guessing. A wrong FX rate is a wrong NAV, which
    is a wrong weight for every position in the book.
    """
    rate = conversion_rates.get(currency)
    if rate is None or rate <= 0:
        known = ", ".join(sorted(conversion_rates)) or "none"
        raise HoldingsError(
            f"no usable conversion rate for {currency} in the Flex statement "
            f"(known: {known}), so a {currency}-denominated declared holding "
            "cannot be valued"
        )
    return rate


def value_book(
    book: DeclaredBook,
    quotes: dict[str, Quote],
    conversion_rates: dict[str, Decimal],
) -> tuple[ValuedBook, list[str]]:
    """Price and convert each declared holding. Returns (valued, gaps).

    A holding that cannot be priced, or whose quote came back in the wrong
    currency, is returned as a gap rather than valued at zero or at a
    guess. ScanResult.fired treats gaps as breaking silence, so an unpriced
    coin cannot be reported as a clean, verified day - it would otherwise
    understate NAV invisibly.
    """
    valued: list[ValuedHolding] = []
    gaps: list[str] = []
    for holding in book.holdings:
        quote = quotes.get(holding.quote_symbol)
        # Same guard the equity path uses: a quote in the wrong currency is
        # missing data, not a price.
        if quote is None or currency_mismatch(holding, quote):
            gaps.append(holding.quote_symbol)
            continue
        valued.append(ValuedHolding(
            ticker=holding.ticker,
            quantity=holding.quantity,
            currency=holding.currency,
            theme=holding.theme,
            price=quote.price,
            fx_rate_to_base=fx_rate_for(conversion_rates, holding.currency),
            source=quote.source,
            cost_basis_price=holding.cost_basis_price,
        ))

    priced = {h.ticker: h for h in valued}
    loans: list[ValuedLoan] = []
    for loan in book.loans:
        weighted: Decimal | None = Decimal(0)
        for pledge in loan.collateral:
            coin = priced.get(pledge.ticker)
            if coin is None:
                # Already a gap above, which breaks silence on its own.
                weighted = None
                break
            quantity = coin.quantity if pledge.quantity is None else pledge.quantity
            weighted += (quantity * coin.price * coin.fx_rate_to_base
                         * pledge.liquidation_threshold_pct / 100)
        loans.append(ValuedLoan(
            id=loan.id,
            lender=loan.lender,
            currency=loan.currency,
            debt=loan.debt,
            # The debt is subtracted from NAV even when the collateral cannot
            # be priced: it is owed either way.
            fx_rate_to_base=fx_rate_for(conversion_rates, loan.currency),
            collateral=loan.collateral,
            weighted_collateral_base=weighted,
        ))
    return ValuedBook(as_of=book.as_of, holdings=valued, loans=tuple(loans)), gaps
