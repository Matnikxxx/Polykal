"""Paper execution simulator. It contains no live order path."""
from __future__ import annotations

import asyncio
import hashlib
import logging
import random
from dataclasses import dataclass, field
from datetime import datetime
from decimal import ROUND_FLOOR, Decimal
from typing import Awaitable, Callable

from ..arbitrage.fees import FeeCalculator
from ..config.settings import Settings
from ..core.clock import Clock, SystemClock
from ..core.logging_setup import log_event
from ..core.models import (
    BookLevel,
    FillRecord,
    LegQuote,
    Opportunity,
    OrderBook,
    OrderResult,
    Side,
    TradeResult,
    Venue,
)
from ..core.money import D
from ..orderbooks.book import TICK, quote_buy

log = logging.getLogger(__name__)

# (venue, market_id, side) -> current book or None when unavailable.
BookProvider = Callable[[Venue, str, Side], Awaitable[OrderBook | None]]


class DuplicateExecution(Exception):
    pass


@dataclass
class LegState:
    """One side of a paper position, in contracts and dollars."""

    leg: str
    venue: Venue
    market_id: str
    side: Side
    token: str | None = None
    qty: int = 0
    cost: Decimal = D(0)  # remaining cost basis incl. fees
    fees: Decimal = D(0)
    realized: Decimal = D(0)
    event_id: str | None = None
    category: str | None = None
    fee_rate: Decimal | None = None
    close_time: datetime | None = None
    title: str | None = None

    @property
    def avg_cost(self) -> Decimal:
        return self.cost / D(self.qty) if self.qty > 0 else D(0)

    def apply(self, order: OrderResult) -> Decimal:
        """Apply a fill; returns realized PnL from a sell."""
        qty = order.filled_qty
        if qty <= 0:
            return D(0)
        notional = order.avg_price * D(qty)
        self.fees += order.fees
        if order.action == "buy":
            self.qty += qty
            self.cost += notional + order.fees
            return D(0)
        if qty > self.qty:
            raise ValueError("Cannot sell more contracts than held")
        basis = self.avg_cost * D(qty)
        pnl = notional - order.fees - basis
        self.cost -= basis
        self.qty -= qty
        self.realized += pnl
        return pnl


@dataclass
class PositionState:
    a: LegState
    b: LegState
    position_id: str | None = None
    extra: dict = field(default_factory=dict)

    def leg(self, name: str) -> LegState:
        return self.a if name == "a" else self.b

    @property
    def hedged_qty(self) -> int:
        return min(self.a.qty, self.b.qty)

    @property
    def unhedged_qty(self) -> int:
        return abs(self.a.qty - self.b.qty)

    @property
    def status(self) -> str:
        if self.a.qty == 0 and self.b.qty == 0:
            return "closed"
        if self.unhedged_qty == 0:
            return "hedged"
        if self.hedged_qty > 0:
            return "partially_hedged"
        return "unhedged"

    @property
    def realized(self) -> Decimal:
        return self.a.realized + self.b.realized


def leg_state_from_quote(name: str, quote: LegQuote) -> LegState:
    return LegState(
        leg=name,
        venue=quote.venue,
        market_id=quote.market_id,
        side=quote.side,
        token=quote.token,
        event_id=quote.event_id,
        category=quote.category,
        fee_rate=quote.fee_rate,
        close_time=quote.close_time,
        title=quote.title,
    )


