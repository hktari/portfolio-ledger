import datetime as dt
from decimal import Decimal

import pytest

from portfolio_ledger.notify import (
    ResendConfig, SmtpConfig, deliver, render_alert, send_email, send_via_resend,
)
from portfolio_ledger.scan import (
    RISK_LIMIT, NO_PRICE, CRYPTO_WEIGHT, STALE_HOLDINGS, TAKE_PROFIT, ScanResult, Trigger,
)

TODAY = dt.date(2026, 9, 29)


@pytest.fixture(autouse=True)
def smtp_host(monkeypatch):
    """There is no default SMTP host, so every delivery test names one."""
    monkeypatch.setenv("SMTP_HOST", "mail.example.com")


def test_renders_triggers_grouped_by_ticker():
    result = ScanResult(
        triggers=[
            Trigger("ASX:XDRN", RISK_LIMIT, "ASX:XDRN: -33% on real basis", {}),
            Trigger("X:A", NO_PRICE, "X:A: no price from any source", {}),
        ],
        evidence=[{"ticker": "ASX:XDRN", "status": "ok", "price": "2.00"}],
        gaps=["A"],
    )
    body = render_alert(result, Decimal("24000"), TODAY)
    assert "2026-09-29" in body
    assert "ASX:XDRN" in body
    assert "-33%" in body
    assert "24,000" in body or "24000" in body
    # Critical safety: partial feed failure (triggers + gaps) must never claim quiet market
    assert "no triggers" not in body.lower()


def test_gaps_are_called_out_as_unverified():
    result = ScanResult(triggers=[], evidence=[], gaps=["XDRN.AX"])
    body = render_alert(result, Decimal("100"), TODAY)
    assert "XDRN.AX" in body
    assert "not verified" in body.lower() or "could not" in body.lower()
    # Critical safety: a broken price feed must NEVER appear as a quiet market
    assert "no triggers" not in body.lower()


def test_triggers_render_without_quiet_market_claim():
    result = ScanResult(
        triggers=[Trigger("ASX:XDRN", RISK_LIMIT, "ASX:XDRN: -33% on real basis", {})],
        evidence=[{"ticker": "ASX:XDRN", "status": "ok"}],
        gaps=[],
    )
    body = render_alert(result, Decimal("100"), TODAY)
    assert "ASX:XDRN" in body
    assert "-33%" in body
    # Critical: when triggers fire, never claim the market is quiet
    assert "no triggers" not in body.lower()


def test_clean_scan_renders_nothing_alarming():
    result = ScanResult(triggers=[], evidence=[{"ticker": "X:A", "status": "ok"}], gaps=[])
    body = render_alert(result, Decimal("100"), TODAY)
    assert "no triggers" in body.lower()


def test_equity_only_footer_wording_is_unchanged():
    """An equity-only book has no manual rows, so the footer must read exactly
    as it did before declared holdings existed - "N positions evaluated",
    not a split that always shows "0 declared"."""
    result = ScanResult(
        triggers=[], gaps=[],
        evidence=[{"ticker": "X:A", "status": "ok"}, {"ticker": "X:Y", "status": "ok"}],
    )
    body = render_alert(result, Decimal("100"), TODAY)
    assert "2 positions evaluated" in body
    assert "declared" not in body.lower()


def test_footer_splits_verified_from_declared_when_a_sleeve_exists():
    """Declared holdings are asserted, not verified - the footer
    must not fold a manual row into "positions verified"."""
    result = ScanResult(
        triggers=[], gaps=[],
        evidence=[
            {"ticker": "X:A", "status": "ok"},
            {"ticker": "X:Y", "status": "ok"},
            {"ticker": "CRYPTO:XCN", "status": "ok", "provenance": "manual"},
        ],
    )
    body = render_alert(result, Decimal("100"), TODAY)
    assert "2 positions verified" in body
    assert "1 declared" in body
    assert "positions evaluated" not in body


