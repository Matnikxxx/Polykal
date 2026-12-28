# Paper Maker-Order Test Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Rest paper Polymarket bids (no fee), fill them only on trade-through evidence, hedge on Kalshi live, report the results separately.

**Architecture:** New `polykal/execution/maker.py` holds resting orders and decides post/re-price/cancel/fill from each scan's books. It prices a candidate by running the existing `ArbitrageEngine.evaluate` on a synthetic one-level Polymarket ask at our bid with `fee_rate=0`. A fill goes through `PaperExecutor.execute(..., maker_leg=...)`, which books the maker leg at our price and runs the normal Kalshi second leg and recovery.

**Tech Stack:** Python 3.11+, Pydantic v2, Decimal, pytest-asyncio.

**Spec:** `docs/superpowers/specs/2026-12-28-maker-orders-design.md`

## Global Constraints
- Paper only: no real orders, no signing.
- Instant-buy (taker) path unchanged.
- Maker price = Polymarket best ask - `TICK` (0.01). Maker fee 0; gas still charged.
- Fill only from a book with `fetched_at` > order `posted_at` whose asks at <= our price exist. Fill qty = floor(sum of those ask sizes x (1 - `arbitrage.liquidity_haircut_pct`)), capped at the order qty.
- One resting order per match. Sum of resting `capital_required` <= portfolio cash.
- Maker trades' opportunity label starts with `"MAKER "`.
- Config `maker.enabled: true` (default yaml), `maker.max_orders: 50`.

## Review Focus
- An order placed in this scan must not fill from a book fetched before it was placed (test in Task 2).
- A Polymarket book with no asks must cancel, not fill or crash (Task 2).
- When the Kalshi hedge price moved against us at fill, the hedge cap and recovery run, and the loss is booked (Task 1).
- A pair already held or in cooldown gets no resting order (Task 2).
- Resting orders whose total would exceed cash are not placed (Task 2).

---

### Task 1: Executor books a maker leg

**Files:** Modify `polykal/execution/paper.py`; Test `tests/test_execution.py` (or the existing executor test file).

**Interfaces:**
- Produces: `PaperExecutor.execute(opportunity, approved_qty, books, book_provider=None, recovery=None, maker_leg: str | None = None)`. `maker_leg` in `{"a", "b"}`: that leg leads and is filled at its quote's `vwap` for `approved_qty`, `status="filled"`, `fees` = Polymarket gas, `purpose="entry"`, reason `"Simulated maker fill"`, with no perturbation and no rejection roll.

- [ ] Test `test_maker_leg_fills_at_its_price_without_fee`: maker leg filled at quote vwap, fee == gas, other leg bought from book; trade hedged.
- [ ] Test `test_maker_fill_with_moved_hedge_runs_recovery`: second-leg book asks above cap, leaving an imbalance that recovery handles; trade not "hedged".
- [ ] Implement; run `pytest -q`; commit.

### Task 2: Maker order book manager

**Files:** Create `polykal/execution/maker.py`; Modify `polykal/config/settings.py` (`MakerCfg(enabled: bool = False, max_orders: int = 50)`, `Settings.maker`), `config/default.yaml` (`maker: enabled: true, max_orders: 50`); Test `tests/test_maker.py`.

**Interfaces:**
- Produces: `@dataclass RestingOrder(match_id, direction, poly_side: Side, price: Decimal, qty: int, posted_at: datetime)`.
- Produces: `class MakerDesk(settings, arbitrage: ArbitrageEngine, clock)`, with:
  - `orders: dict[str, RestingOrder]`
  - `counts: Counter` (`posted`, `repriced`, `cancelled`, `filled`)
  - `fill(match_id, poly_book: OrderBook) -> int`: the trade-through rule; removes the order and returns the filled qty, 0 if none.
  - `candidate(decision, kalshi_m, poly_m, books) -> Opportunity | None`: synthetic ask at best ask - TICK, size 10**6, `poly_m.model_copy(update={"fee_rate": D(0)})`; the qualified opportunity whose Polymarket leg side matches, else None; label prefixed `"MAKER "`.
  - `fill_opportunity(decision, kalshi_m, poly_m, books, order, qty) -> Opportunity | None`: same pricing, synthetic size = qty, price = `order.price`, without the edge qualification (the order is already filled).
  - `rest(match_id, opp, approved_qty, cash_left: Decimal) -> bool`: places or re-prices; refuses past `max_orders` or when cost > cash_left.
  - `cancel(match_id)`
  - `reserved() -> Decimal`
- [ ] Tests: `test_fill_needs_a_later_book`, `test_fill_qty_is_haircut_ask_size`, `test_no_asks_cancels`, `test_candidate_uses_zero_fee_and_one_tick_below`, `test_rest_respects_cash_and_max_orders`.
- [ ] Implement; run `pytest -q`; commit.

### Task 3: Scanner wiring and report

**Files:** Modify `polykal/scanner.py`, `polykal/reporting.py`, `README.md`; Test `tests/test_scanner_session.py`.

**Interfaces:**
- Consumes: Task 1 `maker_leg`; Task 2 `MakerDesk`.
- In `_evaluate_match`, after books are fetched and when `maker.enabled`:
  1. If an order rests, call `fill()` with the Polymarket book of its side. On qty > 0, call `fill_opportunity()`, then `executor.execute(maker_leg=<poly leg name>)`, then `portfolio.record`; count `maker_filled`.
  2. Otherwise, or after that, if `_entry_blocked` returns a reason, cancel. Else call `candidate()`. If it passes `risk.evaluate`, `rest()` it with `cash - reserved()`; else cancel.
  3. `_due_pairs` keeps pairs with resting orders every scan, and the unchanged-books skip is bypassed for them.
- Report: a "Waiting orders" table: posted / filled / cancelled from the scans' discovery stats, plus maker trades (label `MAKER%`) count, fees, P&L, separate from instant trades; `summary["maker"]`.
- [ ] Test `test_maker_order_rests_then_fills_and_hedges`: a scripted pair. Scan 1 rests an order. Scan 2's book has an ask at our price, so it fills, hedges on Kalshi, records a trade labelled `MAKER`, and the report shows 1 filled.
- [ ] Implement; run `pytest -q`; update the README; commit, push, merge to main.
