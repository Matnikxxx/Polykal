from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Iterable

from ..config.settings import Settings
from ..connectors.base import MarketDataConnector
from ..core.clock import Clock, SystemClock
from ..core.models import MarketStatus, NormalizedMarket, Venue

log = logging.getLogger(__name__)


@dataclass
class DiscoveryResult:
    markets: list[NormalizedMarket]
    by_venue: dict[Venue, list[NormalizedMarket]]
    errors: dict[Venue, str]


class DiscoveryService:
    def __init__(
        self,
        settings: Settings,
        connectors: Iterable[MarketDataConnector],
        clock: Clock | None = None,
    ) -> None:
        self.settings = settings
        self.connectors = list(connectors)
        self.clock = clock or SystemClock()

    def _eligible(self, market: NormalizedMarket, now: datetime) -> bool:
        if market.status is not MarketStatus.OPEN:
            return False

        if not market.accepting_orders:
            return False

        close_time = market.effective_close

        if close_time:
            if close_time <= now:
                return False

            maximum = now + timedelta(
                hours=self.settings.universe.max_time_to_expiry_hours
            )

            if close_time > maximum:
                return False

        categories = self.settings.universe.categories

        if isinstance(categories, list) and categories:
            wanted = {str(item).casefold() for item in categories}
            category = (market.category or "").casefold()

            if category not in wanted:
                return False

        return True

    async def _collect_one(
        self,
        connector: MarketDataConnector,
    ) -> tuple[Venue, list[NormalizedMarket], str | None]:
        markets: list[NormalizedMarket] = []

        try:
            async for market in connector.list_markets():
                if self._eligible(market, self.clock.now()):
                    markets.append(market)

            return connector.venue, markets, None

        except Exception as exc:
            log.exception("Discovery failed for %s", connector.venue.value)
            return connector.venue, [], str(exc)

    async def discover(self) -> DiscoveryResult:
        results = await asyncio.gather(
            *(self._collect_one(connector) for connector in self.connectors)
        )

        by_venue: dict[Venue, list[NormalizedMarket]] = {
            venue: [] for venue in Venue
        }
        errors: dict[Venue, str] = {}

        for venue, markets, error in results:
            by_venue[venue] = markets

            if error:
                errors[venue] = error

        all_markets = [
            market
            for venue_markets in by_venue.values()
            for market in venue_markets
        ]

        log.info(
            "Discovered %d eligible markets: kalshi=%d polymarket=%d",
            len(all_markets),
            len(by_venue.get(Venue.KALSHI, [])),
            len(by_venue.get(Venue.POLYMARKET, [])),
        )

        return DiscoveryResult(
            markets=all_markets,
            by_venue=by_venue,
            errors=errors,
        )