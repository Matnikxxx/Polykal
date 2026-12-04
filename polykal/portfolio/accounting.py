from __future__ import annotations

from ..core.models import Opportunity, TradeResult
from ..core.money import D
from ..database.repository import Repository


class PortfolioAccounting:
    def __init__(self, repository: Repository) -> None:
        self.repository = repository

    def record(
        self,
        opportunity: Opportunity,
        trade: TradeResult,
    ) -> None:
        existing = self.repository.db.query_one(
            "SELECT 1 FROM trades WHERE trade_id = ?",
            (trade.trade_id,),
        )

        if existing:
            return

        previous_cash = self.repository.cash_balance()
        new_cash = previous_cash - trade.cash_out

        self.repository.save_trade(trade)
        self.repository.set_kv("cash_balance", str(new_cash))

        self.repository.db.execute(
            """
            INSERT INTO ledger(
                entry_type, reference_id, amount,
                balance_after, created_at, note
            )
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                "paper_trade_cost",
                trade.trade_id,
                str(-trade.cash_out),
                str(new_cash),
                trade.created_at.isoformat(),
                "Simulated paper fills; no real money moved",
            ),
        )

        position_qty = max(
            trade.hedged_qty,
            trade.unhedged_qty,
        )

        if position_qty > 0:
            capital_at_risk = trade.cash_out

            self.repository.open_position(
                position_id=f"position-{trade.trade_id}",
                opportunity=opportunity,
                qty=position_qty,
                capital_at_risk=capital_at_risk,
                payload={
                    "trade_id": trade.trade_id,
                    "trade_status": trade.status,
                    "paper_only": True,
                    "hedged_qty": trade.hedged_qty,
                    "unhedged_qty": trade.unhedged_qty,
                },
            )

            if trade.status != "hedged":
                self.repository.db.execute(
                    """
                    UPDATE positions
                    SET status = ?
                    WHERE position_id = ?
                    """,
                    (
                        trade.status,
                        f"position-{trade.trade_id}",
                    ),
                )

        exposure = self.repository.active_exposure()
        equity = new_cash + exposure
        high_water = D(
            self.repository.get_kv(
                "high_water_mark",
                str(equity),
            )
        )

        if equity > high_water:
            self.repository.set_kv(
                "high_water_mark",
                str(equity),
            )