"""Price sources behind one protocol, with explicit data gaps.

A source returns None on any failure so the caller falls through. A symbol no
source could price becomes a gap - never a price, and never an assumption that
the position is untriggered.
"""
from __future__ import annotations

import calendar
import datetime as dt
import json
import urllib.request
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Callable, Protocol

USER_AGENT = "Mozilla/5.0"
TIMEOUT = 25

# IBKR listing-exchange prefix -> Yahoo suffix. US listings take no suffix.
SUFFIXES = {
    "ASX": ".AX",
    "KSE": ".KS",
    "KRX": ".KS",
    "LSEETF": ".L",
    "IBIS2": ".DE",
}


@dataclass(frozen=True)
class Quote:
    symbol: str
    price: Decimal
    currency: str
    source: str


@dataclass(frozen=True)
class Split:
    ex_date: dt.date
    # New shares per old: 8 for an 8-for-1, 0.1 for a 1-for-10 reverse split.
    ratio: Decimal


class PriceSource(Protocol):
    name: str

    def get_latest(self, symbol: str) -> Quote | None: ...


@dataclass(frozen=True)
class PriceResult:
    quotes: dict[str, Quote]
    gaps: list[str] = field(default_factory=list)


def http_json(url: str) -> dict:
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
        return json.load(response)


def yahoo_symbol(ticker: str) -> str:
    """Map an IBKR EXCHANGE:SYMBOL ticker to a Yahoo symbol.

    IBKR is inconsistent about the suffix: the live Flex statement returns
    ``KRX:999990.KS`` with ``.KS`` already attached, while other rows carry a
    bare symbol. Appending unconditionally produced ``999990.KS.KS``, which
    Yahoo does not resolve, so the position dropped into gaps and the report
    valued it at the stale statement mark instead. Only add the suffix
    when the symbol does not already end with it.
    """
    if ":" not in ticker:
        return ticker
    exchange, symbol = ticker.split(":", 1)
    suffix = SUFFIXES.get(exchange.upper(), "")
    if suffix and symbol.upper().endswith(suffix):
        return symbol
    return f"{symbol}{suffix}"


def _is_pence(currency: str) -> bool:
    """Whether a Yahoo currency code means pence rather than pounds.

    Yahoo marks pence with a lowercase ``p`` - ``GBp`` - and pounds with
    ``GBP``, so this cannot be a case-insensitive comparison. ``GBX`` is the
    other spelling in circulation for the same thing.
    """
    return currency == "GBp" or currency.upper() == "GBX"


def _from_pence(price: Decimal, currency: str) -> tuple[Decimal, str]:
    """Convert a pence quote to pounds, leaving anything else untouched.

    The LSE answers in more than one currency: one listing comes back in GBP,
    another in USD and a third in GBp, on the same exchange. So this is keyed off
    the currency the response itself reports, never off the exchange. Left
    unconverted a pence quote overstates the position by 100x, which is worse
    than no quote at all because it looks like data.
    """
    if _is_pence(currency):
        return price / Decimal(100), "GBP"
    return price, currency


def _decimal(value) -> Decimal | None:
    try:
        result = Decimal(str(value))
    except (InvalidOperation, TypeError):
        return None
    return result if result > 0 else None


