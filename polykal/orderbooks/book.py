from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from ..core.models import BookLevel, OrderBook
from ..core.money import D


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


def normalise_book(book: OrderBook, depth_levels: int = 20) -> OrderBook:
    bids = [
        level
        for level in book.bids
        if D(0) <= level.price <= D(1) and level.size > 0
    ]
    asks = [
        level
        for level in book.asks
        if D(0) <= level.price <= D(1) and level.size > 0
    ]

    bids.sort(key=lambda level: level.price, reverse=True)
    asks.sort(key=lambda level: level.price)

    book.bids = bids[:depth_levels]
    book.asks = asks[:depth_levels]
    return book


def quote_buy(
    book: OrderBook,
    qty: int,
    *,
    extra_ticks: int = 0,
    tick_size: Decimal = Decimal("0.01"),
) -> DepthQuote:
    if qty <= 0:
        raise ValueError("qty must be positive")

    remaining = D(qty)
    filled = D(0)
    gross = D(0)
    top_price = D(0)
    worst_price = D(0)
    levels_used: list[tuple[str, str]] = []

    for index, level in enumerate(book.asks):
        if remaining <= 0:
            break

        price = min(D(1), level.price + D(extra_ticks) * tick_size)
        available = max(D(0), level.size)
        take = min(remaining, available)

        if take <= 0:
            continue

        if index == 0:
            top_price = price

        filled += take
        gross += take * price
        remaining -= take
        worst_price = price
        levels_used.append((str(price), str(take)))

    vwap = gross / filled if filled > 0 else D(0)

    return DepthQuote(
        requested_qty=qty,
        filled_qty=filled,
        gross_cost=gross,
        vwap=vwap,
        top_price=top_price,
        worst_price=worst_price,
        levels_used=levels_used,
    )


def executable_quantity(
    first: OrderBook,
    second: OrderBook,
    maximum: int,
) -> int:
    if maximum <= 0:
        return 0

    first_depth = int(first.ask_depth())
    second_depth = int(second.ask_depth())
    return max(0, min(first_depth, second_depth, maximum))


def apply_liquidity_decay(
    levels: list[BookLevel],
    decay_pct: Decimal,
) -> list[BookLevel]:
    multiplier = max(D(0), D(1) - decay_pct)

    return [
        BookLevel(price=level.price, size=level.size * multiplier)
        for level in levels
        if level.size * multiplier > 0
    ]