def test_a_kind_missing_from_ORDER_still_reaches_the_body():
    """ORDER was an allowlist: a kind not in it never reached the body while
    still being counted in the subject line - "3 trigger(s)" over a body
    listing two. Adding a kind or renaming a constant silently lost alerts."""
    result = ScanResult(
        triggers=[
            Trigger("X:A", RISK_LIMIT, "X:A: -30% on real basis", {}),
            Trigger("X:Y", "a_kind_nobody_listed", "X:Y: something new fired", {}),
        ],
        evidence=[],
        gaps=[],
    )
    body = render_alert(result, Decimal("100"), TODAY)
    assert "X:Y: something new fired" in body
    assert "Other" in body
    # every trigger counted in the subject must be visible in the body
    assert all(t.message in body for t in result.triggers)


def test_take_profit_gets_its_own_section_not_other():
    result = ScanResult(
        triggers=[Trigger("NASDAQ:XMEM", TAKE_PROFIT,
                          "NASDAQ:XMEM: price 265 reached target 260", {})],
        evidence=[],
        gaps=[],
    )
    body = render_alert(result, Decimal("100"), TODAY)
    assert "## Take Profit" in body
    assert "Other" not in body


def test_send_email_uses_the_injected_transport():
    sent = {}

    class FakeSMTP:
        def __init__(self, host, port, timeout=None):
            sent["host"] = host

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def starttls(self):
            sent["tls"] = True

        def login(self, user, password):
            sent["user"] = user

        def send_message(self, message):
            sent["to"] = message["To"]
            sent["subject"] = message["Subject"]

    config = SmtpConfig("mail.example.com", 587, "u", "p", "a@b.c", "d@e.f",
                        security="starttls")
    send_email("Subject line", "body", config, transport=FakeSMTP)
    assert sent["host"] == "mail.example.com"
    assert sent["tls"] is True
    assert sent["to"] == "d@e.f"
    assert sent["subject"] == "Subject line"


def test_implicit_ssl_does_not_call_starttls():
    """Port 465 speaks TLS from the first byte; starttls() on it breaks the send.

    The mailbox this system sends from is 465/implicit-SSL, and probing the
    live server showed 587/STARTTLS does not connect at all. A config asking
    for ssl must therefore not issue STARTTLS.
    """
    sent = {}

    class FakeSMTPSSL:
        def __init__(self, host, port, timeout=None):
            sent["port"] = port

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def starttls(self):
            raise AssertionError("starttls() must not be called on an SSL connection")

        def login(self, user, password):
            sent["user"] = user

        def send_message(self, message):
            sent["to"] = message["To"]

    config = SmtpConfig("mail.example.com", 465, "u", "p", "a@b.c", "d@e.f",
                        security="ssl")
    send_email("Subject", "body", config, transport=FakeSMTPSSL)
    assert sent["port"] == 465
    assert sent["to"] == "d@e.f"


def test_from_env_defaults_to_the_transport_that_actually_works(monkeypatch):
    """Defaults must match the mailbox: 465 implicit SSL, not 587 STARTTLS."""
    monkeypatch.setenv("SMTP_PASS", "secret")
    monkeypatch.setenv("SMTP_HOST", "mail.example.com")
    for key in ("SMTP_PORT", "SMTP_USER", "SMTP_SECURITY"):
        monkeypatch.delenv(key, raising=False)
    config = SmtpConfig.from_env(sender="a@b.c", to="d@e.f")
    assert config.port == 465
    assert config.security == "ssl"


def test_from_env_reads_security_and_port(monkeypatch):
    monkeypatch.setenv("SMTP_PASS", "secret")
    monkeypatch.setenv("SMTP_PORT", "587")
    monkeypatch.setenv("SMTP_SECURITY", "starttls")
    config = SmtpConfig.from_env(sender="a@b.c", to="d@e.f")
    assert config.port == 587
    assert config.security == "starttls"


def test_security_is_inferred_from_the_port_when_unstated(monkeypatch):
    """A lone SMTP_PORT=587 secret must not be dialled as implicit SSL."""
    monkeypatch.setenv("SMTP_PASS", "secret")
    monkeypatch.delenv("SMTP_SECURITY", raising=False)
    monkeypatch.setenv("SMTP_PORT", "587")
    assert SmtpConfig.from_env(sender="a@b.c", to="d@e.f").security == "starttls"
    monkeypatch.setenv("SMTP_PORT", "465")
    assert SmtpConfig.from_env(sender="a@b.c", to="d@e.f").security == "ssl"


