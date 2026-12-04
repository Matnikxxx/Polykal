from __future__ import annotations

import asyncio
import hashlib
import random
from decimal import Decimal

from ..config.settings import Settings
from ..core.clock import Clock, SystemClock
from ..core.models import (
    FillRecord,
    LegQuote,
    Opportunity,
    OrderResult,
    TradeResult,
)
from ..core.money import D


class PaperExecutor:
    """Sequential paper-fill simulator. It contains no live order path."""

    def __init__(
        self,
        settings: Settings,
        clock: Clock | None = None,
    ) -> None:
        self.settings = settings
        self.clock = clock or SystemClock()
        self.random = random.Random(settings.execution.rng_seed)

    def _id(self, prefix: str, value: str) -> str:
        raw = (
            f"{prefix}|{value}|{self.clock.now().isoformat()}|"
            f"{self.random.random()}"
        ).encode("utf-8")
        return hashlib.sha256(raw).hexdigest()[:24]

    async def _latency(self) -> int:
        mean = self.settings.execution.latency_ms_mean
        jitter = self.settings.execution.latency_ms_jitter
        milliseconds = max(
            0,
            int(self.random.gauss(mean, max(1, jitter))),
        )
        await asyncio.sleep(milliseconds / 1000)
        return milliseconds

    def _simulate_leg(
        self,
        leg: LegQuote,
        approved_qty: int,
        leg_number: int,
    ) -> tuple[OrderResult, dict]:
        order_id = self._id(
            "paper-order",
            f"{leg.market_id}|{leg.side.value}|{leg_number}",
        )

        if self.random.random() < float(
            self.settings.execution.leg_failure_prob
        ):
            return (
                OrderResult(
                    order_id=order_id,
                    venue=leg.venue,
                    market_id=leg.market_id,
                    side=leg.side,
                    intent_qty=approved_qty,
                    filled_qty=0,
                    status="failed",
                    reason="Simulated leg failure",
                    requested_vwap=leg.vwap,
                    avg_price=D(0),
                    fees=D(0),
                    fills=[],
                ),
                {
                    "leg_number": leg_number,
                    "simulated_failure": True,
                    "drift_ticks": 0,
                    "fill_fraction": "0",
                },
            )

        minimum_fraction = float(
            self.settings.execution.partial_fill_floor_pct
        )
        liquidity_multiplier = max(
            0.0,
            1.0
            - float(self.settings.execution.liquidity_decay_pct)
            * self.random.random(),
        )

        fill_fraction = max(
            minimum_fraction,
            min(1.0, liquidity_multiplier),
        )

        filled_qty = min(
            approved_qty,
            max(0, int(approved_qty * fill_fraction)),
        )

        if filled_qty == 0 and approved_qty > 0:
            filled_qty = 1

        drift_ticks = self.random.gauss(
            0,
            float(self.settings.execution.price_drift_ticks_std),
        )
        tick = D("0.01")
        simulated_price = max(
            D("0.01"),
            min(
                D("0.99"),
                leg.vwap + D(str(drift_ticks)) * tick,
            ),
        )

        scaled_fee = (
            leg.fee * D(filled_qty) / D(leg.qty)
            if leg.qty > 0
            else D(0)
        )

        status = "filled" if filled_qty == approved_qty else "partial"

        fill = FillRecord(
            venue=leg.venue,
            market_id=leg.market_id,
            side=leg.side,
            price=simulated_price,
            qty=filled_qty,
            fee=scaled_fee,
            at=self.clock.now(),
        )

        return (
            OrderResult(
                order_id=order_id,
                venue=leg.venue,
                market_id=leg.market_id,
                side=leg.side,
                intent_qty=approved_qty,
                filled_qty=filled_qty,
                status=status,
                reason=(
                    "Simulated complete fill"
                    if status == "filled"
                    else "Simulated partial fill after liquidity decay"
                ),
                requested_vwap=leg.vwap,
                avg_price=simulated_price,
                fees=scaled_fee,
                fills=[fill],
            ),
            {
                "leg_number": leg_number,
                "simulated_failure": False,
                "drift_ticks": drift_ticks,
                "fill_fraction": str(fill_fraction),
            },
        )

    async def execute(
        self,
        opportunity: Opportunity,
        approved_qty: int,
    ) -> TradeResult:
        if approved_qty <= 0:
            raise ValueError("approved_qty must be positive")

        first_latency = await self._latency()
        first, first_audit = self._simulate_leg(
            opportunity.leg_a,
            approved_qty,
            1,
        )

        second_latency = await self._latency()
        second, second_audit = self._simulate_leg(
            opportunity.leg_b,
            approved_qty,
            2,
        )

        hedged_qty = min(first.filled_qty, second.filled_qty)
        unhedged_qty = abs(first.filled_qty - second.filled_qty)

        first_cost = first.avg_price * D(first.filled_qty)
        second_cost = second.avg_price * D(second.filled_qty)
        fees = first.fees + second.fees
        cash_out = first_cost + second_cost + fees

        expected_price_cost = (
            opportunity.leg_a.vwap * D(first.filled_qty)
            + opportunity.leg_b.vwap * D(second.filled_qty)
        )
        slippage = (
            first_cost
            + second_cost
            - expected_price_cost
        )

        recovery_attempts: list[dict] = []
        recovery_pnl = D(0)

        if unhedged_qty > 0:
            for attempt in range(
                1,
                self.settings.execution.max_unwind_attempts + 1,
            ):
                succeeded = self.random.random() >= float(
                    self.settings.execution.leg_failure_prob
                )

                recovery_attempts.append(
                    {
                        "attempt": attempt,
                        "succeeded": succeeded,
                        "unhedged_qty": unhedged_qty,
                    }
                )

                if succeeded:
                    unwind_cost = (
                        D(unhedged_qty)
                        * D(
                            self.settings.execution.unwind_extra_slippage_ticks
                        )
                        * D("0.01")
                    )
                    recovery_pnl -= unwind_cost
                    cash_out += unwind_cost
                    unhedged_qty = 0
                    break

        if hedged_qty == approved_qty and unhedged_qty == 0:
            status = "hedged"
            result = "Both paper legs filled"
        elif hedged_qty > 0 and unhedged_qty == 0:
            status = "partially_hedged"
            result = "Unequal paper fills were recovered"
        elif hedged_qty > 0:
            status = "partially_hedged"
            result = "Partial hedge remains after recovery attempts"
        elif unhedged_qty > 0:
            status = "unhedged"
            result = "One-sided paper exposure remains"
        else:
            status = "aborted"
            result = "Neither paper leg filled"

        theoretical_payout = D(hedged_qty)
        realized_pnl = (
            theoretical_payout
            - cash_out
            + recovery_pnl
        )

        trade_id = self._id(
            "paper-trade",
            opportunity.opportunity_id,
        )

        return TradeResult(
            trade_id=trade_id,
            opportunity_id=opportunity.opportunity_id,
            match_id=opportunity.match_id,
            status=status,
            result=result,
            legs=[first, second],
            hedged_qty=hedged_qty,
            unhedged_qty=unhedged_qty,
            cash_out=cash_out,
            fees=fees,
            slippage=slippage,
            realized_pnl=realized_pnl,
            audit={
                "paper_only": True,
                "approved_qty": approved_qty,
                "first_leg_latency_ms": first_latency,
                "second_leg_latency_ms": second_latency,
                "first_leg": first_audit,
                "second_leg": second_audit,
                "recovery_attempts": recovery_attempts,
            },
            created_at=self.clock.now(),
        )