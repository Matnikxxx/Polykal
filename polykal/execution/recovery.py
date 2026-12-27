"""Recovery of unhedged and partially filled paper positions."""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from ..config.settings import Settings
from ..core.logging_setup import log_event
from ..core.models import OrderResult
from ..core.money import D
from ..orderbooks.book import TICK, quote_buy
from .paper import BookProvider, PaperExecutor, PositionState

log = logging.getLogger(__name__)


@dataclass
class RecoveryStep:
    attempt: int
    action: str  # complete | reduce | wait
    outcome: str  # filled | partial | failed | skipped | waiting
    qty: int
    reason: str
    order: OrderResult | None = None
    realized_pnl: Decimal = D(0)
    details: dict[str, Any] = field(default_factory=dict)

    @property
    def filled_qty(self) -> int:
        return self.order.filled_qty if self.order else 0

    def as_dict(self) -> dict[str, Any]:
        return {
            "attempt": self.attempt,
            "action": self.action,
            "outcome": self.outcome,
            "qty": self.qty,
            "filled_qty": self.filled_qty,
            "realized_pnl": str(self.realized_pnl),
            "reason": self.reason,
            "order_id": self.order.order_id if self.order else None,
            "details": self.details,
        }


class RecoveryManager:
    """Restores a hedge after unequal fills.

    complete: buy the short leg when the resulting pair still costs no more
              than payout + max_completion_loss_per_contract.
    reduce:   sell the excess of the long leg at the bid.
    Policy decides which actions are allowed before the recovery deadline;
    after it (force=True) both are allowed so exposure is never left to sit.
    """

    def __init__(self, settings: Settings, executor: PaperExecutor) -> None:
        self.settings = settings
        self.executor = executor

    def actions(self, force: bool) -> list[str]:
        policy = self.settings.recovery.policy
        if policy == "reduce":
            return ["reduce"]
        if force or policy == "auto":
            return ["complete", "reduce"]
        return ["complete"]  # complete, or wait while a later fill is awaited

    def completion_economics(
        self,
        state: PositionState,
        long_leg: str,
        quote_cost: Decimal,
        quote_qty: Decimal,
        fee: Decimal,
    ) -> tuple[bool, Decimal]:
        """Pair cost per contract if the short leg is bought now."""
        if quote_qty <= 0:
            return False, D(0)
        pair_cost = state.leg(long_leg).avg_cost + (quote_cost + fee) / quote_qty
        payout = self.settings.arbitrage.settlement_payout
        limit = payout + self.settings.recovery.max_completion_loss_per_contract
        return pair_cost <= limit, pair_cost

    async def recover(
        self,
        state: PositionState,
        books: BookProvider,
        *,
        force: bool = False,
        immediate: bool = True,
    ) -> list[RecoveryStep]:
        steps: list[RecoveryStep] = []
        policy = self.settings.recovery.policy

        if policy == "wait" and immediate and not force:
            steps.append(
                RecoveryStep(
                    attempt=0, action="wait", outcome="waiting",
                    qty=state.unhedged_qty,
                    reason="Policy 'wait': holding for a later fill until the "
                    "recovery timeout",
                )
            )
            return steps

        attempts = max(1, self.settings.execution.max_unwind_attempts)
        for attempt in range(1, attempts + 1):
            imbalance = state.a.qty - state.b.qty
            if imbalance == 0:
                break
            long_leg, short_leg = ("a", "b") if imbalance > 0 else ("b", "a")
            need = abs(imbalance)
            progressed = False

            for action in self.actions(force):
                if action == "complete":
                    step = await self._complete(state, books, attempt, long_leg, short_leg, need)
                else:
                    step = await self._reduce(state, books, attempt, long_leg, need)
                steps.append(step)
                log_event(
                    log,
                    logging.INFO if step.filled_qty else logging.WARNING,
                    f"Recovery {action} attempt {attempt}: {step.outcome} "
                    f"({step.filled_qty}/{need}) - {step.reason}",
                    component="recovery",
                    position_id=state.position_id,
                    action=action,
                    outcome=step.outcome,
                )
                if step.filled_qty > 0:
                    progressed = True
                    break
                if step.outcome != "skipped":
                    break  # an order was tried; retry on next attempt

            if not progressed and all(s.outcome == "skipped" for s in steps[-2:]):
                break  # nothing can be done with current liquidity

        return steps

    async def _complete(
        self,
        state: PositionState,
        books: BookProvider,
        attempt: int,
        long_leg: str,
        short_leg: str,
        need: int,
    ) -> RecoveryStep:
        leg = state.leg(short_leg)
        book = await books(leg.venue, leg.market_id, leg.side)
        if book is None or not book.asks:
            return RecoveryStep(attempt, "complete", "skipped", need, "No asks to complete the hedge")

        quote = quote_buy(book, need)
        filled = int(quote.filled_qty)
        if filled <= 0:
            return RecoveryStep(attempt, "complete", "skipped", need, "No executable depth")
        fee = self.executor.fees.taker_fee(
            leg.venue, filled, quote.vwap, series=leg.event_id, category=leg.category,
            fee_rate=leg.fee_rate,
        ).amount
        cost = quote.vwap * D(filled)
        ok, pair_cost = self.completion_economics(state, long_leg, cost, D(filled), fee)
        details = {"pair_cost": str(pair_cost), "quote_vwap": str(quote.vwap)}
        if not ok:
            return RecoveryStep(
                attempt, "complete", "skipped", need,
                f"Completing is uneconomic: pair cost {pair_cost:.4f}/contract",
                details=details,
            )

        latency = await self.executor.latency()
        order = self.executor.buy_leg(leg, book, need, "recovery_complete", latency)
        leg.apply(order)
        return RecoveryStep(
            attempt, "complete", order.status if order.filled_qty else "failed",
            need, order.reason, order=order, details=details,
        )

    async def _reduce(
        self,
        state: PositionState,
        books: BookProvider,
        attempt: int,
        long_leg: str,
        need: int,
    ) -> RecoveryStep:
        leg = state.leg(long_leg)
        book = await books(leg.venue, leg.market_id, leg.side)
        if book is None or not book.bids:
            return RecoveryStep(attempt, "reduce", "skipped", need, "No bids to sell the excess into")

        best_bid = book.bids[0].price
        limit = max(
            TICK,
            best_bid - D(self.settings.execution.unwind_extra_slippage_ticks) * TICK,
        )
        latency = await self.executor.latency()
        order = self.executor.simulate_order(
            book,
            action="sell",
            qty=need,
            limit_price=limit,
            purpose="recovery_reduce",
            leg=long_leg,
            venue=leg.venue,
            market_id=leg.market_id,
            side=leg.side,
            expected_price=best_bid,
            event_id=leg.event_id,
            category=leg.category,
            latency_ms=latency,
            fee_rate=leg.fee_rate,
        )
        pnl = leg.apply(order)
        return RecoveryStep(
            attempt, "reduce", order.status if order.filled_qty else "failed",
            need, order.reason, order=order, realized_pnl=pnl,
            details={"best_bid": str(best_bid), "limit": str(limit)},
        )