def test_an_explicit_security_setting_overrides_the_port(monkeypatch):
    monkeypatch.setenv("SMTP_PASS", "secret")
    monkeypatch.setenv("SMTP_PORT", "465")
    monkeypatch.setenv("SMTP_SECURITY", "starttls")
    assert SmtpConfig.from_env(sender="a@b.c", to="d@e.f").security == "starttls"


def test_a_blank_secret_is_treated_as_absent(monkeypatch):
    """An unset GitHub secret interpolates to an empty string, not to nothing.

    `SMTP_HOST: ${{ secrets.SMTP_HOST }}` with no such secret sets the variable
    to "". os.environ.get(key, default) then returns "" rather than the
    default, so the scan would dial an empty host - and int("") raises, taking
    the whole run to exit 2 on a day it may have had triggers to report.
    """
    monkeypatch.setenv("SMTP_PASS", "secret")
    monkeypatch.setenv("SMTP_HOST", "")
    monkeypatch.setenv("SMTP_PORT", "")
    monkeypatch.setenv("SMTP_USER", "   ")
    monkeypatch.setenv("SMTP_SECURITY", "")
    # A blank host is absent, and there is no default host to fall back to.
    with pytest.raises(KeyError):
        SmtpConfig.from_env(sender="a@b.c", to="d@e.f")
    monkeypatch.setenv("SMTP_HOST", "mail.example.com")
    config = SmtpConfig.from_env(sender="a@b.c", to="d@e.f")
    assert config.host == "mail.example.com"
    assert config.port == 465
    assert config.user == "a@b.c"
    assert config.security == "ssl"


def test_smtp_config_from_env_requires_password(monkeypatch):
    monkeypatch.delenv("SMTP_PASS", raising=False)
    with pytest.raises(KeyError):
        SmtpConfig.from_env(sender="a@b.c", to="d@e.f")


# --- Resend (HTTPS) delivery ------------------------------------------------
#
# The scan runs on GitHub-hosted runners, where outbound port 25 is blocked and
# 465/587 to an arbitrary host are not guaranteed. Resend posts over 443, which
# no egress policy in play here blocks, so it is the primary channel and SMTP
# is the fallback. Every test below injects its transport; none touches the
# network.

def test_resend_posts_the_alert_over_https():
    seen = {}

    def fake_post(url, payload, headers):
        seen["url"] = url
        seen["payload"] = payload
        seen["auth"] = headers.get("Authorization")
        return {"id": "re_123"}

    config = ResendConfig("re_key", "portfolio@updates.example.com", "me@example.com")
    send_via_resend("Subject line", "body text", config, post=fake_post)
    assert seen["url"] == "https://api.resend.com/emails"
    assert seen["payload"]["from"] == "portfolio@updates.example.com"
    assert seen["payload"]["to"] == ["me@example.com"]
    assert seen["payload"]["subject"] == "Subject line"
    assert seen["payload"]["text"] == "body text"
    assert seen["auth"] == "Bearer re_key"


def test_deliver_prefers_resend_and_reports_the_channel(monkeypatch):
    monkeypatch.setenv("RESEND_API_KEY", "re_key")
    rules = _notify_rules()
    calls = []
    channel = deliver(
        "s", "b", rules,
        post=lambda url, payload, headers: calls.append("resend") or {"id": "x"},
        transport=_unusable_smtp("SMTP must not be used when Resend succeeds"),
    )
    assert channel == "resend"
    assert calls == ["resend"]


def test_deliver_falls_back_to_smtp_when_resend_fails(monkeypatch):
    """A Resend outage must not lose the alert - but it must not hide either."""
    monkeypatch.setenv("RESEND_API_KEY", "re_key")
    monkeypatch.setenv("SMTP_PASS", "pw")
    rules = _notify_rules()
    sent = {}

    def boom(url, payload, headers):
        raise RuntimeError("resend 503")

    channel = deliver("s", "b", rules, post=boom, transport=_recording_smtp(sent))
    assert channel == "smtp"
    assert sent["to"] == "me@example.com"


