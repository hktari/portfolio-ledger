"""Enforce the loudest testing constraint: no test touches the network.

Without this guard it would hold by discipline alone - which
is exactly the kind of rule that quietly stops holding. A test that reaches a
live price source is not a test: it passes or fails on what the market did
this morning, it fails in CI whenever Yahoo rate-limits, and it makes the
suite's timing the only signal that anything went out to the internet at all.

Blocking the connect call rather than the whole socket module keeps the
failure legible - it names the test and the address it tried to reach - and
leaves socket construction, DNS-free local work and pytest's own internals
alone.
"""
import pathlib
import socket

import pytest
import yaml


class NetworkAccessAttempted(RuntimeError):
    """A test tried to open a network connection."""


def _blocked(address, *args, **kwargs):
    raise NetworkAccessAttempted(
        f"a test tried to open a network connection to {address!r} - tests must "
        "never touch the network. Inject a fake fetcher the way "
        "YahooSource(fetch_json=...) and run_scan's fetch_prices / fetch_high_since "
        "monkeypatches do."
    )


@pytest.fixture(autouse=True)
def block_network(monkeypatch):
    monkeypatch.setattr(socket.socket, "connect", _blocked)
    monkeypatch.setattr(socket.socket, "connect_ex", _blocked)
    monkeypatch.setattr(socket, "create_connection", _blocked)


SAMPLE_RULES = (pathlib.Path(__file__).resolve().parent.parent
                / "portfolios" / "sample" / "config" / "rules.yml")


@pytest.fixture(autouse=True)
def no_notify_overrides(monkeypatch):
    """NOTIFY_* in the developer's shell must not leak into rules tests."""
    for key in ("NOTIFY_FROM", "NOTIFY_TO", "NOTIFY_RESEND_FROM"):
        monkeypatch.delenv(key, raising=False)


def rules_without_holdings() -> str:
    """The sample rules.yml with any `holdings:` block removed.

    The base is the shipped sample file - a fixture that actually loads is
    worth more than a hand-rolled stand-in - but the holdings block is the
    test's to add rather than the sample's to leak into it.
    """
    raw = yaml.safe_load(SAMPLE_RULES.read_text())
    raw.pop("holdings", None)
    return yaml.safe_dump(raw, sort_keys=False)
