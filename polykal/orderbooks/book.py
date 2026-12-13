from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from ..core.models import BookLevel, OrderBook
from ..core.money import D, ONE, ZERO

TICK = Decimal("0.01")


@dataclass(frozen=True)
class DepthQuote:
    requested_qty: int
    filled_qty: Decimal
    gross_cost: Decimal
    vwap: Decimal
    top_price: Decimal
    worst_price: Decimal
    levels_used: list[tuple[str, str]]

    @property
    def complete(self) -> bool:
        return self.filled_qty >= D(self.requested_qty)

    @property
    def slippage(self) -> Decimal:
        """Cost above the top-of-book price caused by walking the depth."""
        if self.filled_qty <= 0:
            return ZERO
        return self.gross_cost - self.top_price * self.filled_qty


def normalise_book(book: OrderBook, depth_levels: int = 20) -> OrderBook:
    bids = [
        level
        for level in book.bids
        if ZERO <= level.price <= ONE and level.size > 0
    ]
    asks = [
        level
        for level in book.asks
        if ZERO <= level.price <= ONE and level.size > 0
    ]

    bids.sort(key=lambda level: level.price, reverse=True)
    asks.sort(key=lambda level: level.price)

    book.bids = bids[:depth_levels]
    book.asks = asks[:depth_levels]
    return book


def validate_book(
    book: OrderBook,
    now: datetime,
    max_age_seconds: float,
) -> str | None:
    """Return a rejection reason, or None when the book is usable."""
    if not book.asks:
        return "No asks available"
    if any(not (ZERO < lvl.price < ONE) for lvl in book.asks):
        return "Ask price outside (0, 1)"
    if book.best_bid and book.best_bid.price >= book.best_ask.price:
        return "Crossed or locked book"
    age = book.age_seconds(now)
    if age > max_age_seconds:
        return f"Stale book ({age:.1f}s old)"
    if book.source_ts and book.source_ts > now and (
        (book.source_ts - now).total_seconds() > 30
    ):
        return "Book timestamp is in the future"
    return None


def _walk(
    levels: list[BookLevel],
    qty: int,
    *,
    extra_ticks: int,
    tick_size: Decimal,
    available_fraction: Decimal,
    sign: int,
) -> DepthQuote:
    if qty <= 0:
        raise ValueError("qty must be positive")

    remaining = D(qty)
    filled = ZERO
    gross = ZERO
    top_price = ZERO
    worst_price = ZERO
    levels_used: list[tuple[str, str]] = []

    for level in levels:
        if remaining <= 0:
            break

        price = level.price + sign * D(extra_ticks) * tick_size
        price = max(ZERO, min(ONE, price))
        available = max(ZERO, level.size * available_fraction)
        take = min(remaining, available)

        if take <= 0:
            continue

        if not levels_used:
            top_price = price

        filled += take
        gross += take * price
        remaining -= take
        worst_price = price
        levels_used.append((str(price), str(take)))

    vwap = gross / filled if filled > 0 else ZERO

    return DepthQuote(
        requested_qty=qty,
        filled_qty=filled,
        gross_cost=gross,
        vwap=vwap,
        top_price=top_price,
        worst_price=worst_price,
        levels_used=levels_used,
    )


def quote_buy(
    book: OrderBook,
    qty: int,
    *,
    extra_ticks: int = 0,
    tick_size: Decimal = TICK,
    available_fraction: Decimal = ONE,
) -> DepthQuote:
    """Walk the asks. gross_cost is what buying qty contracts would cost."""
    return _walk(
        book.asks,
        qty,
        extra_ticks=extra_ticks,
        tick_size=tick_size,
        available_fraction=available_fraction,
        sign=1,
    )


def quote_sell(
    book: OrderBook,
    qty: int,
    *,
    extra_ticks: int = 0,
    tick_size: Decimal = TICK,
    available_fraction: Decimal = ONE,
) -> DepthQuote:
    """Walk the bids. gross_cost is the proceeds of selling qty contracts."""
    return _walk(
        book.bids,
        qty,
        extra_ticks=extra_ticks,
        tick_size=tick_size,
        available_fraction=available_fraction,
        sign=-1,
    )


def available_quantity(
    book: OrderBook,
    available_fraction: Decimal = ONE,
) -> int:
    return int(sum((lvl.size * available_fraction for lvl in book.asks), ZERO))


def executable_quantity(
    first: OrderBook,
    second: OrderBook,
    maximum: int,
    available_fraction: Decimal = ONE,
) -> int:
    if maximum <= 0:
        return 0

    return max(
        0,
        min(
            available_quantity(first, available_fraction),
            available_quantity(second, available_fraction),
            maximum,
        ),
    )


def depth_breakpoints(
    book: OrderBook,
    available_fraction: Decimal = ONE,
) -> list[int]:
    """Cumulative executable sizes at each ask level (candidate quantities)."""
    total = ZERO
    points: list[int] = []
    for level in book.asks:
        total += level.size * available_fraction
        points.append(int(total))
    return points


def apply_liquidity_decay(
    levels: list[BookLevel],
    decay_pct: Decimal,
) -> list[BookLevel]:
    multiplier = max(ZERO, ONE - decay_pct)

    return [
        BookLevel(price=level.price, size=level.size * multiplier)
        for level in levels
        if level.size * multiplier > 0
    ]
