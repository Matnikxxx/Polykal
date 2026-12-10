from __future__ import annotations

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
        """Settled outcome 'YES'/'NO', or None while unresolved."""
        return None

    async def close(self) -> None:
        """Close network resources."""
        return None

    async def __aenter__(self) -> "MarketDataConnector":
        return self

    async def __aexit__(self, exc_type, exc, traceback) -> None:
        await self.close()