"""The ledger: per-position decisions, and nothing else.

Facts (quantity, cost basis, market value, FX) come from IBKR on every run and
must never appear here - that is what makes ledger drift structurally
impossible.
"""
from __future__ import annotations

import datetime as dt
import re
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from pathlib import Path

import yaml

VALID_OPS = {"<=", ">="}
FACT_FIELDS = {"quantity", "cost_basis", "cost_price", "market_value", "nav", "fx_rate"}
REQUIRED = ("ticker", "currency", "theme", "conviction", "stale_after")
_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
_OR = re.compile(r"^\s*or\s+|\s+or\s*$")
# Trigger kinds a ledger may accept until a date. Staleness is not one:
# moving `stale_after` is already how a thesis review is acknowledged.
# Strings rather than imports from scan.py, which imports this module.
ACCEPTABLE = ("sub_scale", "concentration", "risk_limit", "tripwire", "take_profit", "move")


class LedgerError(Exception):
    pass


@dataclass(frozen=True)
class Limit:
    op: str
    value: Decimal

    def is_breached(self, price: Decimal) -> bool:
        return price <= self.value if self.op == "<=" else price >= self.value


@dataclass(frozen=True)
class StaleAfter:
    date: dt.date | None
    event: str | None

    def is_elapsed(self, today: dt.date) -> bool:
        """Only a date can elapse on a clock. An event is judged by a human."""
        return self.date is not None and today >= self.date


@dataclass(frozen=True)
class LedgerEntry:
    ticker: str
    currency: str
    theme: str
    conviction: int
    stop: Limit | None
    target: Limit | None
    stale_after: StaleAfter
    next_catalyst: str | None
    wiki: str | None
    thesis: str
    path: Path
    # Splits up to this date are already in `stop` and `target`. See splits.py.
    split_adjusted_through: dt.date | None = None
    # Trigger kind -> last day it is accepted. A decision to hold through a
    # condition, recorded where decisions live, so the scan stops repeating
    # what was already answered. It speaks again the day after.
    accepted: dict[str, dt.date] = field(default_factory=dict)
    # Quote symbol the move check measures this holding's excess against, in
    # place of the rules' default - a sector fund for a sector name, a local
    # index for a non-US listing. None: the rules' benchmark.
    benchmark: str | None = None

    def accepted_until(self, kind: str, today: dt.date) -> dt.date | None:
        until = self.accepted.get(kind)
        return until if until is not None and today <= until else None


def _split_frontmatter(text: str, path: Path) -> tuple[dict, str]:
    if not text.startswith("---"):
        raise LedgerError(f"{path}: file does not start with YAML frontmatter")
    parts = text.split("---", 2)
    if len(parts) < 3:
        raise LedgerError(f"{path}: unterminated YAML frontmatter")
    try:
        meta = yaml.safe_load(parts[1]) or {}
    except yaml.YAMLError as exc:
        raise LedgerError(f"{path}: invalid YAML frontmatter: {exc}") from exc
    if not isinstance(meta, dict):
        raise LedgerError(f"{path}: frontmatter is not a mapping")
    return meta, parts[2].strip()


def _limit(raw, path: Path, name: str) -> Limit | None:
    if raw is None:
        return None
    if not isinstance(raw, dict) or "op" not in raw or "value" not in raw:
        raise LedgerError(f"{path}: {name} must be a mapping with 'op' and 'value'")
    op = str(raw["op"])
    if op not in VALID_OPS:
        raise LedgerError(f"{path}: {name} operator {op!r} must be one of {sorted(VALID_OPS)}")
    try:
        return Limit(op=op, value=Decimal(str(raw["value"])))
    except InvalidOperation as exc:
        raise LedgerError(f"{path}: {name} value is not a number") from exc


def _target(raw, path: Path) -> Limit | None:
    # A take-profit level sits above the price. A "<=" target would be a
    # second stop under another name, and the scan would call it a gain.
    target = _limit(raw, path, "target")
    if target is not None and target.op != ">=":
        raise LedgerError(f"{path}: target operator must be '>=', got {target.op!r}")
    return target