class YahooSource:
    name = "yahoo"

    def __init__(self, fetch_json: Callable[[str], dict] = http_json):
        self._fetch = fetch_json

    def get_latest(self, symbol: str) -> Quote | None:
        url = (
            "https://query1.finance.yahoo.com/v8/finance/chart/"
            f"{symbol}?interval=1d&range=1d"
        )
        try:
            payload = self._fetch(url)
            results = (payload.get("chart") or {}).get("result")
            if not results:
                return None
            meta = results[0]["meta"]
            price = _decimal(meta.get("regularMarketPrice"))
            if price is None:
                return None
            price, currency = _from_pence(price, meta.get("currency", ""))
            return Quote(symbol, price, currency, self.name)
        except Exception:
            return None

    def get_high_since(self, symbol: str, since: dt.date) -> Decimal | None:
        """Highest daily close from `since` to now, for anchoring a peak.

        `since` is the position's open date, so the peak is one the holder
        actually saw: a high from before the position existed is not a
        drawdown anyone had. Closes rather than intraday highs, so
        the anchored peak is comparable with the closing prices update_peaks
        will keep raising it with.
        """
        start = calendar.timegm(since.timetuple())
        # Tomorrow, so today's bar is inside the window whatever the timezone.
        end = calendar.timegm((dt.date.today() + dt.timedelta(days=1)).timetuple())
        url = (
            "https://query1.finance.yahoo.com/v8/finance/chart/"
            f"{symbol}?interval=1d&period1={start}&period2={end}"
        )
        try:
            payload = self._fetch(url)
            results = (payload.get("chart") or {}).get("result")
            if not results:
                return None
            quotes = (results[0].get("indicators") or {}).get("quote") or []
            if not quotes:
                return None
            closes = [_decimal(c) for c in (quotes[0].get("close") or []) if c is not None]
            valid = [c for c in closes if c is not None]
            if not valid:
                return None
            high = max(valid)
            # Same pence trap as get_latest. A peak left in pence sits 100x
            # above every price it is compared with, so the trailing tripwire
            # would never fire again on that position.
            high, _ = _from_pence(high, (results[0].get("meta") or {}).get("currency", ""))
            return high
        except Exception:
            return None


    def get_closes(self, symbol: str, days: int) -> dict[dt.date, Decimal] | None:
        """Daily closes for the last `days` days, keyed by UTC date. None on failure.

        For the move check. Coins trade every calendar day and Yahoo stamps
        them at 00:00 UTC; the latest bar is today's, still forming, so its
        "close" is the live price - which is the move the scan should judge.
        A listing is stamped at its session open, which for an exchange east
        of UTC (ASX opens 23:00 UTC the day before) is yesterday in UTC, so
        the date is taken in the exchange's own time from meta.gmtoffset.
        """
        url = (
            "https://query1.finance.yahoo.com/v8/finance/chart/"
            f"{symbol}?interval=1d&range={days}d"
        )
        try:
            payload = self._fetch(url)
            results = (payload.get("chart") or {}).get("result")
            if not results:
                return None
            stamps = results[0].get("timestamp") or []
            quotes = (results[0].get("indicators") or {}).get("quote") or []
            if not quotes:
                return None
            offset = int((results[0].get("meta") or {}).get("gmtoffset") or 0)
            closes = {}
            for stamp, close in zip(stamps, quotes[0].get("close") or []):
                value = _decimal(close)
                if value is not None:
                    day = dt.datetime.fromtimestamp(stamp + offset, dt.timezone.utc).date()
                    closes[day] = value
            return closes or None
        except Exception:
            return None

    def get_splits(self, symbol: str, since: dt.date) -> list[Split] | None:
        """Splits since `since`, oldest first. [] is none; None is a failed lookup."""
        start = calendar.timegm(since.timetuple())
        end = calendar.timegm((dt.date.today() + dt.timedelta(days=1)).timetuple())
        url = (
            "https://query1.finance.yahoo.com/v8/finance/chart/"
            f"{symbol}?interval=1d&period1={start}&period2={end}&events=splits"
        )
        try:
            payload = self._fetch(url)
            results = (payload.get("chart") or {}).get("result")
            if not results:
                return None
            events = (results[0].get("events") or {}).get("splits") or {}
            splits = [
                Split(
                    dt.datetime.fromtimestamp(row["date"], dt.timezone.utc).date(),
                    Decimal(str(row["numerator"])) / Decimal(str(row["denominator"])),
                )
                for row in events.values()
            ]
            return sorted(splits, key=lambda split: split.ex_date)
        except Exception:
            return None


class FinnhubSource:
    name = "finnhub"

    def __init__(self, api_key: str, fetch_json: Callable[[str], dict] = http_json):
        self._key = api_key
        self._fetch = fetch_json

    def get_latest(self, symbol: str) -> Quote | None:
        url = f"https://finnhub.io/api/v1/quote?symbol={symbol}&token={self._key}"
        try:
            payload = self._fetch(url)
            if "error" in payload:
                return None
            price = _decimal(payload.get("c"))
            if price is None:
                return None
            # Finnhub's free tier is US-only; those listings quote in USD.
            return Quote(symbol, price, "USD", self.name)
        except Exception:
            return None


