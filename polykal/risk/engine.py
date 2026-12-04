from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal
from typing import Any

from ..config.settings import Settings
from ..core.clock import Clock, SystemClock
from ..core.models import Opportunity
from ..core.money import D, floor_int
from ..database.repository import Repository


@dataclass(frozen=True)
class RiskDecision:
    approved: bool
    approved_qty: int
    reason: str
    metrics: dict[str, Any]


class RiskEngine:
    def __init__(
        self,
        settings: Settings,
        repository: Repository,
        clock: Clock | None = None,
    ) -> None:
        self.settings = settings
        self.repository = repository
        self.clock = clock or SystemClock()

    def _daily_realized_pnl(self) -> Decimal:
        today = self.clock.now().date().isoformat()

        rows = self.repository.db.query_all(
            """
            SELECT realized_pnl
            FROM trades
            WHERE substr(created_at, 1, 10) = ?
            """,
            (today,),
        )

        return sum((D(row["realized_pnl"]) for row in rows), D(0))

    def evaluate(self, opportunity: Opportunity) -> RiskDecision:
        capital = self.settings.capital.starting_capital
        cash = self.repository.cash_balance()
        positions = self.repository.active_positions()
        exposure = self.repository.active_exposure()
        daily_pnl = self._daily_realized_pnl()

        maximum_trade_capital = (
            capital * self.settings.risk.max_risk_per_trade_pct
        )
        maximum_total_exposure = (
            capital * self.settings.risk.max_total_exposure_pct
        )
        maximum_unhedged = (
            capital * self.settings.risk.max_unhedged_exposure_pct
        )
        maximum_daily_loss = (
            capital * self.settings.risk.max_daily_loss_pct
        )

        high_water = D(
            self.repository.get_kv(
                "high_water_mark",
                str(capital),
            )
        )
        current_equity = cash + exposure
        drawdown = (
            (high_water - current_equity) / high_water
            if high_water > 0
            else D(0)
        )

        cost_per_contract = (
            opportunity.capital_required / D(opportunity.qty)
            if opportunity.qty > 0
            else D(0)
        )

        quantity_by_trade_cap = (
            floor_int(maximum_trade_capital / cost_per_contract)
            if cost_per_contract > 0
            else 0
        )
        quantity_by_cash = (
            floor_int(cash / cost_per_contract)
            if cost_per_contract > 0
            else 0
        )
        quantity_by_exposure = (
            floor_int(
                max(D(0), maximum_total_exposure - exposure)
                / cost_per_contract
            )
            if cost_per_contract > 0
            else 0
        )

        approved_qty = min(
            opportunity.qty,
            quantity_by_trade_cap,
            quantity_by_cash,
            quantity_by_exposure,
        )

        since = (
            self.clock.now()
            - timedelta(
                seconds=self.settings.risk.duplicate_cooldown_seconds
            )
        ).isoformat()

        duplicate = self.repository.duplicate_recent(
            opportunity.match_id,
            opportunity.direction,
            since,
        )

        unhedged_exposure = sum(
            D(position["capital_at_risk"])
            for position in positions
            if position["status"] in {
                "unhedged",
                "partially_hedged",
            }
        )

        metrics = {
            "cash": str(cash),
            "capital": str(capital),
            "active_positions": len(positions),
            "active_exposure": str(exposure),
            "maximum_trade_capital": str(maximum_trade_capital),
            "maximum_total_exposure": str(maximum_total_exposure),
            "maximum_unhedged_exposure": str(maximum_unhedged),
            "current_unhedged_exposure": str(unhedged_exposure),
            "daily_realized_pnl": str(daily_pnl),
            "maximum_daily_loss": str(maximum_daily_loss),
            "drawdown": str(drawdown),
            "approved_qty": approved_qty,
            "cost_per_contract": str(cost_per_contract),
            "duplicate": duplicate,
        }

        reason = "Approved"

        if self.repository.get_kv("paper_stop", "0") == "1":
            reason = "Emergency paper stop is enabled"
        elif not opportunity.qualified:
            reason = "Opportunity is not qualified for execution"
        elif opportunity.max_book_age_s > (
            self.settings.risk.max_book_age_seconds
        ):
            reason = "Order-book data is stale"
        elif len(positions) >= self.settings.risk.max_concurrent_positions:
            reason = "Maximum simultaneous positions reached"
        elif duplicate:
            reason = "Duplicate opportunity is inside the cooldown period"
        elif unhedged_exposure >= maximum_unhedged:
            reason = "Maximum unhedged exposure reached"
        elif daily_pnl <= -maximum_daily_loss:
            reason = "Maximum daily paper loss reached"
        elif drawdown >= self.settings.risk.max_drawdown_pct:
            reason = "Maximum drawdown reached"
        elif approved_qty < self.settings.risk.min_contracts_per_trade:
            reason = "Risk-adjusted quantity is below one contract"
        elif cash <= 0:
            reason = "No paper cash is available"
        else:
            self.repository.risk_decision(
                opportunity.opportunity_id,
                True,
                reason,
                metrics,
            )
            return RiskDecision(
                approved=True,
                approved_qty=approved_qty,
                reason=reason,
                metrics=metrics,
            )

        self.repository.risk_decision(
            opportunity.opportunity_id,
            False,
            reason,
            metrics,
        )

        return RiskDecision(
            approved=False,
            approved_qty=0,
            reason=reason,
            metrics=metrics,
        )