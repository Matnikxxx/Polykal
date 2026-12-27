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
    # True when priced with the conservative upper-bound rate.
    bounded: bool = False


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
        per_series = self.config.kalshi.per_series_taker_rate

        if series:
            # Event tickers look like SERIES-DATE; rates are keyed by series.
            prefix = series.split("-")[0]
            if series in per_series:
                rate = per_series[series]
            elif prefix in per_series:
                rate = per_series[prefix]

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
        fee_rate: Decimal | None = None,
    ) -> FeeEstimate:
        if fee_rate is not None:
            # Rate published on the market (docs: fee = C x rate x p x (1 - p),
            # rounded to 5 decimals).
            p = max(D(0), min(D(1), D(price)))
            amount = (D(fee_rate) * D(contracts) * p * (D(1) - p)).quantize(D("0.00001"))
            return FeeEstimate(
                amount=amount + self.config.polymarket.gas_cost_per_trade,
                reliable=True,
                reason=f"Polymarket market fee rate {fee_rate}",
            )
        bounded = False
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
            if (
                not reliable
                and self.config.polymarket.unverified_fee_policy == "upper_bound"
            ):
                rate = max(rate, self.config.polymarket.unverified_upper_bound_rate)
                reliable = True
                bounded = True
                reason = (
                    "Polymarket fee unverified; priced at the configured "
                    f"upper-bound rate {rate}"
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
            bounded=bounded,
        )

    def taker_fee(
        self,
        venue,
        contracts: int,
        price: Decimal,
        *,
        series: str | None = None,
        category: str | None = None,
        fee_rate: Decimal | None = None,
    ) -> FeeEstimate:
        """Taker fee for either venue; used for buys and sells alike."""
        from ..core.models import Venue

        if contracts <= 0:
            return FeeEstimate(amount=D(0), reliable=True, reason="No contracts")
        if venue is Venue.KALSHI:
            return self.kalshi_taker_fee(contracts, price, series)
        return self.polymarket_taker_fee(contracts, price, category, fee_rate)
