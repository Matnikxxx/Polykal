from __future__ import annotations

import hashlib
from datetime import datetime
from decimal import Decimal

from ..config.settings import Settings
from ..core.clock import Clock, SystemClock
from ..core.models import (
    LegQuote,
    MatchDecision,
    NormalizedMarket,
    OppStatus,
    Opportunity,
    OrderBook,
    Side,
    Venue,
)
from ..core.money import D
from ..orderbooks.book import executable_quantity, quote_buy
from .fees import FeeCalculator


class ArbitrageEngine:
    def __init__(
        self,
        settings: Settings,
        clock: Clock | None = None,
    ) -> None:
        self.settings = settings
        self.clock = clock or SystemClock()
        self.fees = FeeCalculator(settings.fees)

    @staticmethod
    def _opportunity_id(
        match_id: str,
        direction: str,
        created_at: datetime,
    ) -> str:
        payload = (
            f"{match_id}|{direction}|{created_at.isoformat()}".encode("utf-8")
        )
        return hashlib.sha256(payload).hexdigest()[:24]

    def _build(
        self,
        match: MatchDecision,
        direction: str,
        first_market: NormalizedMarket,
        first_book: OrderBook,
        second_market: NormalizedMarket,
        second_book: OrderBook,
    ) -> Opportunity | None:
        now = self.clock.now()

        maximum = self.settings.arbitrage.max_contracts_per_opportunity
        qty = executable_quantity(first_book, second_book, maximum)

        if qty <= 0:
            return None

        first_depth = quote_buy(first_book, qty)
        second_depth = quote_buy(second_book, qty)

        if not first_depth.complete or not second_depth.complete:
            return None

        if first_market.venue is Venue.KALSHI:
            first_fee = self.fees.kalshi_taker_fee(
                qty,
                first_depth.vwap,
                first_market.event_id,
            )
        else:
            first_fee = self.fees.polymarket_taker_fee(
                qty,
                first_depth.vwap,
                first_market.category,
            )

        if second_market.venue is Venue.KALSHI:
            second_fee = self.fees.kalshi_taker_fee(
                qty,
                second_depth.vwap,
                second_market.event_id,
            )
        else:
            second_fee = self.fees.polymarket_taker_fee(
                qty,
                second_depth.vwap,
                second_market.category,
            )

        leg_a = LegQuote(
            venue=first_market.venue,
            market_id=first_market.market_id,
            side=first_book.side,
            token=(
                first_market.yes_token
                if first_book.side is Side.YES
                else first_market.no_token
            ),
            qty=qty,
            gross_cost=first_depth.gross_cost,
            vwap=first_depth.vwap,
            fee=first_fee.amount,
            top_price=first_depth.top_price,
            levels_used=first_depth.levels_used,
            book_age_s=first_book.age_seconds(now),
        )

        leg_b = LegQuote(
            venue=second_market.venue,
            market_id=second_market.market_id,
            side=second_book.side,
            token=(
                second_market.yes_token
                if second_book.side is Side.YES
                else second_market.no_token
            ),
            qty=qty,
            gross_cost=second_depth.gross_cost,
            vwap=second_depth.vwap,
            fee=second_fee.amount,
            top_price=second_depth.top_price,
            levels_used=second_depth.levels_used,
            book_age_s=second_book.age_seconds(now),
        )

        gross_cost = first_depth.gross_cost + second_depth.gross_cost
        fees_total = first_fee.amount + second_fee.amount

        tick = D("0.01")
        slippage_allowance = (
            D(self.settings.arbitrage.slippage_buffer_ticks)
            * tick
            * D(qty)
            * D(2)
        )

        expected_payout = self.settings.arbitrage.settlement_payout * D(qty)
        capital_required = gross_cost + fees_total + slippage_allowance
        net_profit = expected_payout - capital_required
        net_edge_pct = (
            net_profit / capital_required
            if capital_required > 0
            else D("-1")
        )

        costs_reliable = first_fee.reliable and second_fee.reliable
        stale = max(leg_a.book_age_s, leg_b.book_age_s) > (
            self.settings.risk.max_book_age_seconds
        )
        enough_liquidity = qty >= (
            self.settings.risk.min_leg_liquidity_contracts
        )

        reasons: list[str] = []

        if not costs_reliable:
            reasons.append(
                "At least one venue fee is unverified; discovery only"
            )

        if stale:
            reasons.append("One or both order books are stale")

        if not enough_liquidity:
            reasons.append("Leg liquidity is below the configured minimum")

        if net_edge_pct < self.settings.arbitrage.min_net_edge_pct:
            reasons.append("Net edge is below the configured threshold")

        qualified = (
            costs_reliable
            and not stale
            and enough_liquidity
            and net_edge_pct >= self.settings.arbitrage.min_net_edge_pct
        )

        if qualified:
            status = OppStatus.EXECUTABLE
        elif not costs_reliable:
            status = OppStatus.ESTIMATED
        else:
            status = OppStatus.REJECTED

        label = (
            "YES Polymarket + NO Kalshi"
            if direction == "A"
            else "YES Kalshi + NO Polymarket"
        )

        return Opportunity(
            opportunity_id=self._opportunity_id(
                match.match_id,
                direction,
                now,
            ),
            match_id=match.match_id,
            direction=direction,
            label=label,
            qty=qty,
            leg_a=leg_a,
            leg_b=leg_b,
            combined_cost=gross_cost,
            cost_per_contract=gross_cost / D(qty),
            gross_edge_per_contract=(
                expected_payout - gross_cost
            ) / D(qty),
            fees_total=fees_total,
            slippage_allowance=slippage_allowance,
            expected_payout=expected_payout,
            net_profit=net_profit,
            capital_required=capital_required,
            net_edge_pct=net_edge_pct,
            qualified=qualified,
            status=status,
            reasons=reasons,
            confidence=match.confidence,
            max_book_age_s=max(leg_a.book_age_s, leg_b.book_age_s),
            created_at=now,
        )

    def evaluate(
        self,
        match: MatchDecision,
        kalshi: NormalizedMarket,
        polymarket: NormalizedMarket,
        books: dict[tuple[Venue, Side], OrderBook],
    ) -> list[Opportunity]:
        required = [
            (Venue.POLYMARKET, Side.YES),
            (Venue.POLYMARKET, Side.NO),
            (Venue.KALSHI, Side.YES),
            (Venue.KALSHI, Side.NO),
        ]

        if any(key not in books for key in required):
            return []

        opportunities: list[Opportunity] = []

        direction_a = self._build(
            match,
            "A",
            polymarket,
            books[(Venue.POLYMARKET, Side.YES)],
            kalshi,
            books[(Venue.KALSHI, Side.NO)],
        )

        if direction_a:
            opportunities.append(direction_a)

        direction_b = self._build(
            match,
            "B",
            kalshi,
            books[(Venue.KALSHI, Side.YES)],
            polymarket,
            books[(Venue.POLYMARKET, Side.NO)],
        )

        if direction_b:
            opportunities.append(direction_b)

        return opportunities