class PaperExecutor:
    """Simulates IOC limit orders against real order-book snapshots."""

    def __init__(
        self,
        settings: Settings,
        clock: Clock | None = None,
        sleep: Callable[[float], Awaitable[None]] | None = None,
    ) -> None:
        self.settings = settings
        self.clock = clock or SystemClock()
        self.random = random.Random(settings.execution.rng_seed)
        self.fees = FeeCalculator(settings.fees)
        self._sleep = sleep or asyncio.sleep
        self._in_flight: set[str] = set()
        self._executed: set[str] = set()

    def _id(self, prefix: str, value: str) -> str:
        raw = (
            f"{prefix}|{value}|{self.clock.now().isoformat()}|"
            f"{self.random.random()}"
        ).encode("utf-8")
        return hashlib.sha256(raw).hexdigest()[:24]

    async def latency(self) -> int:
        cfg = self.settings.execution
        milliseconds = int(self.random.gauss(cfg.latency_ms_mean, max(1, cfg.latency_ms_jitter)))
        milliseconds = max(0, min(cfg.latency_ms_max, milliseconds))
        await self._sleep(milliseconds / 1000)
        return milliseconds

    def _perturb(self, levels: list[BookLevel], buy: bool) -> list[BookLevel]:
        """Price drift and disappearing liquidity between quote and fill."""
        cfg = self.settings.execution
        drift = round(self.random.gauss(0, float(cfg.price_drift_ticks_std)))
        decay = float(cfg.liquidity_decay_pct)
        result: list[BookLevel] = []
        for level in levels:
            price = level.price + D(drift) * TICK
            if not (D(0) < price < D(1)):
                continue
            size = level.size * D(str(round(1 - decay * self.random.random(), 6)))
            if size > 0:
                result.append(BookLevel(price=price, size=size))
        result.sort(key=lambda lvl: lvl.price, reverse=not buy)
        return result

    def simulate_order(
        self,
        book: OrderBook | None,
        *,
        action: str,
        qty: int,
        limit_price: Decimal,
        purpose: str,
        leg: str | None,
        venue: Venue,
        market_id: str,
        side: Side,
        expected_price: Decimal | None = None,
        event_id: str | None = None,
        category: str | None = None,
        latency_ms: int = 0,
        fee_rate: Decimal | None = None,
    ) -> OrderResult:
        """Fill an IOC limit order against a perturbed copy of the book."""
        now = self.clock.now()
        order_id = self._id("paper-order", f"{market_id}|{side.value}|{action}|{purpose}")
        base = dict(
            order_id=order_id,
            venue=venue,
            market_id=market_id,
            side=side,
            intent_qty=qty,
            action=action,
            purpose=purpose,
            limit_price=limit_price,
            leg=leg,
            latency_ms=latency_ms,
            created_at=now,
            requested_vwap=expected_price or limit_price,
        )

        def _empty(status: str, reason: str) -> OrderResult:
            return OrderResult(
                **base, filled_qty=0, status=status, reason=reason,
                avg_price=D(0), fees=D(0), fills=[],
            )

        if qty <= 0:
            return _empty("unfilled", "Nothing to fill")
        if self.random.random() < float(self.settings.execution.leg_failure_prob):
            return _empty("rejected", "Simulated venue rejection")
        if book is None:
            return _empty("failed", "Order book unavailable")

        buy = action == "buy"
        levels = self._perturb(book.asks if buy else book.bids, buy)

        remaining = qty
        filled = 0
        notional = D(0)
        for level in levels:
            if remaining <= 0:
                break
            if (buy and level.price > limit_price) or (not buy and level.price < limit_price):
                break
            take = min(remaining, int(level.size))
            if take <= 0:
                continue
            filled += take
            notional += level.price * D(take)
            remaining -= take

        if filled == 0:
            return _empty(
                "unfilled",
                "Liquidity disappeared or price moved through the limit",
            )

        avg = notional / D(filled)
        fee = self.fees.taker_fee(
            venue, filled, avg, series=event_id, category=category, fee_rate=fee_rate
        ).amount
        reference = expected_price if expected_price is not None else avg
        slippage = (avg - reference) * D(filled) * (1 if buy else -1)
        status = "filled" if filled == qty else "partial"

        return OrderResult(
            **base,
            filled_qty=filled,
            status=status,
            reason=(
                "Simulated complete fill"
                if status == "filled"
                else f"Partial fill: {filled}/{qty} within limit {limit_price}"
            ),
            avg_price=avg,
            fees=fee,
            fills=[
                FillRecord(
                    venue=venue,
                    market_id=market_id,
                    side=side,
                    price=avg,
                    qty=filled,
                    fee=fee,
                    at=now,
                )
            ],
            slippage=slippage,
        )

    def buy_leg(
        self,
        state: LegState,
        book: OrderBook | None,
        qty: int,
        purpose: str,
        latency_ms: int,
        max_price: Decimal | None = None,
    ) -> OrderResult:
        if book is not None and book.asks:
            quote = quote_buy(book, qty)
            limit = min(
                D("0.99"),
                quote.worst_price
                + D(self.settings.execution.limit_slippage_ticks) * TICK,
            )
            if max_price is not None:
                limit = min(limit, max_price)
            expected = quote.vwap
        else:
            limit = D(0)
            expected = None
        return self.simulate_order(
            book,
            action="buy",
            qty=qty,
            limit_price=limit,
            purpose=purpose,
            leg=state.leg,
            venue=state.venue,
            market_id=state.market_id,
            side=state.side,
            expected_price=expected,
            event_id=state.event_id,
            category=state.category,
            latency_ms=latency_ms,
            fee_rate=state.fee_rate,
        )

    def maker_fill(self, state: LegState, qty: int, price: Decimal) -> OrderResult:
        """A resting buy that the market traded through: filled at its own price.
        Makers pay no Polymarket fee; gas is still charged."""
        now = self.clock.now()
        fee = (
            self.settings.fees.polymarket.gas_cost_per_trade
            if state.venue is Venue.POLYMARKET else D(0)
        )
        return OrderResult(
            order_id=self._id("paper-order", f"{state.market_id}|{state.side.value}|maker"),
            venue=state.venue, market_id=state.market_id, side=state.side,
            intent_qty=qty, action="buy", purpose="entry", limit_price=price,
            leg=state.leg, latency_ms=0, created_at=now, requested_vwap=price,
            filled_qty=qty, status="filled", reason="Simulated maker fill",
            avg_price=price, fees=fee,
            fills=[FillRecord(venue=state.venue, market_id=state.market_id, side=state.side,
                              price=price, qty=qty, fee=fee, at=now)],
            slippage=D(0),
        )

    async def execute(
        self,
        opportunity: Opportunity,
        approved_qty: int,
        books: dict[tuple[Venue, Side], OrderBook],
        book_provider: BookProvider | None = None,
        recovery=None,
        maker_leg: str | None = None,
    ) -> TradeResult:
        """maker_leg ("a" or "b"): that leg is a resting order that already
        filled at its quoted price; it leads and the other leg is bought live."""
        if approved_qty <= 0:
            raise ValueError("approved_qty must be positive")
        key = opportunity.opportunity_id
        if key in self._executed or opportunity.match_id in self._in_flight:
            raise DuplicateExecution(f"Opportunity {key} already executed or in flight")

        self._in_flight.add(opportunity.match_id)
        try:
            return await self._execute(
                opportunity, approved_qty, books, book_provider, recovery, maker_leg
            )
        finally:
            self._in_flight.discard(opportunity.match_id)
            self._executed.add(key)

    async def _book_for(
        self,
        state: LegState,
        books: dict[tuple[Venue, Side], OrderBook],
        provider: BookProvider | None,
        refetch: bool,
    ) -> OrderBook | None:
        if refetch and provider is not None:
            try:
                fresh = await provider(state.venue, state.market_id, state.side)
                if fresh is not None:
                    return fresh
            except Exception as exc:  # live data failure: fall back, logged
                log.warning("Book refetch failed for %s: %s", state.market_id, exc)
        return books.get((state.venue, state.side))

    async def _execute(
        self,
        opportunity: Opportunity,
        approved_qty: int,
        books: dict[tuple[Venue, Side], OrderBook],
        provider: BookProvider | None,
        recovery,
        maker_leg: str | None = None,
    ) -> TradeResult:
        cfg = self.settings.execution
        state = PositionState(
            a=leg_state_from_quote("a", opportunity.leg_a),
            b=leg_state_from_quote("b", opportunity.leg_b),
        )
        orders: list[OrderResult] = []

        # Riskier leg first: the one whose displayed depth covers the order the
        # fewest times. If it misses, nothing is held; the deep leg then almost
        # always fills, so one-sided positions are rarer.
        lead, follow = state.a, state.b
        if maker_leg is not None:
            if maker_leg == "b":
                lead, follow = state.b, state.a
        elif cfg.thinner_leg_first:
            cover = lambda q: D(q.available_qty) / D(max(1, approved_qty))  # noqa: E731
            if cover(opportunity.leg_b) < cover(opportunity.leg_a):
                lead, follow = state.b, state.a

        first_book = books.get((lead.venue, lead.side))
        if maker_leg is not None:
            quote = opportunity.leg_a if maker_leg == "a" else opportunity.leg_b
            first = self.maker_fill(lead, approved_qty, quote.vwap)
        else:
            first_latency = await self.latency()
            first = self.buy_leg(lead, first_book, approved_qty, "entry", first_latency)
        lead.apply(first)
        orders.append(first)

        if cfg.legs_sequential:
            second_qty = first.filled_qty
        else:
            second_qty = approved_qty

        if second_qty > 0:
            second_latency = await self.latency()
            second_book = await self._book_for(
                follow, books, provider, cfg.refetch_second_leg_book
            )
            # IOC cap: pay at most what keeps the loss per pair within the
            # recovery tolerance, or within what selling the first leg back at its
            # bid would lose, whichever is larger. Seen live: Kalshi NO 0.49 ->
            # 0.57 in 5 s and an uncapped second leg turned a 1% edge into a 5%
            # loss. Above the cap the order does not fill and recovery unwinds.
            tolerance = self.settings.recovery.max_completion_loss_per_contract
            if first_book is not None and first_book.bids:
                exit_price = first_book.bids[0].price - D(cfg.unwind_extra_slippage_ticks) * TICK
                tolerance = max(tolerance, lead.avg_cost - exit_price)
            cap = (
                self.settings.arbitrage.settlement_payout + tolerance - lead.avg_cost
            ).quantize(TICK, rounding=ROUND_FLOOR)
            second = self.buy_leg(
                follow, second_book, second_qty, "entry", second_latency, max_price=cap
            )
        else:
            second = self.simulate_order(
                None, action="buy", qty=0, limit_price=D(0), purpose="entry",
                leg=follow.leg, venue=follow.venue, market_id=follow.market_id,
                side=follow.side,
            )
            second.reason = "Not sent: first leg did not fill"
        follow.apply(second)
        orders.append(second)

        entry_a, entry_b = state.a.qty, state.b.qty
        recovery_steps: list[dict] = []

        if state.unhedged_qty > 0:
            log_event(
                log, logging.WARNING,
                f"Leg imbalance detected: a={entry_a} b={entry_b}",
                component="execution",
                opportunity_id=opportunity.opportunity_id,
                imbalance=state.unhedged_qty,
            )
            if recovery is not None:

                async def _recovery_books(venue, market_id, side):
                    leg = state.a if state.a.market_id == market_id else state.b
                    return await self._book_for(leg, books, provider, True)

                steps = await recovery.recover(state, _recovery_books, force=False)
                for step in steps:
                    if step.order is not None:
                        orders.append(step.order)
                    recovery_steps.append(step.as_dict())

        fees = sum((o.fees for o in orders), D(0))
        slippage = sum((o.slippage for o in orders), D(0))
        cash_out = sum(
            (
                (o.avg_price * D(o.filled_qty) + o.fees)
                if o.action == "buy"
                else -(o.avg_price * D(o.filled_qty) - o.fees)
            )
            for o in orders
        )

        hedged, unhedged = state.hedged_qty, state.unhedged_qty
        if entry_a == 0 and entry_b == 0:
            status = "rejected" if first.status == "rejected" else "aborted"
            result = f"No exposure: first leg {first.status} ({first.reason})"
        elif hedged == approved_qty and unhedged == 0 and entry_a == entry_b:
            status, result = "hedged", "Both paper legs filled in full"
        elif unhedged == 0 and hedged > 0:
            status = "partially_hedged" if hedged < approved_qty else "hedged"
            result = (
                f"Imbalance resolved by recovery; hedged {hedged}/{approved_qty}"
                if recovery_steps
                else f"Both legs partially filled; hedged {hedged}/{approved_qty}"
            )
        elif unhedged == 0:
            status, result = "aborted", "Exposure fully unwound by recovery"
        elif hedged > 0:
            status = "partially_hedged"
            result = f"{unhedged} contracts remain unhedged after recovery"
        else:
            status = "unhedged"
            result = f"One-sided exposure of {unhedged} contracts remains"

        trade_id = self._id("paper-trade", opportunity.opportunity_id)
        log_event(
            log, logging.INFO,
            f"Paper trade {trade_id}: {status} hedged={hedged} unhedged={unhedged}",
            component="execution",
            trade_id=trade_id,
            opportunity_id=opportunity.opportunity_id,
            status=status,
            fees=str(fees),
            slippage=str(slippage),
        )

        return TradeResult(
            trade_id=trade_id,
            opportunity_id=opportunity.opportunity_id,
            match_id=opportunity.match_id,
            status=status,
            result=result,
            legs=orders,
            hedged_qty=hedged,
            unhedged_qty=unhedged,
            cash_out=cash_out,
            fees=fees,
            slippage=slippage,
            realized_pnl=state.realized,
            audit={
                "paper_only": True,
                "approved_qty": approved_qty,
                "entry_filled": {"a": entry_a, "b": entry_b},
                "legs_sequential": cfg.legs_sequential,
                "first_leg_latency_ms": first.latency_ms,
                "second_leg_latency_ms": second.latency_ms,
            },
            created_at=self.clock.now(),
            idempotency_key=opportunity.opportunity_id,
            leg_a_qty=state.a.qty,
            leg_b_qty=state.b.qty,
            recovery=recovery_steps,
        )
