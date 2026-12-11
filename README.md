# PolyKal: Polymarket × Kalshi paper arbitrage scanner

**Paper trading only.** There is no live order path, no wallet signing, no deposits or
withdrawals. The HTTP client refuses every non-read request (`polykal/core/guard.py`).

## What it does each scan

1. **Open positions first.** Marks open legs at the current bid, retries recovery of
   unhedged exposure, and settles positions whose markets have resolved.
2. **Discovery.** Paginates every active market on Kalshi (`cursor`) and Polymarket
   (keyset `next_cursor`) with rate limiting, retries and backoff. Closed, expired,
   suspended, not-accepting and out-of-window markets are filtered and counted per reason.
   If pagination hits `max_pages`, a cursor stalls, or a provider fails, the scan is
   recorded as **partial**, never complete.
3. **Matching.** Titles are normalised (numbers, `$100k`, dates, synonyms such as BTC→bitcoin,
   above/below). Only pairs with nearby close times and shared terms are compared. A pair is
   auto-approved only when numeric terms, years, direction, expiry (≤12 h; crypto up/down
   ≤60 s) and strike all agree. A different resolution source lowers confidence instead
   of rejecting (`require_same_resolution_source`). Opposite wording (above vs below) is flagged as an
   *inverted* pair and sent to review. Short-duration crypto up/down markets match
   structurally (same asset, same window length, same close). Sports game winner markets
   match by league, both teams and game date (see *Sports* below). Ambiguous pairs (one
   market matching two) go to review. Every decision stores its reasons.
4. **Pricing.** For each approved pair both directions are priced (YES Poly + NO Kalshi,
   YES Kalshi + NO Poly; YES+YES / NO+NO for inverted pairs) by walking real order-book
   depth with a liquidity haircut. The quantity chosen is the one with the highest net
   profit that still clears `min_net_edge_pct` (default 0.5%). Reported per opportunity:
   combined cost, gross profit, fees, spread, depth slippage, liquidity, net profit, ROI,
   max executable quantity, required capital and remaining exposure.
5. **Risk.** Every limit below must pass; the rejection reason is stored.
6. **Paper execution.** Each leg is an IOC limit order filled against a perturbed copy of
   the real book (latency, price drift, disappearing liquidity, random rejection). The
   second leg uses a freshly fetched book. Partial and one-sided fills are recorded as such.
7. **Recovery.** An imbalance triggers the configured policy: complete the short leg when
   the pair still costs ≤ payout + `max_completion_loss_per_contract`, otherwise sell the
   excess of the long leg at the bid. `wait` holds until `recovery_timeout_seconds`, after
   which recovery is forced. Exposure is never discarded; stuck positions stay visible.
8. **Accounting.** Each trade, recovery and settlement is one SQLite transaction (cash,
   ledger, orders, fills, position legs). Equity = cash + market value; hedged pairs are
   valued at the $1 payout, unhedged excess at the last bid. The identity
   `equity = initial + realized + unrealized` is checked in reports.

## Run a session on GitHub Actions

1. Push this repository to GitHub (a private repository is recommended: see limitations).
2. Open **Actions → PolyKal Paper Session → Run workflow**.
3. Set the inputs (defaults in brackets) and press **Run workflow**:
   - `session_minutes` [30], 1–330
   - `scan_interval_seconds` [60], minimum 2: how often approved pairs are re-priced
   - `discovery_interval_seconds` [300]: how often all markets are re-downloaded and
     re-matched; price scans in between reuse the last match list
   - `collect_samples` [false]: save real sports market samples (see *Sports*)
   - `min_net_edge_pct` [0.005]
   - `max_capital_per_opportunity` [50]
   - `recovery_policy` [auto]: auto | complete | reduce | wait
   - `restore_state` [true]: `false` starts a brand-new paper account
4. To stop early press **Cancel workflow**. The session stops at a safe point, records
   the session and an equity snapshot, then the always-run steps build the dashboard and
   upload the state.
5. Download the `polykal-report-<run id>` artifact and open `reports/index.html`.
   `summary.json`, CSV files and `review_queue.yaml` are next to it. A short summary is
   also shown on the run page.

No secrets are needed: both venues' market data is public, and state is stored with the
built-in `GITHUB_TOKEN` (`actions: read` permission is already declared).

