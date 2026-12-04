from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from ..config.settings import FeesCfg
from ..core.money import D, round_up_cent


@dataclass(frozen=True)
class FeeEstimate:
    amount: Decimal
    reliable: bool
    reason: str


class FeeCalculator:
    def __init__(self, config: FeesCfg) -> None:
        self.config = config

    def kalshi_taker_fee(
        self,
        contracts: int,
        price: Decimal,
        series: str | None = None,
    ) -> FeeEstimate:
        rate = self.config.kalshi.taker_rate

        if series and series in self.config.kalshi.per_series_taker_rate:
            rate = self.config.kalshi.per_series_taker_rate[series]

        p = max(D(0), min(D(1), D(price)))
        raw = rate * D(contracts) * p * (D(1) - p)
        fee = round_up_cent(raw)

        settlement = (
            self.config.kalshi.settlement_fee_per_contract * D(contracts)
        )

        return FeeEstimate(
            amount=fee + settlement,
            reliable=True,
            reason="Kalshi configured taker-fee formula",
        )

    def polymarket_taker_fee(
        self,
        contracts: int,
        price: Decimal,
        category: str | None = None,
    ) -> FeeEstimate:
        configured_categories = self.config.polymarket.per_category_taker_rate
        category_key = category or ""

        if category_key in configured_categories:
            rate = configured_categories[category_key]
            reliable = True
            reason = f"Configured Polymarket fee for category {category_key}"
        else:
            rate = self.config.polymarket.taker_rate
            reliable = rate > 0
            reason = (
                "Default Polymarket rate is configured"
                if reliable
                else "Polymarket fee is zero and not verified for this category"
            )

        p = max(D(0), min(D(1), D(price)))

        if self.config.polymarket.fee_basis == "symmetric":
            raw = rate * D(contracts) * p * (D(1) - p)
        else:
            raw = rate * D(contracts) * p

        amount = raw + self.config.polymarket.gas_cost_per_trade

        return FeeEstimate(
            amount=amount,
            reliable=reliable,
            reason=reason,
        )