from __future__ import annotations

from datetime import datetime, timedelta

from abc import ABC, abstractmethod
from typing import AsyncIterator

from ..core.models import NormalizedMarket, OrderBook, Side, Venue


class MarketDataConnector(ABC):
    venue: Venue

    @abstractmethod
    async def list_markets(self) -> AsyncIterator[NormalizedMarket]:
        """Yield all eligible markets from the venue."""
        raise NotImplementedError

    @abstractmethod
    async def get_order_book(
        self,
        market: NormalizedMarket,
        side: Side,
    ) -> OrderBook:
        """Return the current order book for one outcome."""
        raise NotImplementedError

    async def get_market_result(self, market_id: str) -> str | None:
        """Settled outcome 'YES'/'NO', a YES payout per $1 such as '0.61'
        (Kalshi fair-price settlement), or None while unresolved."""
        return None

    async def close(self) -> None:
        """Close network resources."""
        return None

    async def __aenter__(self) -> "MarketDataConnector":
        return self

    async def __aexit__(self, exc_type, exc, traceback) -> None:
        await self.close()


# Close-time slice edges in hours: denser near "now", where most markets close.
_SLICE_EDGES_HOURS = (0, 3, 6, 12, 24, 48, 96, 168, 336, 720, 1440)


def time_slices(now: datetime, window_hours: int) -> list[tuple[datetime, datetime]]:
    """Split [now, now + window] so each slice can be paged concurrently:
    a single cursor chain is sequential and was the discovery bottleneck."""
    edges = [h for h in _SLICE_EDGES_HOURS if h < window_hours] + [window_hours]
    return [
        (now + timedelta(hours=a), now + timedelta(hours=b))
        for a, b in zip(edges, edges[1:])
    ]
