# Changelog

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
