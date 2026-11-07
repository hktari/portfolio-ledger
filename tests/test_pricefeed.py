import calendar
import datetime as dt
from decimal import Decimal

import pytest

from portfolio_ledger.pricefeed import (
    FinnhubSource,
    PriceResult,
    Quote,
    YahooSource,
    fetch_high_since,
    fetch_prices,
    fetch_splits,
    yahoo_symbol,
)

YAHOO_OK = {
    "chart": {
        "result": [
            {"meta": {"regularMarketPrice": 250.00, "currency": "USD", "symbol": "XMEM"}}
        ]
    }
}
YAHOO_EMPTY = {"chart": {"result": None, "error": {"code": "Not Found"}}}
FINNHUB_OK = {"c": 250.00, "pc": 248.10}
FINNHUB_DENIED = {"error": "You don't have access to this resource."}


@pytest.mark.parametrize(
    "ticker,expected",
    [
        ("NASDAQ:XMEM", "XMEM"),
        ("ASX:XDRN", "XDRN.AX"),
        ("KSE:999990", "999990.KS"),
        # Live Flex returns the KRX symbol with the suffix already attached;
        # appending a second one yielded "999990.KS.KS" and the position went
        # unpriced, silently valued at the stale statement mark.
        ("KRX:999990.KS", "999990.KS"),
        ("ASX:XDRN.AX", "XDRN.AX"),
        ("XMEM", "XMEM"),
    ],
)
def test_yahoo_symbol_mapping(ticker, expected):
    assert yahoo_symbol(ticker) == expected


def test_yahoo_returns_a_decimal_quote_with_currency_from_the_api():
    src = YahooSource(fetch_json=lambda url: YAHOO_OK)
    q = src.get_latest("XMEM")
    assert q.price == Decimal("250.00")
    assert isinstance(q.price, Decimal)
    assert q.currency == "USD"  # from the response, not a hardcoded map
    assert q.source == "yahoo"


def test_yahoo_returns_none_on_empty_result():
    src = YahooSource(fetch_json=lambda url: YAHOO_EMPTY)
    assert src.get_latest("XDRN.AX") is None


def test_yahoo_returns_none_on_exception():
    def boom(url):
        raise TimeoutError("network down")

    assert YahooSource(fetch_json=boom).get_latest("XMEM") is None


def test_finnhub_returns_none_when_access_denied():
    src = FinnhubSource(api_key="k", fetch_json=lambda url: FINNHUB_DENIED)
    assert src.get_latest("XDRN.AX") is None


def test_finnhub_returns_none_on_zero_price():
    src = FinnhubSource(api_key="k", fetch_json=lambda url: {"c": 0})
    assert src.get_latest("XMEM") is None


def test_fallthrough_to_second_source():
    dead = YahooSource(fetch_json=lambda url: YAHOO_EMPTY)
    alive = FinnhubSource(api_key="k", fetch_json=lambda url: FINNHUB_OK)
    result = fetch_prices(["XMEM"], [dead, alive])
    assert result.quotes["XMEM"].source == "finnhub"
    assert result.gaps == []


def test_total_failure_is_a_gap_not_a_price():
    dead = YahooSource(fetch_json=lambda url: YAHOO_EMPTY)
    result = fetch_prices(["XDRN.AX"], [dead])
    assert result.quotes == {}
    assert result.gaps == ["XDRN.AX"]


def test_gaps_and_quotes_coexist():
    def selective(url):
        return YAHOO_OK if "XMEM" in url else YAHOO_EMPTY

    result = fetch_prices(["XMEM", "XDRN.AX"], [YahooSource(fetch_json=selective)])
    assert set(result.quotes) == {"XMEM"}
    assert result.gaps == ["XDRN.AX"]


# --- highest close since the open date, for anchoring the trailing peak ---

SINCE = dt.date(2026, 2, 10)

YAHOO_YEAR = {
    "chart": {
        "result": [
            {
                "meta": {"currency": "USD", "symbol": "XMEM"},
                "indicators": {
                    "quote": [{"close": [100.0, None, 143.5, 120.25, 98.0]}]
                },
            }
        ]
    }
}


def test_high_since_is_the_max_daily_close():
    src = YahooSource(fetch_json=lambda url: YAHOO_YEAR)
    high = src.get_high_since("XMEM", SINCE)
    assert high == Decimal("143.5")
    assert isinstance(high, Decimal)


def test_high_since_requests_history_from_the_open_date():
    """Not a fixed window: a high from before the position existed is not a
    drawdown the holder ever had."""
    seen = {}

    def capture(url):
        seen["url"] = url
        return YAHOO_YEAR

    YahooSource(fetch_json=capture).get_high_since("XMEM", SINCE)
    start = calendar.timegm(SINCE.timetuple())
    assert f"period1={start}" in seen["url"]
    assert "range=" not in seen["url"]