def _stale_after(raw, path: Path) -> StaleAfter:
    text = "" if raw is None else str(raw).strip()
    if not text:
        raise LedgerError(f"{path}: stale_after must be a date, an event, or both")
    match = _DATE.search(text)
    if not match:
        return StaleAfter(date=None, event=text)
    try:
        date = dt.date.fromisoformat(match.group())
    except ValueError as exc:
        raise LedgerError(f"{path}: invalid date in stale_after: {match.group()!r}") from exc
    # str.strip(" or") would strip any of {' ','o','r'} from both ends, turning
    # "reorg" into "eorg". Remove a leading/trailing 'or' token instead.
    event = _OR.sub("", text.replace(match.group(), "", 1)).strip()
    return StaleAfter(date=date, event=event or None)


def _split_adjusted_through(raw, path: Path) -> dt.date | None:
    if raw is None:
        return None
    try:
        return dt.date.fromisoformat(str(raw))
    except ValueError as exc:
        raise LedgerError(f"{path}: split_adjusted_through is not a date: {raw!r}") from exc


def _benchmark(raw, path: Path) -> str | None:
    if raw is None:
        return None
    if not isinstance(raw, str) or not raw.strip():
        raise LedgerError(f"{path}: benchmark must be a quote symbol, got {raw!r}")
    return raw.strip()


def _accepted(raw, path: Path) -> dict[str, dt.date]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise LedgerError(f"{path}: accepted must map a trigger kind to a date")
    accepted = {}
    for kind, until in raw.items():
        if kind == "staleness":
            raise LedgerError(f"{path}: staleness is acknowledged by moving stale_after, "
                              "not by accepted")
        if kind not in ACCEPTABLE:
            raise LedgerError(f"{path}: accepted kind {kind!r} must be one of "
                              f"{list(ACCEPTABLE)}")
        # A date, never open-ended: an acceptance that cannot lapse is a
        # trigger switched off, and switching one off belongs in rules.yml.
        try:
            accepted[kind] = dt.date.fromisoformat(str(until))
        except ValueError as exc:
            raise LedgerError(f"{path}: accepted {kind} is not a date: {until!r}") from exc
    return accepted


def parse_entry(path: Path) -> LedgerEntry:
    meta, body = _split_frontmatter(path.read_text(), path)

    leaked = FACT_FIELDS & set(meta)
    if leaked:
        raise LedgerError(
            f"{path}: {sorted(leaked)} are facts, not decisions - they come from IBKR "
            "on every run and must not be stored in the ledger"
        )

    missing = [f for f in REQUIRED if f not in meta]
    if missing:
        raise LedgerError(f"{path}: missing required field(s): {missing}")

    raw_conviction = meta["conviction"]
    if isinstance(raw_conviction, bool) or not isinstance(raw_conviction, int):
        raise LedgerError(
            f"{path}: conviction must be an integer, not {type(raw_conviction).__name__}: {raw_conviction!r}"
        )
    conviction = raw_conviction
    if not 1 <= conviction <= 10:
        raise LedgerError(f"{path}: conviction {conviction} out of range 1-10")

    return LedgerEntry(
        ticker=str(meta["ticker"]),
        currency=str(meta["currency"]),
        theme=str(meta["theme"]),
        conviction=conviction,
        stop=_limit(meta.get("stop"), path, "stop"),
        target=_target(meta.get("target"), path),
        stale_after=_stale_after(meta.get("stale_after"), path),
        next_catalyst=meta.get("next_catalyst"),
        wiki=meta.get("wiki"),
        thesis=body,
        path=path,
        split_adjusted_through=_split_adjusted_through(
            meta.get("split_adjusted_through"), path),
        accepted=_accepted(meta.get("accepted"), path),
        benchmark=_benchmark(meta.get("benchmark"), path),
    )


def load_ledger(directory: Path) -> dict[str, LedgerEntry]:
    entries: dict[str, LedgerEntry] = {}
    for path in sorted(directory.glob("*.md")):
        entry = parse_entry(path)
        if entry.ticker in entries:
            raise LedgerError(f"{path}: duplicate ticker {entry.ticker}")
        entries[entry.ticker] = entry
    return entries
