# Changelog

## Unreleased

- Stock moves: a ledgered equity alerts on an unusual move, up or down, judged against its own history raw and in excess of a benchmark - the same `move` trigger as the coins'. Thresholds in a new top-level `moves:` block in `rules.yml`; a ledger may set its own `benchmark:`.
- `move` is an `accepted:` kind, for equities and coins alike.
- Move horizons start at the last close on or before their start date, so a weekday-only history measures Monday from Friday. Coin histories, which have every day, are unaffected.
- Daily closes are dated in the exchange's own time, so a listing east of UTC (an ASX bar opens 23:00 UTC the day before) is no longer a day early.
- The move replay (`python -m portfolio_ledger.moves`) takes an equity ticker too.

### Upgrading from 0.3.0

- A book holding ledgered equities must add a top-level `moves:` block to `rules.yml`, or `moves: null`; without either the scan exits 2. The sample shows the keys.
- Each ledgered equity costs one daily-history lookup a night, plus one per distinct benchmark.

## 0.3.0

- One firing rule for every trigger with a level: reported when it starts, again only `renotify_pct` worse. Sub-scale, concentration, take-profit, `crypto_weight` and the loan health factor used to repeat every run.
- `rearm_pct` in `triggers`: a latch clears only once the condition has recovered that far past its threshold. Default 0, the old behaviour.
- Ledger `accepted:` maps a trigger kind to a date; the scan is silent on it until then and reports it again the day after.
- Fix: a stale thesis was reported every other scan, because the check read the previous run's triggers instead of its evidence. It is now reported once per `stale_after` date.
- An unpriced day carries the previous latches forward instead of clearing them.
- Health factor: alerts again each `holdings.health_factor_step` lower (default 0.1, from `renotify_pct`), and every run below the optional `holdings.critical_health_factor`.

### Upgrading from 0.2.0

- Add `rearm_pct` to `triggers` (the sample uses 5); without it a latch still clears the first day it is clear.
- The first 0.3.0 run reports each standing sub-scale, concentration, take-profit and health-factor condition once more, as new, because 0.2.0 kept no memory for them.
- A health-factor breach that does not get worse is now reported once; it repeats 0.1 lower, or every run under `critical_health_factor` if you set one.

## 0.2.0

- Take-profit: a ledger `target` fires a `take_profit` alert while price is at or above it.
- Declared-holdings loans: a `loans:` block nets debt out of NAV and alerts on the health factor.
- Coin moves: a ledgered declared coin alerts on an unusual move, raw and against a benchmark.
- Stock splits: prices and peaks are restated across a split, and the alert gives the new levels.

### Upgrading from 0.1.0

- An existing ledger `target` now fires `take_profit` every night while price is at or above it, until the target moves.
- A `"<="` target, which 0.1.0 accepted, now stops the scan with an error.
- A declared loan requires `holdings.min_health_factor`, and a ledgered declared coin requires `holdings.moves`; set each to a number or null.
- `state/splits.json` is created on the first run, and split tracking starts from that run.

## 0.1.0

Initial release.
