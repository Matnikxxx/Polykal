"""PolyKal paper-only arbitrage system."""
from __future__ import annotations

import hashlib
from dataclasses import dataclass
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
from ..orderbooks.book import (
    DepthQuote,
    available_quantity,
    depth_breakpoints,
    quote_buy,
    validate_book,
)
from .fees import FeeCalculator, FeeEstimate

TICK = D("0.01")


@dataclass(frozen=True)
class _Sized:
    qty: int
    first: DepthQuote
    second: DepthQuote
    first_fee: FeeEstimate
    second_fee: FeeEstimate
    gross_cost: Decimal
    fees: Decimal
    slippage_allowance: Decimal
    capital: Decimal
    payout: Decimal
    net_profit: Decimal
    edge: Decimal


def direction_legs(
    direction: str,
    polarity: str,
) -> tuple[tuple[Venue, Side], tuple[Venue, Side], str]:
    """Return (first leg, second leg, label) for a direction.

    Each pair pays exactly one settlement payout whatever the outcome:
    same polarity  -> YES on one venue + NO on the other;
    inverted       -> Kalshi YES == Polymarket NO, so YES+YES or NO+NO.
    """
    if polarity == "inverted":
        if direction == "A":
            return (
                (Venue.POLYMARKET, Side.YES),
                (Venue.KALSHI, Side.YES),
                "YES Polymarket + YES Kalshi (inverted contracts)",
            )
        return (
            (Venue.KALSHI, Side.NO),
            (Venue.POLYMARKET, Side.NO),
            "NO Kalshi + NO Polymarket (inverted contracts)",
        )
    if direction == "A":
        return (
            (Venue.POLYMARKET, Side.YES),
            (Venue.KALSHI, Side.NO),
            "YES Polymarket + NO Kalshi",
        )
    return (
        (Venue.KALSHI, Side.YES),
        (Venue.POLYMARKET, Side.NO),
        "YES Kalshi + NO Polymarket",
    )


