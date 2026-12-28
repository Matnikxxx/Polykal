"""Paper resting (maker) bids on Polymarket, hedged on Kalshi when they fill.

A bid rests one tick under the best ask, so it pays no Polymarket fee. It counts
as filled only when a later book shows asks at or below its price: such an ask
cannot sit on a real book next to our bid, so a real order would have traded.
Fills between two snapshots are missed, and rebates are ignored.
"""
from __future__ import annotations

import asyncio
import copy
import hashlib
from collections import Counter
from dataclasses import dataclass
from datetime import datetime
from decimal import ROUND_FLOOR, Decimal

from polykal.arbitrage.engine import ArbitrageEngine, direction_legs
from polykal.config.settings import Settings
from polykal.core.clock import Clock
from polykal.core.models import (
    BookLevel, MatchDecision, NormalizedMarket, Opportunity, OrderBook, Side, Venue,
)
from polykal.core.money import D
from polykal.orderbooks.book import validate_book

TICK = D("0.01")


@dataclass
class RestingOrder:
    match_id: str
    direction: str
    poly_side: Side
    price: Decimal
    qty: int
    capital: Decimal
    posted_at: datetime
    opportunity: Opportunity  # as priced when placed; the Kalshi leg is re-read on fill


def poly_leg(direction: str, polarity: str) -> tuple[str, Side]:
    """("a" or "b", side) of the Polymarket leg in a direction."""
    first, second, _ = direction_legs(direction, polarity)
    return ("a", first[1]) if first[0] is Venue.POLYMARKET else ("b", second[1])


class MakerDesk:
    def __init__(self, settings: Settings, arbitrage: ArbitrageEngine, clock: Clock) -> None:
        self.settings = settings
        self.arbitrage = copy.copy(arbitrage)
        self.arbitrage.buffered_legs = 1  # only the Kalshi taker leg can slip
        self.clock = clock
        self.orders: dict[str, RestingOrder] = {}
        self.counts: Counter = Counter()
        # Held from a fill until its trade is recorded, and while placing a bid:
        # pairs run concurrently and must not spend the same cash twice.
        self.lock = asyncio.Lock()

    def reserved(self) -> Decimal:
        return sum((o.capital for o in self.orders.values()), D(0))

    def cancel_except(self, match_ids: set[str]) -> None:
        """Cancel bids on pairs no longer scanned (closed, dropped or truncated)."""
        for mid in [m for m in self.orders if m not in match_ids]:
            self.cancel(mid)

    def cancel(self, match_id: str) -> None:
        if self.orders.pop(match_id, None) is not None:
            self.counts["cancelled"] += 1

    def fill(self, match_id: str, poly_book: OrderBook | None) -> int:
        """Contracts the market traded through since the order was placed
        (the order stays until take() or cancel())."""
        order = self.orders.get(match_id)
        if order is None or poly_book is None or poly_book.fetched_at <= order.posted_at:
            return 0
        if validate_book(poly_book, self.clock.now(), self.settings.risk.max_book_age_seconds):
            return 0  # crossed, stale or broken snapshot: no evidence of a trade
        through = sum((lvl.size for lvl in poly_book.asks if lvl.price <= order.price), D(0))
        qty = min(order.qty, int(through * self.arbitrage.available_fraction))
        return max(0, qty)

    def take(self, match_id: str) -> RestingOrder:
        """Remove a filled order."""
        self.counts["filled"] += 1
        return self.orders.pop(match_id)

    def _price(self, decision, kalshi_m, poly_m, books, direction, price, size, qualified):
        _, side = poly_leg(direction, decision.polarity)
        real = books.get((Venue.POLYMARKET, side))
        if real is None:
            return None
        synthetic = real.model_copy(update={  # keeps fetched_at: a stale book stays stale
            "asks": [BookLevel(price=price, size=D(size))],
            "bids": [b for b in real.bids if b.price < price],
        })
        free = poly_m.model_copy(update={"fee_rate": D(0)})
        opp = next((
            o for o in self.arbitrage.evaluate(
                decision, kalshi_m, free, {**books, (Venue.POLYMARKET, side): synthetic})
            if o.direction == direction and (o.qualified or not qualified)
        ), None)
        if opp is not None:
            # Fee 0 only for buying at rest; selling it back (recovery) is a taker order.
            name = poly_leg(direction, decision.polarity)[0]
            leg = getattr(opp, f"leg_{name}").model_copy(update={"fee_rate": poly_m.fee_rate})
            opp = opp.model_copy(update={"label": "MAKER " + opp.label, f"leg_{name}": leg})
        return opp

    def candidate(
        self, decision: MatchDecision, kalshi_m: NormalizedMarket,
        poly_m: NormalizedMarket, books: dict,
    ) -> Opportunity | None:
        """Best qualified resting bid one tick under the Polymarket best ask."""
        best = None
        for direction in ("A", "B"):
            _, side = poly_leg(direction, decision.polarity)
            real = books.get((Venue.POLYMARKET, side))
            if real is None or not real.asks:
                continue
            price = (real.asks[0].price - TICK).quantize(TICK, rounding=ROUND_FLOOR)
            if price <= 0:
                continue
            opp = self._price(decision, kalshi_m, poly_m, books, direction, price, 10**6, True)
            if opp is not None and (best is None or opp.net_profit > best.net_profit):
                best = opp
        return best

    def fill_opportunity(self, order: RestingOrder, qty: int) -> Opportunity:
        """The filled order as a trade of qty contracts. Its Kalshi leg is bought
        at the live book by the executor, whatever the price did meanwhile."""
        now = self.clock.now()
        oid = hashlib.sha256(f"{order.match_id}|maker|{now.isoformat()}".encode()).hexdigest()[:24]
        return order.opportunity.model_copy(
            update={"opportunity_id": oid, "qty": qty, "created_at": now}
        )

    def rest(self, match_id: str, opp: Opportunity, approved_qty: int, cash_left: Decimal) -> bool:
        """Place or re-price the pair's order; refused past max_orders or cash."""
        leg, side = poly_leg(opp.direction, opp.polarity)
        quote = opp.leg_a if leg == "a" else opp.leg_b
        capital = opp.cost_per_contract * D(approved_qty)
        old = self.orders.get(match_id)
        if old is None and len(self.orders) >= self.settings.maker.max_orders:
            return False
        if capital > cash_left + (old.capital if old else D(0)):
            self.cancel(match_id)
            return False
        if old and (old.price, old.qty, old.direction) == (quote.vwap, approved_qty, opp.direction):
            return True  # unchanged: keep its time priority
        self.orders[match_id] = RestingOrder(
            match_id, opp.direction, side, quote.vwap, approved_qty, capital,
            self.clock.now(), opp,
        )
        self.counts["repriced" if old else "posted"] += 1
        return True
