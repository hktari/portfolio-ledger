"""Load config/rules.yml into frozen dataclasses with Decimal money.

PyYAML would give us floats for 0.04 and 0.5; we re-read every numeric field
from its string form so no float ever enters the system.
"""
import os
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path

import yaml

from portfolio_ledger.moves import MoveRules


def _env_or(key: str, fallback):
    """An env var when set and non-blank, else the config value."""
    value = os.environ.get(key, "").strip()
    return value or fallback


def _dec(value) -> Decimal:
    if value is None:
        raise ValueError("expected a number, got null")
    return Decimal(str(value))


@dataclass(frozen=True)
class SizingRules:
    target_count: int
    floor_mult: Decimal
    cap_mult: Decimal


@dataclass(frozen=True)
class TriggerRules:
    risk_limit_pct: Decimal
    trailing_pct: Decimal
    profit_target: Decimal | None
    # How much further a continuous condition must deteriorate before it is
    # worth saying again. Risk limit and the tripwires are edge-triggered, so
    # a position sitting at -38% reports once; this is what re-opens the
    # channel when -38% becomes -50%.
    renotify_pct: Decimal = Decimal("10")
    # How far a latched condition must recover past its own threshold before
    # the latch clears and the next breach counts as new. Without it a price
    # hovering around -25% or a stop reports every time it dips back under.
    # 0 keeps the old behaviour: the latch clears the first day it is clear.
    rearm_pct: Decimal = Decimal("0")


@dataclass(frozen=True)
class HarvestRules:
    unlock_nav_eur: Decimal
    target_monthly_eur: Decimal
    withdrawal_rate: Decimal


@dataclass(frozen=True)
class NotifyRules:
    # All three may come from rules.yml or from the environment (NOTIFY_FROM,
    # NOTIFY_TO, NOTIFY_RESEND_FROM); the environment wins. Nothing is
    # defaulted: an address nobody configured is never guessed at, and
    # delivery fails loudly instead.
    sender: str | None
    to: str | None
    # From address for the Resend (HTTPS) channel. Resend rejects any From
    # outside a domain verified on the account, and that domain is not the same
    # as the SMTP mailbox - hence a second field rather than reusing `sender`.
    # None disables the Resend channel rather than guessing at an address.
    resend_from: str | None = None


@dataclass(frozen=True)
class PriceRules:
    primary: str
    fallback_us: str


@dataclass(frozen=True)
class HoldingsRules:
    """Thresholds for positions declared outside IBKR.

    Sleeve-level only. Declared holdings get no per-position equity trigger:
    the -25% risk limit and trailing stop were calibrated for equities, and on
    crypto a -25% drawdown is an ordinary week.
    """
    # How stale a hand-kept quantity may get before the scan says so. This is
    # what substitutes for the structural no-drift guarantee the ledger rule
    # gives facts that come from IBKR on every run.
    stale_after_days: int
    # Share of total NAV the declared sleeve may reach. None disables the
    # check rather than defaulting to a number nobody chose.
    max_weight_pct: Decimal | None
    # Health factor below which a loan in holdings.yml alerts. None disables
    # the alert. Optional here because most books borrow nothing, so the flag
    # beside it records whether the key was written at all: run_scan refuses a
    # book with loans whose rules made no choice, null included.
    min_health_factor: Decimal | None = None
    min_health_factor_declared: bool = False
    # How far the health factor must fall below the level it last alerted at
    # before it alerts again. None: renotify_pct read as hundredths, so the
    # usual 10 means 0.1.
    health_factor_step: Decimal | None = None
    # Below this the health factor alerts every run, latch or not: close
    # enough to liquidation that a quiet night is not affordable. None: off.
    critical_health_factor: Decimal | None = None
    # When a ledgered declared holding's price move is out of the ordinary.
    # None disables the check; the flag records whether the key was written,
    # for the same reason as min_health_factor's: run_scan refuses a book that
    # ledgers a declared holding but made no choice here.
    moves: MoveRules | None = None
    moves_declared: bool = False