Only one session runs at a time (`concurrency` with `cancel-in-progress: false`). A second
run waits in the queue and starts from the first run's saved state.

## Speed

Discovery (downloading every market and matching) is slow, so it runs only every
`discovery_interval_seconds`. Between discoveries each scan re-prices the cached approved
pairs concurrently, with one Kalshi request per market for both sides. Expired pairs drop
out of the cache. Pre-game and live (in-play) markets are both scanned; set
`universe.include_live_events: false` to skip events that have started.

## Sports

Game winner (moneyline) markets for NBA, NFL, MLB and NHL are matched when both venues
name the same league, the same two teams and the same game date (US Eastern time).
- Kalshi: league and date from the `KX<LEAGUE>GAME-<YYMMMDD>` ticker, teams from the
  title, the YES team from `yes_sub_title` (or the ticker suffix).
- Polymarket: two named outcomes (e.g. `Lakers` / `Celtics`); the first outcome is treated
  as YES. League and date come from the slug, else from the close time.
- If both venues' YES team is the same the pair is *same* polarity, otherwise *inverted*.
- NBA, NHL and MLB are auto-approved (`sports.auto_approve_leagues`). NFL goes to review:
  a tie can settle differently per venue. Doubleheaders and two candidates for one game
  also go to review.
- Turn sports off with `universe.include_sports: false`.

The venue payload formats above were written from public documentation and could not be
checked against live data while building. Run the workflow once with
`collect_samples: true`: `reports/samples/summary.json` in the report artifact shows how
many sports markets were parsed and paired, with examples of any that were not.

## Reviewing matches

Pairs the matcher is unsure about are exported to `review_queue.yaml` in the format of
`config/mappings.yaml`. Copy an entry into `config/mappings.yaml`, set `approved: true`
(and `inverted: true` if Kalshi YES equals Polymarket NO), commit, and the next session
trades it. `approved: false` blocks a pair permanently.

Different resolution sources lower a match's confidence. If you have verified two sources settle
identically, add the pair to `config/source_equivalence.yaml`.

## Local use

```bash
pip install -r requirements.txt
```

```bash
python -m pytest -q
```

```bash
python app.py --once
```

```bash
streamlit run dashboard/app.py
```

`scripts/stop_scanner.py` requests a stop after the current scan;
`scripts/emergency_stop.py on|off` blocks all new paper trades.

## Configuration

All settings live in `config/default.yaml`, each with a comment. Key risk settings:
`max_risk_per_trade_pct`, `max_capital_per_opportunity`, `max_position_contracts`,
`max_concurrent_positions`, `max_total_exposure_pct`, `max_platform_exposure_pct`,
`max_unhedged_exposure_pct`, `min_net_profit`, `max_slippage_pct`, `max_spread`,
`max_book_age_seconds`, `max_daily_loss_pct`, `max_drawdown_pct`,
`recovery_timeout_seconds`. Starting capital ($1,000) applies only to a new account.

## Limitations

- **Polymarket fees.** The default `unverified_fee_policy: upper_bound` prices
  Polymarket legs at a conservative 10% symmetric rate unless you configure a verified
  per-category rate. Set `reject` to require verified fees only.
- **Equivalence is conservative.** Most cross-venue pairs land in review rather than
  auto-approval; that is deliberate. Crypto up/down markets on the two venues use
  different price sources (e.g. CF Benchmarks vs Chainlink), so they are rejected until
  you add a source equivalence.
- **Settlement** relies on each venue's public market result; if one venue never reports,
  the position stays open as awaiting settlement. A voided or postponed game that one
  venue settles 50/50 also stays open until you resolve it by hand.
- **Paper fills are simulated** from public books; real queue position, hidden liquidity
  and other traders are approximated, not observed.
- **State storage.** The account is a SQLite file kept as the `polykal-state` artifact
  (90-day retention). In a public repository, artifacts are downloadable by anyone with
  read access; they contain paper data only, no secrets. If no session runs for 90 days
  the state expires and the next session starts fresh. If the runner is lost outright
  (not cancelled), that session's changes are lost.
- **No live dashboard.** A GitHub runner is temporary; the dashboard is a static
  snapshot per session plus the local Streamlit app.
