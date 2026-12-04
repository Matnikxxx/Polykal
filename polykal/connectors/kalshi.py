from __future__ import annotations

import logging
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, AsyncIterator

from ..config.settings import KalshiConnCfg
from ..core.clock import parse_ts
from ..core.models import (
    BookLevel, MarketStatus, NormalizedMarket, OrderBook, Side, StrikeType, Venue,
)
from ..core.money import D
from .base import MarketDataConnector
from .http import ReadOnlyHttpClient

log = logging.getLogger(__name__)

WINDOW_HOURS = 240

# Sports / live-prop series prefixes that cannot cross-match Polymarket
# binaries. Centrally editable.
_SPORTS_SERIES_PREFIXES = (
    "KXNFL", "KXNBA", "KXNCAAF", "KXNCAAB", "KXNHL", "KXMLB",
    "KXSERIEA", "KXEPL", "KXLALIGA", "KXLIGUE", "KXBUND",
    "KXUEL", "KXUCL", "KXSOCCER", "KXTENNIS", "KXGOLF",
    "KXWTA", "KXATP", "KXLIGUE1", "KXUFC", "KXBILLBOARD",
    "KXNETFLIX",
)


def _is_sports_series(ticker: str) -> bool:
    upper = ticker.upper()
    return any(upper.startswith(p) for p in _SPORTS_SERIES_PREFIXES)


def _status(raw: str | None) -> MarketStatus:
    value = (raw or "").lower()
    if value in {"open", "active"}:
        return MarketStatus.OPEN
    if value in {"closed", "finalized"}:
        return MarketStatus.CLOSED
    if value in {"settled", "determined"}:
        return MarketStatus.SETTLED
    return MarketStatus.UNKNOWN


def _strike_type(raw: str | None) -> StrikeType:
    value = (raw or "").lower().replace("-", "_")
    mapping = {
        "greater": StrikeType.GREATER,
        "greater_than": StrikeType.GREATER,
        "greater_or_equal": StrikeType.GREATER_EQ,
        "less": StrikeType.LESS,
        "less_than": StrikeType.LESS,
        "less_or_equal": StrikeType.LESS_EQ,
        "between": StrikeType.BETWEEN,
        "custom": StrikeType.CUSTOM,
    }
    return mapping.get(value, StrikeType.NONE)


def _optional_decimal(value: Any) -> Decimal | None:
    if value is None or value == "":
        return None
    try:
        return D(value)
    except Exception:
        return None