def test_deliver_raises_when_every_channel_fails(monkeypatch):
    """Both channels dead must reach run_scan as an exception, so the run exits
    2 and the workflow opens an issue - the one channel a total failure cannot
    take down."""
    monkeypatch.setenv("RESEND_API_KEY", "re_key")
    monkeypatch.setenv("SMTP_PASS", "pw")
    rules = _notify_rules()

    def boom(url, payload, headers):
        raise RuntimeError("resend 503")

    with pytest.raises(Exception):
        deliver("s", "b", rules, post=boom,
                transport=_unusable_smtp("smtp down"))


def test_deliver_uses_smtp_when_no_resend_key_is_set(monkeypatch):
    monkeypatch.delenv("RESEND_API_KEY", raising=False)
    monkeypatch.setenv("SMTP_PASS", "pw")
    sent = {}
    channel = deliver("s", "b", _notify_rules(), transport=_recording_smtp(sent))
    assert channel == "smtp"


def test_deliver_skips_resend_when_no_verified_sender_is_configured(monkeypatch):
    """Resend rejects a From outside a verified domain, so an absent
    resend_from is a configuration gap, not something to guess at."""
    monkeypatch.setenv("RESEND_API_KEY", "re_key")
    monkeypatch.setenv("SMTP_PASS", "pw")
    rules = _notify_rules(resend_from=None)
    channel = deliver("s", "b", rules, transport=_recording_smtp({}),
                      post=lambda *a, **k: (_ for _ in ()).throw(
                          AssertionError("must not post without a verified sender")))
    assert channel == "smtp"


def _notify_rules(resend_from="portfolio@updates.example.com"):
    from portfolio_ledger.rules import NotifyRules
    return NotifyRules(sender="work@example.com", to="me@example.com",
                       resend_from=resend_from)


def _recording_smtp(sent):
    class FakeSMTP:
        def __init__(self, host, port, timeout=None):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def starttls(self):
            pass

        def login(self, user, password):
            pass

        def send_message(self, message):
            sent["to"] = message["To"]
    return FakeSMTP


def _unusable_smtp(why):
    class DeadSMTP:
        def __init__(self, host, port, timeout=None):
            raise AssertionError(why)
    return DeadSMTP


def test_the_resend_request_carries_a_user_agent():
    """Resend is behind Cloudflare, which 403s urllib's default agent with
    "error code: 1010". Without a real agent string nothing is delivered."""
    seen = {}

    class FakeResponse:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return b'{"id": "re_1"}'

    def fake_urlopen(request, timeout=None):
        seen["ua"] = request.get_header("User-agent")
        seen["ctype"] = request.get_header("Content-type")
        return FakeResponse()

    import portfolio_ledger.notify as notify_mod
    original = notify_mod.urllib.request.urlopen
    notify_mod.urllib.request.urlopen = fake_urlopen
    try:
        notify_mod.http_post_json("https://api.resend.com/emails", {"a": 1},
                                  {"Authorization": "Bearer k"})
    finally:
        notify_mod.urllib.request.urlopen = original
    assert seen["ua"] and "urllib" not in seen["ua"].lower()
    assert seen["ctype"] == "application/json"


def test_both_navs_are_shown_when_a_sleeve_is_declared():
    """One number would hide which figure the bands were computed from, and
    that is the distinction the whole two-NAV split exists to make."""
    result = ScanResult(triggers=[], evidence=[], gaps=[],
                        nav=Decimal("140000"), nav_equity=Decimal("100000"))
    body = render_alert(result, result.nav, dt.date(2026, 10, 5))
    assert "140,000" in body
    assert "100,000" in body


def test_only_one_nav_is_shown_for_an_equity_only_book():
    """No declared sleeve means no second number to explain. An alert that
    always printed two identical figures would train the reader to skip both."""
    result = ScanResult(triggers=[], evidence=[], gaps=[],
                        nav=Decimal("100000"), nav_equity=Decimal("100000"))
    body = render_alert(result, result.nav, dt.date(2026, 10, 5))
    assert body.count("100,000") == 1


def test_the_portfolio_name_appears_in_the_heading_when_given():
    """Two books produce otherwise identical alerts."""
    result = ScanResult(triggers=[], evidence=[], gaps=[], nav=Decimal("1"),
                        nav_equity=Decimal("1"))
    assert "beta" in render_alert(result, result.nav, dt.date(2026, 10, 5),
                                  portfolio="beta")


