from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Iterable

from ..config.settings import Settings
from ..connectors.base import MarketDataConnector
from ..core.clock import Clock, SystemClock
from ..core.errors import ConnectorError
from ..core.logging_setup import log_event
from ..core.models import MarketStatus, NormalizedMarket, Venue

log = logging.getLogger(__name__)

_CRYPTO_WORDS = ("bitcoin", "btc", "ethereum", "eth ", "solana", "xrp", "crypto")


def is_crypto(market: NormalizedMarket) -> bool:
    text = f" {market.title} {market.category or ''} {market.event_id or ''} ".lower()
    return any(word in text for word in _CRYPTO_WORDS) or text.strip().startswith(
        ("kxbtc", "kxeth", "kxsol", "kxxrp")
    )


@dataclass
class DiscoveryResult:
    markets: list[NormalizedMarket]
    by_venue: dict[Venue, list[NormalizedMarket]]
    errors: dict[Venue, str]
    stats: dict[str, dict[str, Any]] = field(default_factory=dict)

    @property
    def complete(self) -> bool:
        """True only when every venue paginated to its end without error."""
        return not self.errors and all(
            s.get("complete") for s in self.stats.values()
        )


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

    def rejection_reason(
        self, market: NormalizedMarket, now: datetime
    ) -> str | None:
        universe = self.settings.universe

        if market.status is not MarketStatus.OPEN:
            return f"status_{market.status.value}"

        if not market.accepting_orders:
            return "not_accepting_orders"

        if market.settled_result:
            return "already_settled"

        close_time = market.effective_close

        if close_time:
            if close_time <= now:
                return "expired"

            if close_time > now + timedelta(hours=universe.max_time_to_expiry_hours):
                return "beyond_expiry_window"

        if market.open_time and market.open_time > now:
            if not universe.include_pre_event:
                return "pre_event_excluded"
        elif market.open_time and not universe.include_live_events:
            return "live_event_excluded"

        categories = universe.categories
        if isinstance(categories, list) and categories:
            wanted = {str(item).casefold() for item in categories}
            category = (market.category or "").casefold()
            crypto_allowed = universe.crypto_enabled and is_crypto(market)
            if category not in wanted and not crypto_allowed:
                return "category_excluded"

        if not universe.crypto_enabled and is_crypto(market):
            return "crypto_disabled"

        title = market.title.casefold()
        for keyword in universe.exclude_title_keywords:
            if keyword.casefold() in title:
                return "keyword_excluded"

        return None

    def _eligible(self, market: NormalizedMarket, now: datetime) -> bool:
        return self.rejection_reason(market, now) is None

    async def _collect_one(
        self,
        connector: MarketDataConnector,
    ) -> tuple[Venue, list[NormalizedMarket], str | None, dict[str, Any]]:
        markets: list[NormalizedMarket] = []
        filtered: dict[str, int] = {}
        retrieved = 0
        started = time.monotonic()
        error: str | None = None

        try:
            async for market in connector.list_markets():
                retrieved += 1
                reason = self.rejection_reason(market, self.clock.now())
                if reason:
                    filtered[reason] = filtered.get(reason, 0) + 1
                    continue
                markets.append(market)
        except asyncio.CancelledError:
            raise
        except ConnectorError as exc:
            log.warning("Discovery failed for %s: %s", connector.venue.value, exc)
            error = str(exc)
        except Exception as exc:
            log.exception("Discovery failed for %s", connector.venue.value)
            error = str(exc) or exc.__class__.__name__

        provider = dict(getattr(connector, "last_stats", {}) or {})
        # Connectors without pagination stats cannot prove completeness.
        complete = bool(provider.get("complete", False)) and error is None
        stats = {
            "retrieved": retrieved,
            "eligible": len(markets),
            "filtered": sum(filtered.values()),
            "filtered_by_reason": filtered,
            "pages": provider.get("pages", 0),
            "provider": provider,
            "complete": complete,
            "truncated": bool(provider.get("truncated")),
            "error": error,
            "seconds": round(time.monotonic() - started, 2),
        }
        log_event(
            log,
            logging.INFO if complete else logging.WARNING,
            f"Discovery {connector.venue.value}: retrieved={retrieved} "
            f"eligible={len(markets)} complete={complete}",
            component="discovery",
            venue=connector.venue.value,
            **{k: v for k, v in stats.items() if k != "provider"},
        )
        # On error keep what was retrieved, but the result is marked partial.
        return connector.venue, markets, error, stats

    async def discover(self) -> DiscoveryResult:
        results = await asyncio.gather(
            *(self._collect_one(connector) for connector in self.connectors)
        )

        by_venue: dict[Venue, list[NormalizedMarket]] = {
            venue: [] for venue in Venue
        }
        errors: dict[Venue, str] = {}
        stats: dict[str, dict[str, Any]] = {}

        for venue, markets, error, venue_stats in results:
            by_venue[venue] = markets
            stats[venue.value] = venue_stats

            if error:
                errors[venue] = error
            elif not venue_stats["complete"]:
                errors[venue] = "Pagination incomplete (max_pages reached)"

        all_markets = [
            market
            for venue_markets in by_venue.values()
            for market in venue_markets
        ]

        log.info(
            "Discovered %d eligible markets: kalshi=%d polymarket=%d complete=%s",
            len(all_markets),
            len(by_venue.get(Venue.KALSHI, [])),
            len(by_venue.get(Venue.POLYMARKET, [])),
            not errors,
        )

        return DiscoveryResult(
            markets=all_markets,
            by_venue=by_venue,
            errors=errors,
            stats=stats,
        )