@dataclass(frozen=True)
class Rules:
    sizing: SizingRules
    triggers: TriggerRules
    harvest: HarvestRules
    notify: NotifyRules
    prices: PriceRules
    # None when the portfolio declares no holdings outside IBKR, which is the
    # normal case and must stay indistinguishable from how it behaved before.
    holdings: HoldingsRules | None = None
    # When a ledgered equity's price move is out of the ordinary. None
    # disables the check; the flag records whether the key was written at
    # all, because run_scan refuses a book holding ledgered equities whose
    # rules made no choice here, null included.
    moves: MoveRules | None = None
    moves_declared: bool = False


def _moves(raw) -> MoveRules | None:
    if raw is None:
        return None
    # Subscripted throughout: a moves block missing a key is a mistake, and a
    # default here would be a threshold decided in a module.
    return MoveRules(
        benchmark=str(raw["benchmark"]),
        lookback_days=int(raw["lookback_days"]),
        horizons_days=tuple(int(days) for days in raw["horizons_days"]),
        z_threshold=_dec(raw["z_threshold"]),
        min_move_pct=_dec(raw["min_move_pct"]),
    )


def load_rules(path: Path) -> Rules:
    raw = yaml.safe_load(path.read_text())
    t = raw["triggers"]
    notify = raw.get("notify") or {}
    raw_holdings = raw.get("holdings")
    holdings = None if raw_holdings is None else HoldingsRules(
        # Subscripted, not .get: a holdings block without this key is a
        # mistake, and defaulting would hardcode a threshold in a module.
        stale_after_days=int(raw_holdings["stale_after_days"]),
        # Subscripted, not .get: an omitted key must be loud. Defaulting to
        # "off" would be a threshold decided in a module, and this is the one
        # check that speaks to the size of a hand-kept sleeve. Disabling it
        # takes a deliberate `max_weight_pct: null`.
        max_weight_pct=(None if raw_holdings["max_weight_pct"] is None
                        else _dec(raw_holdings["max_weight_pct"])),
        min_health_factor=(None if raw_holdings.get("min_health_factor") is None
                           else _dec(raw_holdings["min_health_factor"])),
        min_health_factor_declared="min_health_factor" in raw_holdings,
        health_factor_step=(None if raw_holdings.get("health_factor_step") is None
                            else _dec(raw_holdings["health_factor_step"])),
        critical_health_factor=(None if raw_holdings.get("critical_health_factor") is None
                                else _dec(raw_holdings["critical_health_factor"])),
        moves=_moves(raw_holdings.get("moves")),
        moves_declared="moves" in raw_holdings,
    )
    if holdings is not None and holdings.critical_health_factor is not None:
        floor = holdings.min_health_factor
        if floor is None or holdings.critical_health_factor >= floor:
            raise ValueError(
                f"{path}: holdings.critical_health_factor "
                f"({holdings.critical_health_factor}) must sit below "
                f"holdings.min_health_factor ({floor})")
    if holdings is not None and holdings.health_factor_step is not None \
            and holdings.health_factor_step <= 0:
        raise ValueError(f"{path}: holdings.health_factor_step must be positive")
    return Rules(
        sizing=SizingRules(
            target_count=int(raw["sizing"]["target_count"]),
            floor_mult=_dec(raw["sizing"]["floor_mult"]),
            cap_mult=_dec(raw["sizing"]["cap_mult"]),
        ),
        triggers=TriggerRules(
            risk_limit_pct=_dec(t["risk_limit_pct"]),
            trailing_pct=_dec(t["trailing_pct"]),
            profit_target=None if t.get("profit_target") is None else _dec(t["profit_target"]),
            renotify_pct=_dec(t.get("renotify_pct", 10)),
            rearm_pct=_dec(t.get("rearm_pct", 0)),
        ),
        harvest=HarvestRules(
            unlock_nav_eur=_dec(raw["harvest"]["unlock_nav_eur"]),
            target_monthly_eur=_dec(raw["harvest"]["target_monthly_eur"]),
            withdrawal_rate=_dec(raw["harvest"]["withdrawal_rate"]),
        ),
        notify=NotifyRules(
            sender=_env_or("NOTIFY_FROM", notify.get("from")),
            to=_env_or("NOTIFY_TO", notify.get("to")),
            resend_from=_env_or("NOTIFY_RESEND_FROM", notify.get("resend_from")),
        ),
        prices=PriceRules(
            primary=raw["prices"]["primary"], fallback_us=raw["prices"]["fallback_us"]
        ),
        holdings=holdings,
        moves=_moves(raw.get("moves")),
        moves_declared="moves" in raw,
    )
