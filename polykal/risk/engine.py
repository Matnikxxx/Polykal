from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal
from typing import Any

from ..config.settings import Settings
from ..core.clock import Clock, SystemClock
from ..core.logging_setup import log_event
from ..core.models import Opportunity
from ..core.money import D, floor_int
from ..database.repository import Repository
from ..portfolio.metrics import compute_metrics

log = logging.getLogger(__name__)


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

    def _account(self) -> dict[str, Any]:
        cx = self.repository.db.connect()
        try:
            return compute_metrics(cx)
        finally:
            cx.close()

    def _day_start_equity(self, fallback: Decimal) -> Decimal:
        today = self.clock.now().date().isoformat()
        row = self.repository.db.query_one(
            """
            SELECT equity FROM equity_snapshots
            WHERE substr(created_at, 1, 10) = ?
            ORDER BY id LIMIT 1
            """,
            (today,),
        )
        return D(row["equity"]) if row else fallback

    def evaluate(self, opportunity: Opportunity, reserved: Decimal = D(0)) -> RiskDecision:
        """reserved: cash held by resting paper bids; not available to spend."""
        risk = self.settings.risk
        account = self._account()
        equity: Decimal = account["equity"]
        cash: Decimal = account["cash"] - reserved
        initial: Decimal = account["initial_capital"] or self.settings.capital.starting_capital
        # Limits shrink with losses but never grow beyond starting capital.
        base = min(equity, initial) if equity > 0 else D(0)

        positions = self.repository.active_positions()
        exposure: Decimal = account["invested"] + reserved
        platform_exposure = {
            venue: D(stats.get("exposure", 0))
            for venue, stats in account["platforms"].items()
        }

        max_trade_capital = min(
            base * risk.max_risk_per_trade_pct, risk.max_capital_per_opportunity
        )
        max_total = base * risk.max_total_exposure_pct
        max_unhedged = base * risk.max_unhedged_exposure_pct
        max_daily_loss = base * risk.max_daily_loss_pct
        max_platform = base * risk.max_platform_exposure_pct

        high_water = D(self.repository.get_kv("high_water_mark", str(initial)))
        drawdown = (high_water - equity) / high_water if high_water > 0 else D(0)
        daily_pnl = equity - self._day_start_equity(equity)

        qty = opportunity.qty
        cpc = opportunity.capital_required / D(qty) if qty > 0 else D(0)
        leg_cost = {
            opportunity.leg_a.venue.value: opportunity.leg_a.gross_cost / D(qty) if qty else D(0),
            opportunity.leg_b.venue.value: opportunity.leg_b.gross_cost / D(qty) if qty else D(0),
        }

        def _by(limit: Decimal, per: Decimal) -> int:
            return floor_int(max(D(0), limit) / per) if per > 0 else 0

        limits = {
            "opportunity": qty,
            "max_position_contracts": risk.max_position_contracts,
            "trade_capital": _by(max_trade_capital, cpc),
            "cash": _by(cash, cpc),
            "total_exposure": _by(max_total - exposure, cpc),
        }
        for venue, per in leg_cost.items():
            limits[f"platform_{venue}"] = _by(
                max_platform - platform_exposure.get(venue, D(0)), per
            )
        approved_qty = max(0, min(limits.values()))

        # Profit at the approved size, scaled from the quoted opportunity.
        scaled_profit = (
            opportunity.net_profit * D(approved_qty) / D(qty) if qty > 0 else D(0)
        )
        slippage_pct = (
            opportunity.slippage_cost / opportunity.capital_required
            if opportunity.capital_required > 0
            else D(0)
        )

        since = (
            self.clock.now() - timedelta(seconds=risk.duplicate_cooldown_seconds)
        ).isoformat()
        duplicate = self.repository.duplicate_recent(
            opportunity.match_id, opportunity.direction, since
        )
        already_open = self.repository.has_active_position(opportunity.match_id)
        one_sided = self.repository.one_sided_since(
            (self.clock.now() - timedelta(hours=1)).isoformat()
        )

        metrics = {
            "cash": str(cash),
            "equity": str(equity),
            "capital_base": str(base),
            "active_positions": len(positions),
            "active_exposure": str(exposure),
            "platform_exposure": {k: str(v) for k, v in platform_exposure.items()},
            "maximum_trade_capital": str(max_trade_capital),
            "maximum_total_exposure": str(max_total),
            "maximum_platform_exposure": str(max_platform),
            "maximum_unhedged_exposure": str(max_unhedged),
            "current_unhedged_exposure": str(account["unhedged_exposure"]),
            "daily_pnl": str(daily_pnl),
            "maximum_daily_loss": str(max_daily_loss),
            "drawdown": str(drawdown),
            "quantity_limits": limits,
            "approved_qty": approved_qty,
            "scaled_net_profit": str(scaled_profit),
            "slippage_pct": str(slippage_pct),
            "cost_per_contract": str(cpc),
            "duplicate": duplicate,
            "already_open": already_open,
            "one_sided_last_hour": one_sided,
        }

        checks: list[tuple[bool, str]] = [
            (self.repository.get_kv("paper_stop", "0") == "1", "Emergency paper stop is enabled"),
            (not opportunity.qualified, "Opportunity is not qualified for execution"),
            (opportunity.max_book_age_s > risk.max_book_age_seconds, "Order-book data is stale"),
            (
                opportunity.max_spread is not None and opportunity.max_spread > risk.max_spread,
                f"Spread {opportunity.max_spread} exceeds {risk.max_spread}",
            ),
            (slippage_pct > risk.max_slippage_pct, f"Estimated slippage {slippage_pct:.4f} exceeds {risk.max_slippage_pct}"),
            (len(positions) >= risk.max_concurrent_positions, "Maximum simultaneous positions reached"),
            (already_open, "A position on this market pair is already open"),
            (duplicate, "Duplicate opportunity is inside the cooldown period"),
            (account["unhedged_exposure"] >= max_unhedged, "Maximum unhedged exposure reached"),
            (
                one_sided >= risk.max_one_sided_per_hour,
                f"Circuit breaker: {one_sided} one-sided entries in the last hour",
            ),
            (daily_pnl <= -max_daily_loss, "Maximum daily paper loss reached"),
            (drawdown >= risk.max_drawdown_pct, "Maximum drawdown reached"),
            (cash <= 0, "No paper cash is available"),
            (approved_qty < risk.min_contracts_per_trade, f"Risk-adjusted quantity {approved_qty} is below the minimum"),
            (scaled_profit < risk.min_net_profit, f"Net profit {scaled_profit:.4f} at approved size is below {risk.min_net_profit}"),
        ]
        reason = next((text for failed, text in checks if failed), "Approved")
        approved = reason == "Approved"

        self.repository.risk_decision(
            opportunity.opportunity_id, approved, reason, metrics
        )
        log_event(
            log,
            logging.INFO,
            f"Risk {'approved' if approved else 'rejected'} "
            f"{opportunity.opportunity_id}: {reason}",
            component="risk",
            opportunity_id=opportunity.opportunity_id,
            approved=approved,
            approved_qty=approved_qty if approved else 0,
        )
        return RiskDecision(
            approved=approved,
            approved_qty=approved_qty if approved else 0,
            reason=reason,
            metrics=metrics,
        )