class StaticSource:
    """Prices from a local table - for offline runs, demos and tests.

    The table is keyed by the same symbol the live sources are asked for
    (the Yahoo form, e.g. ``XDRN.AX``)::

        {"XMEM": {"price": "250.00", "currency": "USD", "high_since": "300.00"}}

    ``closes`` is optional too, a ``{"YYYY-MM-DD": "price"}`` daily history
    that backs the move check on a ledgered declared coin; ``days`` is
    ignored, the table holds what it holds.

    ``splits`` is optional as well, ``[{"ex_date": "YYYY-MM-DD", "ratio": "8"}]``
    with ratio the new shares per old; absent means no split.

    ``high_since`` is optional; without it the peak is seeded the way a
    source with no history endpoint seeds it. A symbol absent from the table
    is None, so it becomes a data gap exactly as an unresolvable live symbol
    would - never a price.
    """
    name = "static"

    def __init__(self, table: dict):
        self._table = table

    @classmethod
    def from_file(cls, path) -> "StaticSource":
        with open(path) as handle:
            return cls(json.load(handle))

    def get_latest(self, symbol: str) -> Quote | None:
        row = self._table.get(symbol)
        if not isinstance(row, dict):
            return None
        price = _decimal(row.get("price"))
        if price is None:
            return None
        return Quote(symbol, price, str(row.get("currency", "")), self.name)

    def get_high_since(self, symbol: str, since: dt.date) -> Decimal | None:
        row = self._table.get(symbol)
        if not isinstance(row, dict):
            return None
        return _decimal(row.get("high_since"))

    def get_closes(self, symbol: str, days: int) -> dict[dt.date, Decimal] | None:
        """The symbol's ``closes`` table as {date: Decimal}, or None when it has none."""
        row = self._table.get(symbol)
        if not isinstance(row, dict) or not isinstance(row.get("closes"), dict):
            return None
        closes = {}
        try:
            for day, close in row["closes"].items():
                value = _decimal(close)
                if value is not None:
                    closes[dt.date.fromisoformat(day)] = value
        except (TypeError, ValueError):
            return None
        return closes or None

    def get_splits(self, symbol: str, since: dt.date) -> list[Split] | None:
        """The symbol's ``splits`` table, oldest first and from `since` on.

        Absent means none happened ([]), not a failed lookup: a static table
        either lists a split or there was none. A symbol not in the table, or
        a malformed entry, is None.
        """
        row = self._table.get(symbol)
        if not isinstance(row, dict):
            return None
        try:
            splits = [Split(dt.date.fromisoformat(item["ex_date"]),
                            Decimal(str(item["ratio"])))
                      for item in row.get("splits") or ()]
        except (TypeError, ValueError, KeyError, ArithmeticError):
            return None
        return sorted((s for s in splits if s.ex_date >= since), key=lambda s: s.ex_date)


def fetch_high_since(symbol: str, since: dt.date, sources: list) -> Decimal | None:
    """First source that can supply a high since `since` wins; None if none can.

    Not every source offers one - Finnhub's free tier has no history
    endpoint - so sources without the method are stepped over, not called.
    """
    for source in sources:
        getter = getattr(source, "get_high_since", None)
        if getter is None:
            continue
        high = getter(symbol, since)
        if high is not None:
            return high
    return None


def fetch_closes(symbol: str, days: int, sources: list) -> dict[dt.date, Decimal] | None:
    """First source with a daily history wins; None if none has one. Sources
    without the method are stepped over, as in fetch_high_since."""
    for source in sources:
        getter = getattr(source, "get_closes", None)
        if getter is None:
            continue
        closes = getter(symbol, days)
        if closes:
            return closes
    return None


def fetch_splits(symbol: str, since: dt.date, sources: list) -> list[Split] | None:
    """First source that answers wins, an empty answer included; None if none
    does. Sources without the method are stepped over, as in fetch_high_since."""
    for source in sources:
        getter = getattr(source, "get_splits", None)
        if getter is None:
            continue
        splits = getter(symbol, since)
        if splits is not None:
            return splits
    return None


def fetch_prices(symbols: list[str], sources: list[PriceSource]) -> PriceResult:
    quotes: dict[str, Quote] = {}
    gaps: list[str] = []
    for symbol in symbols:
        for source in sources:
            quote = source.get_latest(symbol)
            if quote is not None:
                quotes[symbol] = quote
                break
        else:
            gaps.append(symbol)
    return PriceResult(quotes=quotes, gaps=gaps)
