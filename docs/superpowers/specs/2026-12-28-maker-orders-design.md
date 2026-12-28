# Paper test of waiting (maker) orders on Polymarket

## Why
Taker arbs after fees are rare (1 trade in 22 h). Polymarket charges no fee to resting
(maker) orders. This test measures, cautiously, whether resting a Polymarket bid and
hedging on Kalshi when it fills would earn. Paper only.

## Approaches
- **Chosen: maker on Polymarket, taker on Kalshi.** Saves the Polymarket fee and one tick.
- Maker on both venues: two uncertain fills; unhedged risk too high to judge in paper.
- Maker on Kalshi: Kalshi charges makers too; smaller gain.

## Rules (approved by the user)
1. Each scan, for each priced pair and each direction, price a resting Polymarket bid at
   best ask - 1 tick, fee 0 (gas still charged), with an immediate Kalshi taker hedge. Rest
   it when that passes the normal edge, size and risk checks. One order per pair.
2. Fill only when a book fetched after the order was placed shows asks at or below our
   price (that cannot coexist with a resting bid). Fill qty = ask size at <= our price,
   minus the liquidity haircut, capped at the order qty.
3. On fill, the Polymarket leg is booked at our price; the Kalshi leg is bought live
   through the normal executor (second-leg cap, recovery).
4. Each scan, re-price or cancel orders that no longer qualify. Total resting cost never
   exceeds cash. Existing entry blocks (held pair, cooldown, venue health) apply.
5. Report: orders placed / filled / cancelled and P&L of maker trades, separate from taker.

Cautious on purpose: misses fills between snapshots; no rebates.
Config: `maker.enabled` (default true). Instant-buy path unchanged.