def test_high_since_is_none_when_every_close_is_null():
    payload = {"chart": {"result": [{"indicators": {"quote": [{"close": [None]}]}}]}}
    assert YahooSource(fetch_json=lambda url: payload).get_high_since("XMEM", SINCE) is None


def test_high_since_is_none_on_empty_result():
    assert YahooSource(fetch_json=lambda url: YAHOO_EMPTY).get_high_since("X", SINCE) is None


def test_high_since_is_none_on_exception():
    def boom(url):
        raise TimeoutError("network down")

    assert YahooSource(fetch_json=boom).get_high_since("XMEM", SINCE) is None


def test_fetch_high_since_skips_sources_that_cannot_provide_one():
    """Finnhub has no history endpoint here; it must be stepped over, not called."""
    finnhub = FinnhubSource(api_key="k", fetch_json=lambda url: FINNHUB_OK)
    yahoo = YahooSource(fetch_json=lambda url: YAHOO_YEAR)
    assert fetch_high_since("XMEM", SINCE, [finnhub, yahoo]) == Decimal("143.5")


def test_fetch_high_since_is_none_when_no_source_has_one():
    dead = YahooSource(fetch_json=lambda url: YAHOO_EMPTY)
    assert fetch_high_since("XMEM", SINCE, [dead]) is None


# --- LSE / Xetra listings: suffixes, and the pence trap -----------------------
#
# European-listed ETFs are a common case. LSEETF and IBIS2 were absent
# from SUFFIXES, so they went to Yahoo as bare symbols, did not resolve, and
# were reported as data gaps. Adding the suffixes is not enough on its own:
# the SAME exchange answers in three currencies. Observed 2026-10-13 -
# XDEF.L in GBP, XSLV.L in USD, and XNRG.L in GBp, i.e. pence. Pricing a
# pence quote as pounds overstates that position by 100x.

YAHOO_GBP = {
    "chart": {
        "result": [
            {"meta": {"regularMarketPrice": 42.60, "currency": "GBP", "symbol": "XDEF.L"}}
        ]
    }
}
YAHOO_PENCE = {
    "chart": {
        "result": [
            {"meta": {"regularMarketPrice": 736.0, "currency": "GBp", "symbol": "XNRG.L"}}
        ]
    }
}
YAHOO_PENCE_GBX = {
    "chart": {
        "result": [
            {"meta": {"regularMarketPrice": 736.0, "currency": "GBX", "symbol": "XNRG.L"}}
        ]
    }
}
YAHOO_PENCE_HISTORY = {
    "chart": {
        "result": [
            {
                "meta": {"currency": "GBp", "symbol": "XNRG.L"},
                "indicators": {"quote": [{"close": [700.0, 912.0, 880.0]}]},
            }
        ]
    }
}


@pytest.mark.parametrize(
    "ticker,expected",
    [
        ("LSEETF:XDEF", "XDEF.L"),
        ("LSEETF:XNRG", "XNRG.L"),
        ("LSEETF:XSLV", "XSLV.L"),
        ("IBIS2:XSRV", "XSRV.DE"),
        # Idempotent, like the KRX case above.
        ("LSEETF:XDEF.L", "XDEF.L"),
        ("IBIS2:XSRV.DE", "XSRV.DE"),
    ],
)
def test_yahoo_symbol_maps_lse_and_xetra(ticker, expected):
    assert yahoo_symbol(ticker) == expected


def test_a_gbp_quote_is_left_alone():
    q = YahooSource(fetch_json=lambda url: YAHOO_GBP).get_latest("XDEF.L")
    assert q.price == Decimal("42.60")
    assert q.currency == "GBP"


def test_a_pence_quote_is_converted_to_pounds():
    q = YahooSource(fetch_json=lambda url: YAHOO_PENCE).get_latest("XNRG.L")
    assert q.price == Decimal("7.36")
    assert q.currency == "GBP"


def test_a_gbx_quote_is_also_treated_as_pence():
    q = YahooSource(fetch_json=lambda url: YAHOO_PENCE_GBX).get_latest("XNRG.L")
    assert q.price == Decimal("7.36")
    assert q.currency == "GBP"


def test_a_pence_high_is_converted_to_pounds():
    """A peak left in pence makes the trailing tripwire permanently inert."""
    high = YahooSource(fetch_json=lambda url: YAHOO_PENCE_HISTORY).get_high_since("XNRG.L", SINCE)
    assert high == Decimal("9.12")


# --- daily closes for the move check ----------------------------------------