def test_the_evidence_path_in_the_footer_is_portfolio_scoped():
    """state/last_scan.json no longer exists at the root; pointing a reader
    there sends them to a file that is not theirs."""
    result = ScanResult(triggers=[], evidence=[], gaps=[], nav=Decimal("1"),
                        nav_equity=Decimal("1"))
    body = render_alert(result, result.nav, dt.date(2026, 10, 5), portfolio="beta")
    assert "portfolios/beta/state/last_scan.json" in body


def test_the_new_kinds_get_curated_headings_not_the_other_bucket():
    """ORDER sets priority; a kind missing from it lands under 'Other'. These
    two are not afterthoughts."""
    result = ScanResult(
        triggers=[Trigger("DECLARED", CRYPTO_WEIGHT, "sleeve too large"),
                  Trigger("DECLARED", STALE_HOLDINGS, "quantities unconfirmed")],
        evidence=[], gaps=[], nav=Decimal("1"), nav_equity=Decimal("1"))
    body = render_alert(result, result.nav, dt.date(2026, 10, 5))
    assert "## Crypto Weight" in body
    assert "## Stale Holdings" in body
    assert "## Other" not in body


def _weighted(ticker, value, weight, basis, **extra):
    return {"ticker": ticker, "status": "ok", "value_base": value,
            "weight_pct": weight, "weight_basis": basis, **extra}


def test_the_alert_lists_each_sleeve_s_weights_separately():
    """The weights exist in last_scan.json either way. Printing them is the
    whole point of computing them per sleeve - unprinted, the change is a
    JSON field nobody reads."""
    result = ScanResult(
        triggers=[], gaps=[],
        evidence=[
            _weighted("NASDAQ:XMEM", "2520.00", "12.6", "equity"),
            _weighted("NYSE:XBAR", "1320.00", "6.6", "equity"),
            _weighted("CRYPTO:XCN", "17000.00", "56.0", "crypto",
                      provenance="manual"),
            _weighted("CRYPTO:XNGT", "660.00", "2.2", "crypto",
                      provenance="manual"),
        ],
        nav_equity=Decimal("20000"),
    )
    body = render_alert(result, Decimal("50000"), TODAY)
    assert "NASDAQ:XMEM 12.6%" in body
    assert "CRYPTO:XCN 56.0%" in body
    # Heaviest first, within each sleeve.
    assert body.index("CRYPTO:XCN 56.0%") < body.index("CRYPTO:XNGT 2.2%")
    # And the two sleeves must not be run together into one list, or the
    # percentages read as though they shared a denominator.
    assert body.index("NYSE:XBAR 6.6%") < body.index("CRYPTO:XCN 56.0%")


def test_an_equity_only_book_gets_one_weights_list_not_an_empty_crypto_one():
    result = ScanResult(
        triggers=[], gaps=[],
        evidence=[_weighted("NASDAQ:XMEM", "2520.00", "12.6", "equity")],
    )
    body = render_alert(result, Decimal("20000"), TODAY)
    assert "NASDAQ:XMEM 12.6%" in body
    assert "crypto" not in body.lower()


def test_a_loan_is_shown_between_the_gross_sleeve_and_the_net_nav():
    """NAV is net of the loan, so the header must show what was subtracted -
    otherwise the declared figure (nav - equity) reads as the coins' value."""
    result = ScanResult(
        triggers=[], evidence=[], gaps=[],
        nav=Decimal("130000"), nav_equity=Decimal("100000"),
        nav_debt=Decimal("10000"),
        loans=[{"id": "example-loan", "lender": "Example Lending Protocol",
                "currency": "USD", "debt": "11000",
                "debt_base": "10000.00", "health_factor": "2.48",
                "liquidation_drop_pct": "59.7"}],
    )
    body = render_alert(result, result.nav, dt.date(2026, 10, 29))
    assert "declared outside IBKR: EUR 40,000" in body, "gross, before the loan"
    assert "example-loan" in body and "10,000" in body
    assert "2.48" in body and "60%" in body
