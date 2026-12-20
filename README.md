# portfolio-ledger

The ledger and the alerts: a nightly, deterministic scan of an Interactive
Brokers portfolio against rules you wrote down and a ledger of the decisions
you made. Plain Python, no LLM, no broker login on the machine that runs it.

Every night it pulls your positions from the IBKR Flex Web Service, prices
them, checks each one against your rules and its ledger entry, writes the
evidence to `state/last_scan.json`, and e-mails you only when something needs
a decision.

**It never places orders.** It alerts. Decisions and execution are yours.

See [CHANGELOG.md](CHANGELOG.md) for release notes and upgrade steps.

## Every trigger

| Trigger | Fires when | Configured in |
|---|---|---|
| **Stop / trailing drop** | price breaches the stop in the ledger, or falls `trailing_pct` from the highest close *since you opened the position* | ledger `stop`, `rules.yml` `trailing_pct` |
| **Take-profit** | price reaches the ledger's `target`; repeats each night until the ledger answers it (trim, close, or hold and raise the target) | ledger `target` |
| **Risk limit** | P&L against your real cost basis passes `risk_limit_pct` | `rules.yml` |
| **No basis** | IBKR reports a zero cost basis (spinoff and bonus shares), so P&L cannot be computed | none; fix the basis at the broker |
| **Over cap** | a position grows past the cap band (`cap_mult` x NAV / `target_count`) | `rules.yml` `sizing` |
| **Under floor** | a position sits below the floor band (`floor_mult` x NAV / `target_count`) | `rules.yml` `sizing` |
| **Stale thesis** | the ledger's `stale_after` date has passed | ledger `stale_after` |
| **Unledgered** | a position is held but has no ledger file | add `ledger/<TICKER>.md` |
| **No price** | no source could price a position; it is never assumed fine | none; see [Prices](#prices) |
| **Declared-holdings weight** (`crypto_weight`) | positions declared outside IBKR pass `max_weight_pct` of gross NAV | `rules.yml` `holdings.max_weight_pct` |
| **Stale holdings** | the hand-kept `as_of` in `holdings.yml` is older than `stale_after_days` | `rules.yml` `holdings.stale_after_days` |
| **Loan health factor** (`health_factor`) | a declared loan's health factor falls below the floor; again each `health_factor_step` lower, and every run below `critical_health_factor` | `rules.yml` `holdings.min_health_factor`; see [Alerts](#alerts) |
| **Stock move** (`move`) | a ledgered equity moves unusually, up or down, against its own history, raw or in excess of a benchmark - the run that stops short of the target included | `rules.yml` `moves`, ledger `benchmark`; see [Alerts](#alerts) |
| **Coin move** (`move`) | a ledgered declared coin moves unusually against its own history, raw or in excess of a benchmark | `rules.yml` `holdings.moves`; see [Alerts](#alerts) |
| **Split restatement** (`split`) | a stock split was found and the scan restated the peak, stop and target for you | ledger `split_adjusted_through`; see [Stock splits](#stock-splits) |

Bands come from live NAV on every run, so they tighten as the portfolio grows.
Every trigger with a level follows one rule: it is reported when it starts,
and again only when it gets `renotify_pct` worse - not every night until you
act. That covers the stop, trailing, risk limit, over cap, under floor,
take-profit, `crypto_weight` and the loan health factor. The memory clears
only once the condition has recovered `rearm_pct` past its threshold, so a
price bobbing around a line is not news each time it dips back. A stale
thesis is reported once per `stale_after` date. Data gaps (no price, no
basis, unledgered) are reported every run.

When you have already answered a condition - holding a sub-scale position on
purpose, say - record it in the ledger with a date:

```yaml
accepted:
  sub_scale: 2027-01-27   # any of sub_scale, concentration, risk_limit, tripwire, take_profit, move
```

The scan stays silent on that kind until the date, keeps it in the evidence
(`<kind>_accepted_until`), and reports it again the day after if it still
holds. Staleness is acknowledged by moving `stale_after` instead.

A level is a reason to review the thesis, not a sell signal.

## The ledger stores decisions, never facts

`portfolios/<name>/ledger/<TICKER>.md` holds what you decided: the thesis,
the stop and target, conviction, when the thesis goes stale, and an
append-only log of decisions. `split_adjusted_through` records the ex-date of
the last split already written into `stop` and `target` (see
[Stock splits](#stock-splits)). Quantity, cost basis and market value come from IBKR on every run
and are **rejected** if you write them into a ledger file. Because facts are
never copied, the ledger cannot drift from the account.

```markdown
---
ticker: NASDAQ:XMEM
currency: USD
theme: Compute bottlenecks
conviction: 7            # 1-10
stop: { op: "<=", value: 160 }
target: null
stale_after: "2027-03-31" # a date, an event, or "2027-03-31 or Q4 earnings"
next_catalyst: "Q4 earnings"
split_adjusted_through: null  # ex-date of the last split already written into stop/target
---
## Thesis
Why you own it, in a sentence or two.

## Decisions
- 2026-02-03 · open · starter position, conviction 6
- 2026-05-12 · stop set 160 USD · -25% from the top-up price
```

## A quiet night comes with proof

Silence is a claim, so it is checked. A clean run exits 0 and prints
`clean [<name>]: 12 positions verified, nothing fired` only when every
position was priced and evaluated. `last_scan.json` carries one evidence row
per position - price, source, P&L, weight, band, distance from peak, and for a
suppressed trigger the level it last fired at - so a night with no e-mail is
an attributable result, not an absence. A data gap always breaks silence.

Exit codes: `0` clean and verified, `1` something fired, `2` the scan itself
failed (bad config, Flex error, books that do not reconcile, an empty
statement).

## Quickstart with the sample

The `portfolios/sample/` portfolio is entirely made up - invented companies,
invented tickers, invented numbers - and ships with a synthetic Flex statement
and a price file, so it runs offline:

```sh
uv sync
uv run pytest
uv run portfolio-ledger --portfolio sample \
  --flex-xml portfolios/sample/sample-flex.xml \
  --prices-json portfolios/sample/sample-prices.json \
  --no-email
```

The first run fires `tripwire` (XDRN, XBOT, XCHP), `risk_limit` (XBOT),
`staleness` (XLAB), `concentration` and `take_profit` (XGRD) and `sub_scale`
(XTNY). It writes the alert to `portfolios/sample/reviews/` and the evidence
to `portfolios/sample/state/`. The sample does not cover every trigger: the
loan, move, split and declared-holdings triggers are not in it.
Run it twice to see the latching: the second run reports nothing new.

`python -m portfolio_ledger` is the same command.

## Your own portfolio

1. Copy `portfolios/sample/` to `portfolios/<name>/`, delete the sample
   ledgers and `sample-*` files, set `enabled: true` in `portfolio.yml`, and
   name the two environment variables that will hold your Flex credentials.
2. Write `config/rules.yml` - your thresholds, your addresses.
3. Write one ledger file per position you hold.
4. Run `uv run portfolio-ledger --portfolio <name> --no-email` with the two
   credential variables set.

`--portfolio` is required on purpose: with more than one book, a default
means a run intended for one silently scans another.

### The IBKR Flex query

In IBKR Client Portal, create an **Activity Flex Query** and a **Flex Web
Service token**. Put the token and the query ID in the variables your
`portfolio.yml` names.

Include these sections:

- **Open Positions**, with both **Summary** and **Lot** levels of detail. The
  Summary row's open date is empty; only Lot rows say when you opened a
  position, and the trailing tripwire is anchored there. Without Lot rows it
  falls back to max(cost, today's price) for a new position.
  `last_scan.json`'s `open_date` field shows whether Lot rows arrive.
- **Net Asset Value (NAV) in Base** - every run reconciles the positions
  against its `stock` figure and refuses to continue if they disagree.
- **Conversion Rates**.

Two settings that break parsing if you get them wrong:

- **Dates must be ISO** (`yyyy-MM-dd` or `yyyyMMdd`).
- In the Trades section, **Symbol Summary, Asset Class and Orders must not
  be ticked**.

Every field is read through a guard, so a missing checkbox fails the run
loudly, naming the field, rather than yielding a silent `None`.

### Prices

Yahoo Finance first, Finnhub as a fallback for US listings when
`FINNHUB_API_KEY` is set. Exchange suffixes (ASX, KRX/KSE, LSE ETFs, Xetra)
are mapped, pence quotes are converted to pounds, and a quote in a different
currency than the holding (a US ADR answering for a foreign listing) is
treated as missing, not as a price. `--prices-json` replaces both with a local
file for offline runs.

### Alerts

Resend over HTTPS is tried first (`RESEND_API_KEY` plus `notify.resend_from`),
SMTP second (`SMTP_HOST`, `SMTP_PORT`, `SMTP_USER`, `SMTP_PASS`,
`SMTP_SECURITY`). Addresses come from `notify` in `rules.yml`, or from
`NOTIFY_FROM`, `NOTIFY_TO` and `NOTIFY_RESEND_FROM`, which win. Nothing is
defaulted: an unconfigured recipient or host fails the run.

Positions held outside IBKR (crypto on an exchange) can be declared in
`holdings.yml` - see `portfolios/sample/holdings.yml.example`. They count
toward NAV but no equity tripwire fires on them.

A `loans:` block in the same file declares debt secured on those coins. NAV is
net of it, `crypto_weight` is still measured on the gross sleeve, and the
health factor (threshold-weighted collateral over debt) is recomputed from live
prices every run. A `health_factor` alert fires below
`holdings.min_health_factor` in `rules.yml`, then again each time the factor
is `holdings.health_factor_step` lower than where it last alerted (unset, it
reads `renotify_pct` as hundredths, so 10 means 0.1). Below the optional
`holdings.critical_health_factor`, which must sit under the floor, it alerts
every run until the factor recovers. A book that declares a loan must
set that key, or set it to `null` to report the loan without alerting;
otherwise the run exits 2. The lender is just a label, and the liquidation
threshold per collateral asset is yours to declare. A repaid loan is deleted
from the file, never left at zero.

Every ledgered equity is judged by the `move` trigger against the top-level
`moves:` block in `rules.yml`:

```yaml
moves:
  benchmark: SPY          # the excess is measured against this quote symbol
  lookback_days: 365      # history that defines "ordinary"
  horizons_days: [1, 7, 30]
  z_threshold: 3          # standard deviations out...
  min_move_pct: 20        # ...and at least this big
```

Each horizon's move is judged against the stock's own moves over the same
horizon in the lookback, raw and in excess of the benchmark; it fires when
either reading clears both the z-score and the minimum size, labelled
`stock-specific` or `with the market`. Horizons are calendar days and a
window starts at the last close on or before its start date, so Monday's
1-day move is measured from Friday's close. A ledger may name its own
`benchmark:` - a sector fund for a sector name, a local index for a non-US
listing - in place of the default. A book holding ledgered equities must set
the block or write `moves: null`, otherwise the run exits 2. Once a move has
spoken it is quiet for the rest of the longest horizon unless it reverses or
goes `renotify_pct` further; `accepted: {move: <date>}` silences it until
the date. The numbers are your risk tolerance: replay before choosing them.

Give a declared coin a ledger (`ledger/CRYPTO-<SYMBOL>.md`) and it is opted
into the same `move` trigger: each horizon's price move is judged against the
coin's own history, raw and in excess of a benchmark symbol. It fires only
past both a z-score and a minimum size, thresholds under `holdings.moves` in
`rules.yml` (set them, or `null`, once any declared coin is ledgered, or the
run exits 2). Fired moves are appended to `state/moves.jsonl`. Replay the
history of either kind with `python -m portfolio_ledger.moves --portfolio <name>
--ticker <TICKER>` (`--root`, and `--prices-json` for a table with a `closes`
history per symbol).

### Stock splits

A split moves the price but not the stops, targets and peaks stored in
absolute terms, and the night after one the broker statement can still hold
the pre-split position. Left alone that reads as a crash. Splits are found
from Yahoo (a `--prices-json` table can list them under `"splits"`:
`[{"ex_date": "2026-11-19", "ratio": "8"}]`, new shares per old) and
restated in `portfolio_ledger/splits.py`:

- the peak is scaled once, tracked in `state/splits.json`;
- a pre-split position is restated to the quote's side of the split;
- the ledger's `stop` and `target` are scaled in memory only, because the
  ledger is hand-kept and the workflow commits nothing outside `state/` and
  `reviews/`.

One `split` alert gives the new levels. Write them into the ledger with
`split_adjusted_through: <ex-date>` and the in-memory scaling stops. Tracking
starts the first time a ticker is seen, so a split is only caught if that
ticker was scanned before it happened.

## GitHub Actions

- `validate.yml` runs the tests, the sample end to end, and parses every
  ledger on each push.
- `daily-scan.yml` runs at 21:30 UTC on weekdays (after the US close in both
  DST regimes) over every portfolio with `enabled: true`, commits the state and
  a heartbeat (GitHub disables schedules after 60 days without activity), and
  opens an issue for each portfolio that fired or failed. It does nothing
  until you set the repository variable `PORTFOLIO_SCAN_ENABLED=true`.

Run it from a **private** copy: your ledgers and scan state are committed
there. The public `.gitignore` ignores everything under `portfolios/` except
the sample, and all scan output; remove those lines in your private copy. The
downloaded Flex XML is never committed. Secrets are referenced only by name:
`IBKR_FLEX_TOKEN`, `IBKR_FLEX_QUERY_ID` (one pair per portfolio, as its
`portfolio.yml` names them), `FINNHUB_API_KEY`, `RESEND_API_KEY`, the `SMTP_*`
variables and the optional `NOTIFY_*` overrides.

## Paid companion

There is also a paid companion: a Claude Code setup prompt,
skills for research ingest, reviews and order drafting, a guided IBKR setup,
and support. https://tech.bostjankamnik.com/portfolio-manager

## Not investment advice

This is software that compares numbers you supply against thresholds you
choose. It does not tell you what to buy or sell, and nothing in it - the
sample included - is a recommendation. The sample companies do not exist.

## License

MIT. See `LICENSE`.
