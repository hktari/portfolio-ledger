"""Resolve a portfolio name to its paths and its credential wiring.

A portfolio is a directory under `portfolios/` holding a `portfolio.yml`
manifest plus its own `config/`, `ledger/`, `state/` and `reviews/`. The
monitoring core needed almost nothing to support this: run_scan.main already
builds every path from one injected root, so pointing that root at a
per-portfolio directory leaves every other module untouched.

A directory without a manifest is not a portfolio. That is what keeps a
half-built folder out of a scheduled run.
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass
from pathlib import Path

import yaml

MANIFEST = "portfolio.yml"


class PortfolioError(Exception):
    pass


@dataclass(frozen=True)
class Portfolio:
    name: str
    root: Path
    enabled: bool
    # The *names* of the environment variables holding the Flex credentials,
    # never the values: secrets stay out of the repository, and naming them in
    # config rather than deriving them from the directory keeps the wiring
    # greppable and lets the existing book keep its current secret names.
    token_env: str
    query_id_env: str
    sheet_id: str | None


def _required(block, key: str, manifest: Path):
    """Fail loudly on a missing manifest key rather than propagating None."""
    if not isinstance(block, dict):
        raise PortfolioError(
            f"{manifest}: expected a mapping to read {key!r} from, got {block!r}"
        )
    value = block.get(key)
    if value is None:
        raise PortfolioError(f"{manifest}: missing required key {key!r}")
    return value


def _manifest_dirs(portfolios_dir: Path) -> list[Path]:
    if not portfolios_dir.is_dir():
        return []
    return sorted(
        (d for d in portfolios_dir.iterdir() if d.is_dir() and (d / MANIFEST).is_file()),
        key=lambda d: d.name,
    )


def load(portfolios_dir: Path, name: str) -> Portfolio:
    """The named portfolio, or PortfolioError.

    Raising rather than returning None is deliberate. With more than one book,
    a mis-typed name that resolved to an empty directory would scan no
    positions and report a clean, verified day for a book nobody looked at.
    """
    root = portfolios_dir / name
    manifest = root / MANIFEST
    if not manifest.is_file():
        available = ", ".join(d.name for d in _manifest_dirs(portfolios_dir)) or "none"
        raise PortfolioError(
            f"no portfolio {name!r}: {manifest} does not exist (available: {available})"
        )
    raw = yaml.safe_load(manifest.read_text()) or {}
    if not isinstance(raw, dict):
        raise PortfolioError(f"{manifest}: expected a mapping at the top level")
    ibkr = _required(raw, "ibkr", manifest)
    return Portfolio(
        name=name,
        root=root,
        # `enabled` is absent-is-an-error rather than defaulting to False: a
        # portfolio silently skipped because a key was forgotten is a monitor
        # that is off without anyone deciding to switch it off.
        enabled=bool(_required(raw, "enabled", manifest)),
        token_env=_required(ibkr, "token_env", manifest),
        query_id_env=_required(ibkr, "query_id_env", manifest),
        sheet_id=raw.get("sheet_id"),
    )


def discover(portfolios_dir: Path) -> list[Portfolio]:
    """Every portfolio, enabled or not, sorted by name.

    Deliberately does not filter on `enabled`. CI needs to distinguish
    "absent" from "present but disabled" so it can record the second in the
    heartbeat as a dated fact rather than an absence - a portfolio that has
    been switched off for weeks should be visible, not invisible.
    """
    return [load(portfolios_dir, d.name) for d in _manifest_dirs(portfolios_dir)]


def _main(argv=None) -> int:
    """List portfolios, for the CI workflow to loop over.

    Keeping the list in the repository rather than in the workflow YAML means
    adding a portfolio is one directory, not an edit in two places.
    """
    parser = argparse.ArgumentParser(description="List portfolios")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--enabled", action="store_true",
                      help="one enabled portfolio name per line")
    group.add_argument("--all", action="store_true",
                      help="'<name> enabled|disabled' per line")
    args = parser.parse_args(argv)
    for portfolio in discover(Path("portfolios")):
        if args.enabled:
            if portfolio.enabled:
                print(portfolio.name)
        else:
            print(f"{portfolio.name} {'enabled' if portfolio.enabled else 'disabled'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