class ArbitrageEngine:
    buffered_legs = 2  # legs that can slip; a resting maker leg cannot

    def __init__(
        self,
        settings: Settings,
        clock: Clock | None = None,
    ) -> None:
        self.settings = settings
        self.clock = clock or SystemClock()
        self.fees = FeeCalculator(settings.fees)

    @property
    def available_fraction(self) -> Decimal:
        haircut = self.settings.arbitrage.liquidity_haircut_pct
        return max(D(0), D(1) - haircut)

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

    def leg_fee(
        self,
        market: NormalizedMarket,
        qty: int,
        price: Decimal,
    ) -> FeeEstimate:
        return self.fees.taker_fee(
            market.venue,
            qty,
            price,
            series=market.event_id,
            category=market.category,
            fee_rate=market.fee_rate,
        )

    def _size(
        self,
        qty: int,
        first_market: NormalizedMarket,
        first_book: OrderBook,
        second_market: NormalizedMarket,
        second_book: OrderBook,
    ) -> _Sized | None:
        fraction = self.available_fraction
        first = quote_buy(first_book, qty, available_fraction=fraction)
        second = quote_buy(second_book, qty, available_fraction=fraction)

        if not first.complete or not second.complete:
            return None

        first_fee = self.leg_fee(first_market, qty, first.vwap)
        second_fee = self.leg_fee(second_market, qty, second.vwap)
        gross = first.gross_cost + second.gross_cost
        fees = first_fee.amount + second_fee.amount
        allowance = (
            D(self.settings.arbitrage.slippage_buffer_ticks) * TICK * D(qty) * D(self.buffered_legs)
        )
        payout = self.settings.arbitrage.settlement_payout * D(qty)
        capital = gross + fees + allowance
        net = payout - capital
        edge = net / capital if capital > 0 else D("-1")
        return _Sized(
            qty, first, second, first_fee, second_fee, gross, fees,
            allowance, capital, payout, net, edge,
        )

    def best_size(
        self,
        first_market: NormalizedMarket,
        first_book: OrderBook,
        second_market: NormalizedMarket,
        second_book: OrderBook,
        min_edge: Decimal | None = None,
    ) -> tuple[_Sized | None, int]:
        """Pick the quantity with the highest net profit that clears the edge.

        Candidates are the cumulative depth breakpoints of both books, so
        each candidate is where the marginal price changes. Returns the
        chosen sizing and the largest quantity both books could fill.
        """
        fraction = self.available_fraction
        maximum = min(
            self.settings.arbitrage.max_contracts_per_opportunity,
            available_quantity(first_book, fraction),
            available_quantity(second_book, fraction),
        )
        if maximum <= 0:
            return None, 0

        candidates = {maximum}
        for point in depth_breakpoints(first_book, fraction) + depth_breakpoints(
            second_book, fraction
        ):
            if 0 < point <= maximum:
                candidates.add(point)
        candidates.add(1)

        if min_edge is None:
            min_edge = self.settings.arbitrage.min_net_edge_pct
        max_slip = self.settings.risk.max_slippage_pct
        best_ok: _Sized | None = None
        best_any: _Sized | None = None

        for qty in sorted(candidates):
            sized = self._size(
                qty, first_market, first_book, second_market, second_book
            )
            if sized is None:
                continue
            if best_any is None or sized.edge > best_any.edge:
                best_any = sized
            # Prefer the most profitable size whose depth slippage still passes
            # risk; otherwise thin books get sized deep and then rejected.
            slip = (
                (sized.first.slippage + sized.second.slippage) / sized.capital
                if sized.capital > 0 else D(0)
            )
            if sized.edge >= min_edge and slip <= max_slip and (
                best_ok is None or sized.net_profit > best_ok.net_profit
            ):
                best_ok = sized

        return (best_ok or best_any), maximum

    def min_edge(self, match: MatchDecision) -> Decimal:
        cfg = self.settings.arbitrage
        if match.evidence.get("crypto_updown"):
            # Venues read different price feeds: ~0.7% of windows settle
            # opposite ways (measured on 900 windows) and both legs lose.
            return max(cfg.min_net_edge_pct, cfg.updown_min_net_edge_pct)
        return cfg.min_net_edge_pct

    def _leg(
        self,
        market: NormalizedMarket,
        book: OrderBook,
        depth: DepthQuote,
        fee: FeeEstimate,
        qty: int,
        now: datetime,
    ) -> LegQuote:
        return LegQuote(
            venue=market.venue,
            market_id=market.market_id,
            side=book.side,
            token=market.yes_token if book.side is Side.YES else market.no_token,
            qty=qty,
            gross_cost=depth.gross_cost,
            vwap=depth.vwap,
            fee=fee.amount,
            top_price=depth.top_price,
            levels_used=depth.levels_used,
            book_age_s=book.age_seconds(now),
            best_bid=book.best_bid.price if book.best_bid else None,
            spread=book.spread,
            available_qty=available_quantity(book, self.available_fraction),
            slippage=depth.slippage,
            close_time=market.effective_close,
            title=market.title,
            event_id=market.event_id,
            category=market.category,
            fee_rate=market.fee_rate,
        )

    def _build(
        self,
        match: MatchDecision,
        direction: str,
        label: str,
        first_market: NormalizedMarket,
        first_book: OrderBook,
        second_market: NormalizedMarket,
        second_book: OrderBook,
    ) -> Opportunity | None:
        now = self.clock.now()
        risk = self.settings.risk
        max_age = risk.max_book_age_seconds

        book_problems = [
            f"{book.venue.value} {book.side.value}: {problem}"
            for book in (first_book, second_book)
            if (problem := validate_book(book, now, max_age))
        ]
        # A book with no asks cannot be priced at all.
        if not first_book.asks or not second_book.asks:
            return None
        # Deeper levels only cost more: if the two best asks already cost the
        # payout, no size has an edge. Most pairs stop here (a third of scan CPU).
        if first_book.asks[0].price + second_book.asks[0].price >= self.settings.arbitrage.settlement_payout:
            return None

        min_edge = self.min_edge(match)
        sized, maximum = self.best_size(
            first_market, first_book, second_market, second_book, min_edge
        )
        if sized is None:
            return None

        qty = sized.qty
        leg_a = self._leg(
            first_market, first_book, sized.first, sized.first_fee, qty, now
        )
        leg_b = self._leg(
            second_market, second_book, sized.second, sized.second_fee, qty, now
        )

        spreads = [s for s in (leg_a.spread, leg_b.spread) if s is not None]
        max_spread = max(spreads) if spreads else None
        slippage_cost = sized.first.slippage + sized.second.slippage

        reasons: list[str] = list(book_problems)
        costs_reliable = sized.first_fee.reliable and sized.second_fee.reliable

        if not costs_reliable:
            reasons.append("At least one venue fee is unverified; discovery only")
        if qty < risk.min_leg_liquidity_contracts:
            reasons.append("Leg liquidity is below the configured minimum")
        if sized.edge < min_edge:
            reasons.append(f"Net edge {sized.edge:.4f} is below the {min_edge} threshold")
        if sized.edge > self.settings.arbitrage.max_net_edge_pct:
            # Seen live: Polymarket 99% draw vs Kalshi 23% on the "same" game.
            # Gaps this large are a rules/information difference, not free money.
            reasons.append(
                f"Net edge {sized.edge:.4f} above {self.settings.arbitrage.max_net_edge_pct}: "
                "suspicious, venues likely disagree on rules or the event state"
            )
        if match.status.value != "approved":
            reasons.append("Market equivalence is not approved")
        if match.evidence.get("crypto_updown") and not self.settings.arbitrage.updown_trading:
            reasons.append("Crypto up/down trading is off (arbitrage.updown_trading)")
        if match.evidence.get("crypto_updown"):
            closes = [
                m.effective_close for m in (first_market, second_market) if m.effective_close
            ]
            left = min(closes) - now if closes else None
            cutoff = self.settings.arbitrage.updown_min_seconds_to_close
            if left is not None and left.total_seconds() < cutoff:
                # Seen live: Kalshi NO 27c -> 38c in one second, 4 minutes before close.
                reasons.append(
                    f"Up/down window closes in {int(left.total_seconds())}s "
                    f"(< {cutoff}s): prices jump too fast to hedge"
                )

        qualified = costs_reliable and not reasons
        reasons += [
            fee.reason
            for fee in (sized.first_fee, sized.second_fee)
            if fee.bounded
        ]

        if qualified:
            status = OppStatus.EXECUTABLE
        elif not costs_reliable:
            status = OppStatus.ESTIMATED
        else:
            status = OppStatus.REJECTED

        return Opportunity(
            opportunity_id=self._opportunity_id(match.match_id, direction, now),
            match_id=match.match_id,
            direction=direction,
            label=label,
            qty=qty,
            leg_a=leg_a,
            leg_b=leg_b,
            combined_cost=sized.gross_cost,
            cost_per_contract=sized.gross_cost / D(qty),
            gross_edge_per_contract=(sized.payout - sized.gross_cost) / D(qty),
            fees_total=sized.fees,
            slippage_allowance=sized.slippage_allowance,
            expected_payout=sized.payout,
            net_profit=sized.net_profit,
            capital_required=sized.capital,
            net_edge_pct=sized.edge,
            qualified=qualified,
            status=status,
            reasons=reasons,
            confidence=match.confidence,
            max_book_age_s=max(leg_a.book_age_s, leg_b.book_age_s),
            created_at=now,
            polarity=match.polarity,
            gross_profit=sized.payout - sized.gross_cost,
            slippage_cost=slippage_cost,
            available_liquidity=min(leg_a.available_qty, leg_b.available_qty),
            max_executable_qty=maximum,
            roi=sized.edge,
            remaining_exposure=sized.capital,
            max_spread=max_spread,
        )

    def evaluate(
        self,
        match: MatchDecision,
        kalshi: NormalizedMarket,
        polymarket: NormalizedMarket,
        books: dict[tuple[Venue, Side], OrderBook],
    ) -> list[Opportunity]:
        markets = {Venue.KALSHI: kalshi, Venue.POLYMARKET: polymarket}
        opportunities: list[Opportunity] = []

        for direction in ("A", "B"):
            first, second, label = direction_legs(direction, match.polarity)
            if first not in books or second not in books:
                continue
            opportunity = self._build(
                match,
                direction,
                label,
                markets[first[0]],
                books[first],
                markets[second[0]],
                books[second],
            )
            if opportunity:
                opportunities.append(opportunity)

        return opportunities
