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
   market matching two) go to review. With `matching.auto_approve_review: true` (the
   default) every other review pair is traded too, except pairs whose distinctive terms
   differ, doubleheaders and sports listed in `sports.review_sports`. Every decision stores
   its reasons.
4. **Pricing.** For each approved pair both directions are priced (YES Poly + NO Kalshi,
   YES Kalshi + NO Poly; YES+YES / NO+NO for inverted pairs) by walking real order-book
   depth with a liquidity haircut. The quantity chosen is the one with the highest net
   profit that still clears `min_net_edge_pct` (default 0.1%). Reported per opportunity:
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
   - `scan_interval_seconds` [5], minimum 2: how often approved pairs are re-priced
   - `discovery_interval_seconds` [30]: how often markets are re-read and re-matched in
     the background; price scans in between reuse the last match list
   - `collect_samples` [false]: save real sports market samples (see *Sports*)
   - `min_net_edge_pct` [0.001]
   - `max_capital_per_opportunity` [100]: one-off runs only; `keep_running` sessions use
     `risk.max_capital_per_opportunity` in `config/default.yaml`
   - `recovery_policy` [auto]: auto | complete | reduce | wait
   - `restore_state` [true]: `false` starts a brand-new paper account
   - `keep_running` [false]: when the session finishes, the run starts the next session
     with the same settings (restoring state), again and again. To stop, cancel the
     running session: a cancelled or failed run does not start another.
4. To stop early press **Cancel workflow**. The session stops at a safe point, records
   the session and an equity snapshot, then the always-run steps build the dashboard and
   upload the state.
