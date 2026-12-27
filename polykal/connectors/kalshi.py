from __future__ import annotations

import asyncio
import time

import logging
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, AsyncIterator

from ..config.settings import KalshiConnCfg
from ..core.clock import parse_ts
from ..core.models import (
    BookLevel, MarketStatus, NormalizedMarket, OrderBook, Side, StrikeType, Venue,
)
from ..core.errors import ConnectorError
from ..core.money import D
from .base import MarketDataConnector, time_slices
from .http import ReadOnlyHttpClient

log = logging.getLogger(__name__)

WINDOW_HOURS = 240
# A batch snapshot serves the whole scan; books carry their real fetch
# time, so risk.max_book_age_seconds still rejects stale ones.
PREFETCH_TTL = 30.0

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

    def __init__(
        self,
        config: KalshiConnCfg,
        window_hours: int = WINDOW_HOURS,
        include_sports: bool = True,
    ) -> None:
        self.config = config
        self.window_hours = window_hours
        self.include_sports = include_sports
        # Batch-fetched books, consumed once and only while fresh.
        self._prefetched: dict[str, tuple[float, dict[str, Any], datetime]] = {}
        # Last full read: Kalshi throttles hard (~3 big pages/s), so between full
        # reads only markets created since the previous read are fetched.
        self._known: dict[str, NormalizedMarket] | None = None
        self._known_complete = False
        self._last_full = 0.0
        self._read_from: datetime | None = None
        self.last_stats: dict[str, Any] = {}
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
            yes_label=raw.get("yes_sub_title") or None,
            no_label=raw.get("no_sub_title") or None,
            fetched_at=datetime.now(timezone.utc),
        )

    async def list_markets(self) -> AsyncIterator[NormalizedMarket]:
        stats: dict[str, Any] = {
            "pages": 0, "raw": 0, "yielded": 0, "excluded_sports": 0,
            "invalid": 0, "slices": 0, "complete": False, "truncated": False,
            "mode": "full", "new": 0,
        }
        self.last_stats = stats
        now = datetime.now(timezone.utc)
        full_due = (
            self._known is None
            or time.monotonic() - self._last_full >= self.config.full_refresh_seconds
        )
        if full_due:
            slices = time_slices(now, self.window_hours)
            stats["slices"] = len(slices)
            results = await asyncio.gather(
                *(self._list_slice({"min_close_ts": int(lo.timestamp()),
                                    "max_close_ts": int(hi.timestamp())}, stats)
                  for lo, hi in slices)
            )
            known: dict[str, NormalizedMarket] = {}
            for markets, _ in results:
                for market in markets:
                    known.setdefault(market.market_id, market)  # slice edges overlap
            self._known = known
            self._known_complete = all(complete for _, complete in results)
            self._last_full = time.monotonic()
        else:
            stats["mode"] = "incremental"
            # Created-time and close-time filters cannot be combined: filter here.
            since = self._read_from - timedelta(minutes=2)
            # Short windows (15-minute / hourly up/down) are created a day ahead
            # and only open when the window starts, so a created-since read misses
            # them until the next full read. Re-read everything closing within
            # the hour too (~4 pages).
            (created, ok_created), (soon, ok_soon) = await asyncio.gather(
                self._list_slice({"min_created_ts": int(since.timestamp())}, stats),
                self._list_slice({"min_close_ts": int(now.timestamp()),
                                  "max_close_ts": int((now + timedelta(hours=1)).timestamp())},
                                 stats),
            )
            fresh, complete = created + soon, ok_created and ok_soon
            horizon = now + timedelta(hours=self.window_hours)
            for market in fresh:
                close = market.close_time  # same field the full read filters on
                if close is not None and now <= close <= horizon:
                    stats["new"] += market.market_id not in self._known
                    self._known[market.market_id] = market
            self._known_complete = self._known_complete and complete
        self._read_from = now
        # Drop markets whose close time has passed since the last full read.
        for market_id in [
            k for k, m in self._known.items()
            if (m.close_time or now) < now
        ]:
            del self._known[market_id]

        stats["complete"] = self._known_complete
        stats["truncated"] = not self._known_complete
        if stats["truncated"]:
            log.warning(
                "Kalshi discovery stopped at max_pages=%d; more markets exist",
                self.config.max_pages,
            )
        for market in list(self._known.values()):
            stats["yielded"] += 1
            yield market

    async def _list_slice(
        self, window: dict[str, int], stats: dict[str, Any]
    ) -> tuple[list[NormalizedMarket], bool]:
        out: list[NormalizedMarket] = []
        cursor: str | None = None
        for _ in range(self.config.max_pages):
            params: dict[str, Any] = {
                "limit": self.config.page_limit,
                "status": "open",
                "mve_filter": "exclude",  # skip ~40k multi-leg parlay markets
                **window,
            }
            if cursor:
                params["cursor"] = cursor

            data = await self.http.get_json("/markets", params=params)
            if not isinstance(data, dict) or not isinstance(
                data.get("markets", []), list
            ):
                raise ConnectorError(self.venue.value, "Unexpected /markets payload")
            stats["pages"] += 1

            for raw in data.get("markets") or []:
                stats["raw"] += 1
                if not isinstance(raw, dict):
                    stats["invalid"] += 1
                    continue
                market = self._normalise_market(raw)
                if not market.market_id:
                    stats["invalid"] += 1
                    continue
                if not self.include_sports and _is_sports_series(market.market_id):
                    stats["excluded_sports"] += 1
                    continue
                out.append(market)

            next_cursor = data.get("cursor")
            if not next_cursor:
                return out, True
            if next_cursor == cursor:
                raise ConnectorError(
                    self.venue.value, "Pagination cursor did not advance"
                )
            cursor = str(next_cursor)
        return out, False

    @staticmethod
    def _parse_levels(raw_levels: Any) -> list[BookLevel]:
        # Prices/sizes are Decimals checked below: skip pydantic re-validation (hot path).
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
                levels.append(BookLevel.model_construct(price=price, size=size))
        return levels

    BATCH_SIZE = 100  # /markets/orderbooks: 100 tickers per call (120 -> HTTP 400, tested live)

    async def prefetch_order_books(self, markets: list[NormalizedMarket], replace: bool = True) -> int:
        """Fetch many books with one request per BATCH_SIZE markets. Pricing in
        the same scan reads them (a market in several pairs is fetched once);
        execution calls discard_prefetched() first so its legs are fresh."""
        if replace:  # the fast up/down loop adds to the scan's snapshot
            self._prefetched.clear()
        tickers = list(dict.fromkeys(m.market_id for m in markets))
        chunks = [tickers[i:i + self.BATCH_SIZE] for i in range(0, len(tickers), self.BATCH_SIZE)]

        async def one(chunk: list[str]) -> None:
            data = await self.http.get_json(
                "/markets/orderbooks", params=[("tickers", t) for t in chunk]
            )
            fetched = datetime.now(timezone.utc)
            for item in (data.get("orderbooks") or []) if isinstance(data, dict) else []:
                if isinstance(item, dict) and item.get("ticker") in chunk:
                    self._prefetched[item["ticker"]] = (time.monotonic(), item, fetched)

        results = await asyncio.gather(*(one(c) for c in chunks), return_exceptions=True)
        failed = [r for r in results if isinstance(r, Exception)]
        if failed:
            log.warning("Kalshi batch books: %d of %d requests failed: %s",
                        len(failed), len(chunks), failed[0])
        return len(self._prefetched)

    def book_signature(self, market: NormalizedMarket) -> int | None:
        """Identity of this scan's batch book (None if not prefetched)."""
        cached = self._prefetched.get(market.market_id)
        if not cached or time.monotonic() - cached[0] >= PREFETCH_TTL:
            return None
        return hash(repr(cached[1].get("orderbook_fp") or cached[1].get("orderbook")))

    def discard_prefetched(self, market: NormalizedMarket) -> None:
        self._prefetched.pop(market.market_id, None)

    async def get_order_books(self, market: NormalizedMarket) -> dict[Side, OrderBook]:
        """Both outcome books from a single request (or a prefetched batch)."""
        cached = self._prefetched.get(market.market_id)
        data = cached[1] if cached and time.monotonic() - cached[0] < PREFETCH_TTL else None
        now = cached[2] if data is not None else None
        if data is None:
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
        now = now or datetime.now(timezone.utc)

        def asks_from(bids: list[BookLevel]) -> list[BookLevel]:
            return sorted(
                [BookLevel.model_construct(price=D(1) - level.price, size=level.size) for level in bids],
                key=lambda level: level.price,
            )

        return {
            Side.YES: OrderBook(
                venue=self.venue, market_id=market.market_id, side=Side.YES,
                bids=yes_bids, asks=asks_from(no_bids), source_ts=None, fetched_at=now,
            ),
            Side.NO: OrderBook(
                venue=self.venue, market_id=market.market_id, side=Side.NO,
                bids=no_bids, asks=asks_from(yes_bids), source_ts=None, fetched_at=now,
            ),
        }

    async def get_order_book(self, market: NormalizedMarket, side: Side) -> OrderBook:
        return (await self.get_order_books(market))[side]

    async def get_market_result(self, market_id: str) -> str | None:
        """Settled outcome 'YES'/'NO', a YES payout such as '0.61', or None."""
        data = await self.http.get_json(f"/markets/{market_id}")
        raw = data.get("market", data) if isinstance(data, dict) else {}
        status = str(raw.get("status") or "").lower()
        result = str(raw.get("result") or "").lower()
        if status in {"settled", "finalized", "determined"} and result in {"yes", "no"}:
            return result.upper()
        # Player did not play / game cancelled: YES is paid a fixed fair price.
        value = raw.get("settlement_value_dollars")
        if status in {"settled", "finalized"} and result == "scalar" and value is not None:
            return str(D(value))
        return None

    async def close(self) -> None:
        await self.http.close()