def _chart(timestamps, closes, currency="USD"):
    return {"chart": {"result": [{
        "meta": {"currency": currency},
        "timestamp": timestamps,
        "indicators": {"quote": [{"close": closes}]},
    }]}}


def test_get_closes_keys_daily_closes_by_utc_date():
    from portfolio_ledger.pricefeed import fetch_closes
    day = 86400
    t0 = 1780000000 - 1780000000 % day  # a UTC midnight
    source = YahooSource(fetch_json=lambda url: _chart([t0, t0 + day, t0 + 2 * day],
                                                       [1.5, None, 2.0]))
    closes = fetch_closes("XCN-USD", 100, [source])
    first = dt.datetime.fromtimestamp(t0, dt.timezone.utc).date()
    assert closes == {first: Decimal("1.5"), first + dt.timedelta(days=2): Decimal("2.0")}


def test_get_closes_failure_is_none_not_an_empty_history():
    from portfolio_ledger.pricefeed import fetch_closes

    def boom(url):
        raise OSError("down")
    assert fetch_closes("XCN-USD", 100, [YahooSource(fetch_json=boom)]) is None


def test_static_source_closes():
    from portfolio_ledger.pricefeed import StaticSource, fetch_closes
    source = StaticSource({
        "XCN-USD": {"price": "2", "closes": {"2026-06-01": "1.5", "2026-06-02": "2.0"}},
        "XNOHIST": {"price": "3"},
    })
    expected = {dt.date(2026, 6, 1): Decimal("1.5"), dt.date(2026, 6, 2): Decimal("2.0")}
    assert source.get_closes("XCN-USD", 100) == expected
    assert fetch_closes("XCN-USD", 100, [source]) == expected
    assert source.get_closes("XNOHIST", 100) is None
    assert source.get_closes("XMISSING", 100) is None


def test_static_source_closes_ignores_a_malformed_history():
    from portfolio_ledger.pricefeed import StaticSource
    assert StaticSource({"X": {"closes": "nope"}}).get_closes("X", 10) is None


YAHOO_SPLITS = {"chart": {"result": [{"events": {"splits": {
    "1763559000": {"date": 1763559000, "numerator": 8.0, "denominator": 1.0,
                   "splitRatio": "8:1"},
    "1718026200": {"date": 1718026200, "numerator": 1.0, "denominator": 10.0,
                   "splitRatio": "1:10"},
}}}]}}


def test_splits_are_read_as_new_shares_per_old_oldest_first():
    src = YahooSource(fetch_json=lambda url: YAHOO_SPLITS)
    splits = src.get_splits("XMEM", SINCE)
    assert [(s.ex_date, s.ratio) for s in splits] == [
        (dt.date(2024, 6, 10), Decimal("0.1")),
        (dt.date(2025, 11, 19), Decimal(8)),
    ]


def test_splits_are_requested_from_the_given_date():
    seen = {}

    def capture(url):
        seen["url"] = url
        return YAHOO_SPLITS

    YahooSource(fetch_json=capture).get_splits("XMEM", SINCE)
    assert f"period1={calendar.timegm(SINCE.timetuple())}" in seen["url"]
    assert "events=splits" in seen["url"]


def test_no_split_is_an_empty_list_not_a_failure():
    payload = {"chart": {"result": [{"meta": {}}]}}
    assert YahooSource(fetch_json=lambda url: payload).get_splits("XMEM", SINCE) == []


def test_a_failed_split_lookup_is_none():
    def boom(url):
        raise OSError("down")

    assert YahooSource(fetch_json=boom).get_splits("XMEM", SINCE) is None
    assert YahooSource(fetch_json=lambda url: YAHOO_EMPTY).get_splits("XMEM", SINCE) is None


def test_sources_without_split_data_are_stepped_over():
    class NoSplits:
        pass

    class Failing:
        def get_splits(self, symbol, since):
            return None

    assert fetch_splits("XMEM", SINCE, [NoSplits(), Failing()]) is None
    assert fetch_splits("XMEM", SINCE, [NoSplits(), YahooSource(
        fetch_json=lambda url: {"chart": {"result": [{}]}})]) == []


def test_static_source_splits():
    from portfolio_ledger.pricefeed import Split, StaticSource
    source = StaticSource({
        "XMEM": {"price": "62.50", "splits": [{"ex_date": "2026-11-19", "ratio": "8"}]},
        "XDRN.AX": {"price": "2.00"},
    })
    assert source.get_splits("XMEM", SINCE) == [Split(dt.date(2026, 11, 19), Decimal(8))]
    # No "splits" key means none happened, which is an answer, not a failed lookup.
    assert source.get_splits("XDRN.AX", SINCE) == []
    assert source.get_splits("UNKNOWN", SINCE) is None