5. Download the `polykal-report-<run id>` artifact and open `reports/index.html`.
   The **Trade size** table (Trades & orders tab, also on the run's summary page) shows
   what capped each trade: the $ cap per trade, order book depth, cash, or the total /
   per-site exposure limits, and how many trades filled in full. `fills.csv` has one row
   per trade.
   The **Waiting orders** section (same tab) is a paper test of maker orders
   (`maker.enabled`, off by default: in its first 4 sessions 9 of 11 fills lost money, about -$5.88, because Kalshi moved against us when our bid filled): a Polymarket bid rests one tick under the best ask
   and pays no fee. It counts as filled only when a later book shows sellers at or below
   the bid (that cannot happen on a real book while the bid rests), sized by those
   sellers minus the liquidity haircut. The Kalshi side is then bought at the live price
   with the normal cap and recovery. Fills between two book reads are missed and
   rebates are ignored, so the test undercounts. Waiting-order trades are labelled
   `MAKER` and their profit is shown apart from instant trades.
   `summary.json`, CSV files and `review_queue.yaml` are next to it. A short summary is
   also shown on the run page.

No secrets are needed: both venues' market data is public, and state is stored with the
built-in `GITHUB_TOKEN` (`actions: read` permission is already declared).

Only one session runs at a time (`concurrency` with `cancel-in-progress: false`). A second
run waits in the queue and starts from the first run's saved state.

## Speed

Measured live (December 2026, about 109k Kalshi and 80k Polymarket markets):

| Step | First time | Every refresh after |
|---|---|---|
| Read Kalshi | 30–55 s | about 2 s |
| Read Polymarket | about 13 s | about 13 s |
| Match | about 30–40 s | about 3 s |
| Price approved pairs (about 6,800 pairs with player props) | 100–180 s | 4–7 s |

The first scan comes about 1.5–3 minutes after start. In a live 6-minute run the gap
between scans was 6–15 s (median 9 s); it is longest while a background refresh runs.

- **Discovery** reads every open market in parallel time slices (by close time): Kalshi
  `/markets` with parlays excluded, Polymarket `/events/keyset` with 500 events per page.
  Kalshi throttles hard (HTTP 429 above about 3 large pages a second), so the full Kalshi
  read cannot go much faster. Between full reads (every
  `connectors.kalshi.full_refresh_seconds`, default 600) only Kalshi markets created
  since the last read are fetched (`min_created_ts`); markets past their close time are
  dropped.
- **Matching** is incremental: a Kalshi market whose details did not change keeps its
  previous result and is compared only with new or changed Polymarket markets. Sports
  games are looked up through a team-name index.
- **Background refresh.** After the first scan, discovery and matching re-run in the
  background every `discovery_interval_seconds`. Price scans never wait for them.
- **Price scans** start every `scan_interval_seconds` (default 5), counted start to
  start. A scan that takes longer than the interval is followed at once by the next.
- **Hot and cold pairs.** Pairs with no known price yet, pairs within
  `runtime.cold_pair_margin` (default 3%) of an arbitrage, and pairs with an open
  position are priced every scan. Pairs further away are priced every
  `runtime.cold_pair_every_scans` scans (default 4), in rotation.
- **Fast loop for crypto up/down.** Up/down pairs (a few dozen) are left out of the
  full scan and re-priced on their own loop every `runtime.updown_scan_interval_seconds`
  (default 1 s; 0 puts them back in the full scan).
- **Second-leg price cap.** After the first leg fills, the second leg is sent with a
  limit that keeps the pair's loss within `recovery.max_completion_loss_per_contract`
  (2¢) or within what selling the first leg back at its bid would lose, whichever is
  larger. If the price has moved past the cap, the order does not fill and recovery
  sells the first leg back.
- **Quick reject.** A pair whose two best asks already add up to the payout or more is
  dropped before any size or fee maths.
- **Held pairs skipped.** A pair with an open position, inside the duplicate cooldown, or
  on a venue whose book read failed in the last `risk.venue_failure_cooldown_seconds`
  (30 s) is neither re-checked nor saved again. This keeps the database small.
- **Thinner leg first.** With `execution.thinner_leg_first: true` the leg with less spare
  depth (available / needed) is bought first, so the leg most likely to miss is tried
  before money is committed to the other one.
- **Circuit breaker.** After `risk.max_one_sided_per_hour` (3) trades in the last hour
  whose first fills were one-sided, new entries stop until the hour rolls over.
- **Unchanged books.** A pair with no edge whose two order books have not changed since
  its last pricing is skipped.
- **Live re-check before every trade.** Scan prices come from one batch snapshot and can
  be seconds old. Before a paper trade both books are read again live and the
  opportunity is re-priced. It trades only if the same direction still passes every
  rule; otherwise it is counted as rejected (`gone_on_recheck`).
- Order books are fetched in batches: one Kalshi request per 100
  markets (`/markets/orderbooks`) and one Polymarket request per 500 (read-only
  `POST /books`). The Polymarket NO book is the mirror of the YES book, so one book per
  market is enough.
- Pre-game and live (in-play) markets are both scanned. Set
  `universe.include_live_events: false` to skip events that have started.

## Sports

Game winner (moneyline), spread and total (over/under) markets in every sport and league
both venues list are matched.
That includes soccer (EPL, La Liga, Bundesliga, Serie A, Ligue 1, Brasileirão, MLS,
Liga Portugal, UCL, UEL and more, men's and women's), tennis (ATP, WTA, Challenger, ITF),
basketball (NBA, WNBA, EuroLeague, NCAA and more), hockey, baseball, American football,
cricket and esports.

- **Kalshi.** Each outcome of a game is its own market (`KX…GAME-26DEC26AVLLEE-AVL`,
  `…-TIE`). The two participants come from the event's sibling markets; the date comes
  from the ticker. Spread events (`KX…SPREAD-…`, "Houston wins by over 8.5 points") and
  total events (`KX…TOTAL-…`, "Over 250.5 points") take their participants from the
  same game's winner event.
- **Polymarket.** Game events carry `sportsMarketType` (moneyline, spreads, totals, …),
  the team names, the line and the kickoff time. Two-way sports have one market with the two names as outcomes. Three-way
  sports (soccer) have a Yes/No market per team plus a draw market.
- **One game, many events.** Polymarket splits a soccer game into several events
  (winner, spreads, corners, halftime...). Markets are grouped by league, teams and
  kick-off time, so they still count as one game.
- **Sport check.** Each Kalshi league's Polymarket sport is learned from clean matches;
  a candidate from another sport with the same city names (NHL Vegas–Toronto vs Call of
  Duty FaZe–Toronto) is dropped. Kalshi first-half, quarter and period markets are never
  paired with full-game markets.
- **A pair needs all of:** the same two participants (names compared loosely, e.g.
  "Man City" = "Manchester City FC"; US leagues also map city to nickname), game dates
  within 1 day, the same market kind and the same YES outcome. Team-win pairs with
  team-win; draw pairs with draw. A game that can end in a draw on one venue but not the
  other is never paired. Spreads pair only on the same line and the same favoured team
  ("Hornets -2.5" = "Hornets wins by over 2.5"). Totals pair on the same line; Over vs
  Under pairs inverted.
- **Auto-approval.** Every matched game is auto-approved. List sports in
  `sports.review_sports` (e.g. `[KXNFL, nfl]`) to send them to review instead. Two
  candidate games between the same participants around the same date (doubleheaders)
  always go to review.
- **Player props** are OFF by default (`sports.player_props: false`): in paper sessions
  props won when the player played but every pair lost when the player sat out, and
  overall they lost money. When on (NBA, WNBA, NFL, college, soccer and other leagues both venues list):
  points, rebounds, assists, threes, steals, blocks, passing / receiving / rushing
  yards, receptions, passing touchdowns, anytime and 2+ touchdowns, and goals. Kalshi
  "Name: N+ points" is the same as Polymarket "Name: Points O/U N−0.5" Over. A prop pairs
  only with the same player (accents, punctuation and Jr/Sr/II/III ignored), the same
  stat, the same line and the same game. Polymarket yes/no touchdown and goal-scorer
  markets take their line from the market type (anytime = 0.5, 2+ = 1.5). A
  player who does not play is handled differently: Polymarket resolves No / Under, Kalshi
  pays YES a fixed "fair price" (its last traded price) and NO the rest. Such a pair can
  lose money. The bot settles Kalshi fair-price results at that value.
  Check the exact scope before relying on touchdown props: Polymarket's rules leave out defensive and special-teams
  touchdowns.
- **Game lines:** moneyline, spread, total and team total, plus first-half and
  first/second/third-quarter spreads and totals. A period market pairs only with the
  same period. College teams listed by nickname use the names in the title. Reserve,
  youth and women's sides ("Sporting CP B", "U21", "Arsenal Women") never pair with the
  senior side. When one name fits both teams of a game (Espanyol vs Barcelona), the
  same-named team is used. Leagues in `sports.exclude_sports` (default `[KXESOCCER]`,
  FIFA video-game soccer) are never traded. "St." at the
  end of a name means State; "Iowa" never pairs with "Iowa State".
- **Not matched yet:** corners, period moneylines, second half / fourth quarter and other
  game markets. They are
  downloaded but the two venues word them too differently to pair safely.
- **Name aliases:** teams the venues spell differently ("Bayern Munich" / "FC Bayern
  München", "NC St." / "North Carolina State", "Al Ahly" / "El Ahly") are listed in
  `_ALIASES` in `polykal/matching/sports.py`. Each entry was checked by hand; a team
  missing from that list stays unpaired rather than risk a wrong pair.
- Turn sports off with `universe.include_sports: false`.

`collect_samples: true` runs `scripts/sample_markets.py` before the session. Its
`reports/samples/summary.json` shows how many games were found on each venue, how many
were paired, and examples of the ones that were not.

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
To restart the drawdown peak from today's equity, set `risk.high_water_reset` to a new
value (a date works); the next session applies it once and remembers it.

## Limitations

- **Big gaps are blocked on purpose.** An edge above `arbitrage.max_net_edge_pct` (15%)
  is flagged as suspicious and not traded. Seen live: Polymarket priced a Czech league
  draw at 99% while Kalshi priced it at 23%. Gaps like that mean the venues disagree on
  the rules or on what happened (e.g. a moved or already-played game), not free money.
- **Real taker fees are on.** Kalshi: `0.07 × C × P × (1 − P)`, rounded up to the cent
  (`fees.kalshi.taker_rate`). Polymarket: `C × rate × P × (1 − P)` with the rate each
  market publishes in its `feeSchedule` (sports 0.05, many other categories 0.01,
  geopolitics 0), rounded to 5 decimals; `fees.polymarket.taker_rate` (0.05) applies only
  when a market publishes none. Maker rebates are not counted.
- **Auto-approving review pairs trades look-alikes.** `auto_approve_review: true` trades
  pairs the matcher was not sure about. Set it to `false` to trade only certain matches.
  Opportunities with a net edge above `max_net_edge_pct` (15%) are still rejected as
  suspicious, which catches most mismatched pairs.
- **Crypto up/down markets** settle on different price feeds (Kalshi CF Benchmarks,
  Polymarket Chainlink). On 900 recent 15-minute windows (BTC, ETH, XRP) the venues
  disagreed 8 times, all when the price barely moved; 6 of those lose both legs of the
  usual trade. These pairs therefore need `arbitrage.updown_min_net_edge_pct` (1%)
  instead of the normal 0.1% minimum edge.
- **Crypto up/down trading is off by default** (`arbitrage.updown_trading: false`). In
  live paper sessions both legs lost on 2 of 50 trades (SOL 57.6053 -> 57.6143 and XRP
  0.7482 -> 0.7483: Kalshi resolved Up, Polymarket Down), about 4%, which costs more than
  the 1-3% edge earns. Up/down pairs are still matched but not priced or traded. Set it
  to `true` to trade them again.
- **No up/down trade near the window close.** In the last
  `arbitrage.updown_min_seconds_to_close` seconds (default 300) of a window, prices jump
  too fast to buy both legs (seen live: Kalshi NO 27¢ to 38¢ within one second, four
  minutes before close). No new up/down trade is opened then.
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
