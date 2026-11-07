"""Alert rendering and delivery.

Two channels, in preference order:

1. **Resend over HTTPS (443).** Primary. The scan runs on GitHub-hosted
   runners, where outbound port 25 is blocked outright and 465/587 to an
   arbitrary host are not guaranteed. A 443 POST is subject to no egress
   policy in play here. A static API key also survives unattended CI, which
   is also why an OAuth-based mail client was not used: refresh tokens expire.
2. **SMTP.** Fallback, and what works from a workstation. Kept rather than
   deleted so a Resend outage does not take the alert with it.

Mail is machine-generated and addressed to the user themselves. The GitHub
issue opened by the workflow is the channel neither of these can take down.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import smtplib
import urllib.error
import urllib.request
from dataclasses import dataclass
from decimal import Decimal
from email.message import EmailMessage

ORDER = ["health_factor", "no_price", "no_basis", "split", "risk_limit", "tripwire", "take_profit", "move",
         "concentration", "crypto_weight", "sub_scale", "staleness",
         "stale_holdings", "unledgered"]


def _env(key: str, default: str) -> str:
    """Read an env var, treating blank as absent.

    An unset GitHub secret interpolates to an empty string rather than to
    nothing, so `SMTP_HOST: ${{ secrets.SMTP_HOST }}` with no such secret sets
    the variable to "". os.environ.get(key, default) then returns "" instead of
    the default - the scan would dial an empty host, and int("") raises, taking
    the run to exit 2 on a day that may have had triggers to report.
    """
    value = os.environ.get(key, "").strip()
    return value or default


@dataclass(frozen=True)
class SmtpConfig:
    host: str
    port: int
    user: str
    password: str
    sender: str
    to: str
    # "ssl" dials TLS from the first byte (port 465); "starttls" upgrades a
    # plain connection (port 587). Defaults to ssl/465 when nothing is stated;
    # many hosted mailboxes accept only implicit SSL.
    security: str = "ssl"

    @property
    def use_ssl(self) -> bool:
        return self.security.strip().lower() == "ssl"

    @classmethod
    def from_env(cls, sender: str, to: str) -> "SmtpConfig":
        # No default host: a mail server is the user's to name, and guessing
        # one would send their alert text to a stranger.
        host = _env("SMTP_HOST", "")
        if not host:
            raise KeyError("SMTP_HOST")
        port = int(_env("SMTP_PORT", "465"))
        return cls(
            host=host,
            port=port,
            user=_env("SMTP_USER", sender),
            password=os.environ["SMTP_PASS"],
            sender=sender,
            to=to,
            # Infer the handshake from the port when it is not stated, so a
            # lone SMTP_PORT=587 secret gets STARTTLS instead of being dialled
            # as implicit SSL and timing out on a day with triggers to report.
            security=_env("SMTP_SECURITY", "ssl" if port == 465 else "starttls"),
        )


# Printed sleeve by sleeve, never merged. Since weight_pct became a share of
# the position's own sleeve, two rows from different sleeves no longer share a
# denominator - so one merged list, sorted, would invite precisely the
# comparison that is now meaningless.
SLEEVES = (("equity", "Equities"), ("crypto", "Crypto"))


def _weights_section(evidence) -> list[str]:
    """One line per sleeve, heaviest first.

    A sleeve with no rows prints nothing at all rather than an empty heading:
    on an equity-only book this section must read exactly as it would have
    before the crypto sleeve existed.
    """
    lines: list[str] = []
    for basis, heading in SLEEVES:
        rows = [row for row in evidence if row.get("weight_basis") == basis
                and row.get("weight_pct")]
        if not rows:
            continue
        # By weight, not by value: the two sleeves are in the same currency
        # here, but sorting on the number actually being printed cannot drift
        # away from the order the reader sees.
        rows.sort(key=lambda row: Decimal(row["weight_pct"]), reverse=True)
        lines += [
            f"## {heading} by weight",
            "",
            " · ".join(f"{row['ticker']} {row['weight_pct']}%" for row in rows),
            "",
        ]
    return lines


def render_alert(result, nav: Decimal, today: dt.date,
                 portfolio: str | None = None) -> str:
    label = f" ({portfolio})" if portfolio else ""
    lines = [
        f"# Portfolio scan{label} - {today.isoformat()}",
        "",
        f"NAV (live prices): EUR {nav:,.0f}",
    ]
    # Only when they differ. An alert that always printed two identical
    # figures would train the reader to skip both - and when they do differ,
    # which one the sizing bands came from is the whole point of the split.
    debt = result.nav_debt
    if result.nav_equity and result.nav_equity != nav:
        lines.append(
            f"  of which equities: EUR {result.nav_equity:,.0f} "
            f"(sizing bands are derived from this figure); "
            f"declared outside IBKR: EUR {nav - result.nav_equity + debt:,.0f}"
        )
    # NAV is net of these. Shown so the declared figure above reads as the
    # coins' value and the gap between the two is accounted for.
    for loan in result.loans:
        hf = loan["health_factor"]
        room = ("health factor unknown - collateral unpriced" if hf is None else
                f"health factor {hf}, collateral can fall "
                f"{Decimal(loan['liquidation_drop_pct']):.0f}% before liquidation")
        lines.append(f"  less loan {loan['id']} ({loan['lender']}): "
                     f"EUR {Decimal(loan['debt_base']):,.0f} - {room}")
    lines.append("")

    lines += _weights_section(result.evidence)

    if result.gaps:
        lines += [
            "## Data gaps - these positions were NOT verified",
            "",
            *(f"- `{symbol}`: no source could price it" for symbol in result.gaps),
            "",
        ]

    if result.triggers:
        by_kind: dict[str, list] = {}
        for trigger in result.triggers:
            by_kind.setdefault(trigger.kind, []).append(trigger)
        for kind in ORDER:
            if kind not in by_kind:
                continue
            lines += [f"## {kind.replace('_', ' ').title()}", ""]
            lines += [f"- {t.message}" for t in by_kind[kind]]
            lines.append("")

        # ORDER sets the priority of the kinds we know about; it must not also
        # act as an allowlist. Anything not in it used to be dropped from the
        # body while still being counted in the subject line, so adding a kind
        # or renaming a constant silently lost alerts. A trigger can never be
        # lost now - at worst it lands here without a curated heading.
        unlisted = [t for kind, group in by_kind.items() if kind not in ORDER
                    for t in group]
        if unlisted:
            lines += ["## Other", ""]
            lines += [f"- {t.message}" for t in unlisted]
            lines.append("")
    elif not result.gaps:
        lines += ["No triggers fired.", ""]

    state_path = (f"portfolios/{portfolio}/state/last_scan.json" if portfolio
                  else "state/last_scan.json")
    # Declared holdings are asserted, not verified - the same
    # distinction run_scan's clean-path print makes. "manual" is duplicated as
    # a literal rather than imported from portfolio_ledger.scan, matching the
    # duplication scan.py already has for portfolio_ledger.holdings.MANUAL.
    manual = sum(1 for row in result.evidence if row.get("provenance") == "manual")
    if manual:
        verified = len(result.evidence) - manual
        summary = (f"{verified} positions verified, {manual} declared. "
                  f"Full per-position evidence in `{state_path}`.")
    else:
        # Unchanged for an equity-only book: no declared rows at all.
        summary = (f"{len(result.evidence)} positions evaluated. "
                  f"Full per-position evidence in `{state_path}`.")
    lines += [
        "---",
        "",
        summary,
        "",
        "Levels are review tripwires, not sell signals. "
        "Review the thesis before acting.",
    ]
    return "\n".join(lines)


@dataclass(frozen=True)
class ResendConfig:
    api_key: str
    sender: str
    to: str

    @classmethod
    def from_env(cls, sender: str, to: str) -> "ResendConfig":
        return cls(api_key=os.environ["RESEND_API_KEY"], sender=sender, to=to)


# Resend sits behind Cloudflare, which rejects urllib's default
# "Python-urllib/3.x" agent with 403 "error code: 1010" - a browser-signature
# ban, not an API error, and one that reads like an auth failure if the
# response body is not printed. Send a normal agent string.
USER_AGENT = "portfolio-ledger/0.1"


def http_post_json(url: str, payload: dict, headers: dict) -> dict:
    request = urllib.request.Request(
        url,
        data=json.dumps(payload).encode(),
        headers={
            "Content-Type": "application/json",
            "User-Agent": USER_AGENT,
            **headers,
        },
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.loads(response.read() or b"{}")


def send_via_resend(subject: str, body: str, config: ResendConfig, post=None) -> dict:
    sender = post or http_post_json
    return sender(
        "https://api.resend.com/emails",
        {
            "from": config.sender,
            "to": [config.to],
            "subject": subject,
            "text": body,
        },
        {"Authorization": f"Bearer {config.api_key}"},
    )


def deliver(subject: str, body: str, notify_rules, post=None, transport=None) -> str:
    """Send the alert down the best available channel. Returns which one worked.

    Resend first, SMTP second. A failure on one is reported to stdout rather
    than swallowed - CI captures it, so a degraded channel is visible before
    the day both are dead. Raises when nothing got through, which takes
    run_scan to exit 2 and makes the workflow open an issue instead.
    """
    if not notify_rules.to:
        raise RuntimeError(
            "no alert recipient configured - set notify.to in rules.yml or the "
            "NOTIFY_TO environment variable"
        )
    failures = []

    resend_ready = os.environ.get("RESEND_API_KEY", "").strip() and notify_rules.resend_from
    if resend_ready:
        try:
            send_via_resend(
                subject, body,
                ResendConfig.from_env(notify_rules.resend_from, notify_rules.to),
                post=post,
            )
            return "resend"
        except Exception as exc:
            detail = exc
            # Resend puts the actual reason in the response body, which
            # HTTPError carries and str() throws away - an unverified sender
            # would otherwise read only as "400 Bad Request".
            if isinstance(exc, urllib.error.HTTPError):
                try:
                    detail = f"{exc.code} {exc.read().decode()[:300]}"
                except Exception:
                    detail = exc
            failures.append(f"resend: {detail}")
            print(f"resend delivery failed, falling back to SMTP: {detail}")

    try:
        if not notify_rules.sender:
            raise RuntimeError("no SMTP sender configured - set notify.from in "
                               "rules.yml or NOTIFY_FROM")
        send_email(subject, body,
                   SmtpConfig.from_env(notify_rules.sender, notify_rules.to),
                   transport=transport)
        return "smtp"
    except Exception as exc:
        failures.append(f"smtp: {exc}")

    raise RuntimeError("no notification channel succeeded - " + "; ".join(failures))


def send_email(subject: str, body: str, config: SmtpConfig, transport=None) -> None:
    message = EmailMessage()
    message["Subject"] = subject
    message["From"] = config.sender
    message["To"] = config.to
    message["Auto-Submitted"] = "auto-generated"
    message.set_content(body)

    # An implicit-SSL connection is already encrypted; calling starttls() on it
    # is a protocol error, not a no-op. Pick the class and the handshake
    # together so the two can never disagree.
    if transport is not None:
        smtp_class = transport
    else:
        smtp_class = smtplib.SMTP_SSL if config.use_ssl else smtplib.SMTP
    with smtp_class(config.host, config.port, timeout=30) as smtp:
        if not config.use_ssl:
            smtp.starttls()
        smtp.login(config.user, config.password)
        smtp.send_message(message)
