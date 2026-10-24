"""The offline guard is only worth having if it actually bites."""
import datetime as dt
import socket

import pytest

from portfolio_ledger.pricefeed import YahooSource, http_json
from tests.conftest import NetworkAccessAttempted


def test_a_raw_socket_connect_is_blocked():
    with pytest.raises(NetworkAccessAttempted):
        socket.socket(socket.AF_INET, socket.SOCK_STREAM).connect(("example.com", 80))


def test_create_connection_is_blocked():
    with pytest.raises(NetworkAccessAttempted):
        socket.create_connection(("example.com", 80))


def test_the_real_http_fetcher_cannot_reach_the_internet():
    with pytest.raises(Exception) as excinfo:
        http_json("https://query1.finance.yahoo.com/v8/finance/chart/XMEM")
    assert "network connection" in str(excinfo.value)


def test_an_unstubbed_price_source_degrades_to_a_gap_rather_than_a_price():
    """YahooSource swallows every exception, so a blocked socket surfaces as
    None - the gap path - not as a fabricated price."""
    assert YahooSource().get_latest("XMEM") is None
    assert YahooSource().get_high_since("XMEM", dt.date(2026, 1, 1)) is None