class KalshiConnector(MarketDataConnector):
    venue = Venue.KALSHI

    def __init__(self, config: KalshiConnCfg) -> None:
        self.config = config
        self.http = ReadOnlyHttpClient(
            venue=self.venue.value,
            base_url=config.base_url,
            requests_per_second=config.requests_per_second,
            timeout_seconds=config.timeout_seconds,
            max_retries=config.max_retries,
        )

    def _normalise_market(self, raw: dict[str, Any]) -> NormalizedMarket:
        ticker = str(raw.get("ticker") or raw.get("market_ticker") or "")
        event_ticker = raw.get("event_ticker")
        return NormalizedMarket(
            venue=self.venue,
            market_id=ticker,
            event_id=str(event_ticker) if event_ticker else None,
            title=str(raw.get("title") or raw.get("subtitle") or ticker),
            description=raw.get("subtitle") or raw.get("rules_primary"),
            category=raw.get("category"),
            status=_status(raw.get("status")),
            outcomes=["YES", "NO"],
            yes_token=ticker,
            no_token=ticker,
            open_time=parse_ts(raw.get("open_time")),
            close_time=parse_ts(raw.get("close_time")),
            expiration_time=parse_ts(
                raw.get("expiration_time") or raw.get("expected_expiration_time")
            ),
            strike_type=_strike_type(raw.get("strike_type")),
            floor_strike=_optional_decimal(raw.get("floor_strike")),
            cap_strike=_optional_decimal(raw.get("cap_strike")),
            underlying=raw.get("underlying"),
            resolution_source=raw.get("settlement_source_url") or raw.get("settlement_source"),
            rules=raw.get("rules_primary"),
            volume=_optional_decimal(raw.get("volume")),
            liquidity=_optional_decimal(raw.get("liquidity")),
            accepting_orders=_status(raw.get("status")) == MarketStatus.OPEN,
            settled_result=raw.get("result"),
            fetched_at=datetime.now(timezone.utc),
        )

    async def list_markets(self) -> AsyncIterator[NormalizedMarket]:
        cursor: str | None = None

        for _ in range(self.config.max_pages):
            now_ts = int(datetime.now(timezone.utc).timestamp())
            params: dict[str, Any] = {
                "limit": self.config.page_limit,
                "status": "open",
                "min_close_ts": now_ts,
                "max_close_ts": now_ts + WINDOW_HOURS * 3600,
                "mve_filter": "exclude",
            }
            if cursor:
                params["cursor"] = cursor

            data = await self.http.get_json("/markets", params=params)
            markets = data.get("markets", []) if isinstance(data, dict) else []

            for raw in markets:
                if not isinstance(raw, dict):
                    continue
                market = self._normalise_market(raw)
                if not market.market_id:
                    continue
                if _is_sports_series(market.market_id):
                    continue
                yield market

            next_cursor = data.get("cursor") if isinstance(data, dict) else None
            if not next_cursor or next_cursor == cursor:
                break
            cursor = str(next_cursor)

    @staticmethod
    def _parse_levels(raw_levels: Any) -> list[BookLevel]:
        levels: list[BookLevel] = []
        if not isinstance(raw_levels, list):
            return levels
        for item in raw_levels:
            if isinstance(item, (list, tuple)) and len(item) >= 2:
                raw_p = item[0]
                price = D(str(raw_p))
                if price > D(1):
                    price = price / D(100)
                size = D(item[1])
            elif isinstance(item, dict):
                raw_price = item.get("price", item.get("price_cents"))
                raw_size = item.get("quantity", item.get("size", 0))
                price = D(str(raw_price)) if raw_price is not None else D(0)
                if price > D(1):
                    price = price / D(100)
                size = D(raw_size)
            else:
                continue
            if D(0) <= price <= D(1) and size > 0:
                levels.append(BookLevel(price=price, size=size))
        return levels

    async def get_order_book(self, market: NormalizedMarket, side: Side) -> OrderBook:
        data = await self.http.get_json(
            f"/markets/{market.market_id}/orderbook",
            params={"depth": 100},
        )
        # API returns orderbook_fp with yes_dollars / no_dollars keys
        root = (
            data.get("orderbook_fp") or data.get("orderbook", data)
        ) if isinstance(data, dict) else {}

        yes_bids = self._parse_levels(root.get("yes_dollars") or root.get("yes", []))
        no_bids = self._parse_levels(root.get("no_dollars") or root.get("no", []))

        yes_bids.sort(key=lambda level: level.price, reverse=True)
        no_bids.sort(key=lambda level: level.price, reverse=True)
        now = datetime.now(timezone.utc)

        if side is Side.YES:
            asks = sorted(
                [BookLevel(price=D(1) - level.price, size=level.size) for level in no_bids],
                key=lambda level: level.price,
            )
            return OrderBook(
                venue=self.venue, market_id=market.market_id, side=side,
                bids=yes_bids, asks=asks, source_ts=None, fetched_at=now,
            )

        asks = sorted(
            [BookLevel(price=D(1) - level.price, size=level.size) for level in yes_bids],
            key=lambda level: level.price,
        )
        return OrderBook(
            venue=self.venue, market_id=market.market_id, side=side,
            bids=no_bids, asks=asks, source_ts=None, fetched_at=now,
        )

    async def close(self) -> None:
        await self.http.close()