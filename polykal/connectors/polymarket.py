from __future__ import annotations

import asyncio
import time
import json
import logging
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, AsyncIterator

from ..config.settings import PolyConnCfg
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
BOOK_LEVELS = 100
PAGE_SIZE = 500  # events per /events/keyset page (markets come nested)

def _decode_list(value: Any) -> list[Any]:
    if isinstance(value, list):
        return value
    if isinstance(value, str):
        try:
            decoded = json.loads(value)
            return decoded if isinstance(decoded, list) else []
        except json.JSONDecodeError:
            return []
    return []


def _optional_decimal(value: Any) -> Decimal | None:
    if value is None or value == "":
        return None
    try:
        return D(value)
    except Exception:
        return None


# Binary outcome labels treated as YES / NO. Up/Down crypto markets resolve
# "Up" exactly like a YES on "will the price be up".
_OUTCOME_ALIASES = {"yes": ("yes", "up"), "no": ("no", "down")}


def _find_token(outcomes: list[Any], token_ids: list[Any], wanted: str) -> str | None:
    labels = [str(outcome).strip().lower() for outcome in outcomes]
    if len(labels) != 2:
        return None
    for alias in _OUTCOME_ALIASES.get(wanted, (wanted,)):
        if alias in labels:
            index = labels.index(alias)
            if index < len(token_ids):
                return str(token_ids[index])
    return None


def _iso_z(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


class PolymarketConnector(MarketDataConnector):
    venue = Venue.POLYMARKET

    def __init__(
        self,
        config: PolyConnCfg,
        window_hours: int = WINDOW_HOURS,
        include_sports: bool = True,
    ) -> None:
        self.config = config
        self.window_hours = window_hours
        self.include_sports = include_sports
        # Batch-fetched books, consumed once and only while fresh.
        self._prefetched: dict[str, tuple[float, dict[str, Any], datetime]] = {}
        self.gamma = ReadOnlyHttpClient(
            venue="polymarket-gamma",
            base_url=config.gamma_url,
            requests_per_second=config.requests_per_second,
            timeout_seconds=config.timeout_seconds,
            max_retries=config.max_retries,
        )
        self.clob = ReadOnlyHttpClient(
            venue="polymarket-clob",
            base_url=config.clob_url,
            requests_per_second=config.requests_per_second,
            timeout_seconds=config.timeout_seconds,
            max_retries=config.max_retries,
        )
        self.last_stats: dict[str, Any] = {}

    def _normalise_market(
        self, raw: dict[str, Any], event: dict[str, Any] | None = None
    ) -> NormalizedMarket:
        outcomes = _decode_list(raw.get("outcomes"))
        token_ids = _decode_list(raw.get("clobTokenIds"))
        closed = bool(raw.get("closed"))
        active = bool(raw.get("active", not closed))
        status = (
            MarketStatus.CLOSED if closed
            else (MarketStatus.OPEN if active else MarketStatus.UNKNOWN)
        )
        condition_id = str(raw.get("conditionId") or raw.get("id") or "")

        category = raw.get("category")
        schedule = raw.get("feeSchedule")
        if raw.get("feesEnabled") is False:
            fee_rate = D(0)
        elif isinstance(schedule, dict) and schedule.get("rate") is not None and schedule.get("exponent", 1) == 1:
            fee_rate = D(str(schedule["rate"]))
        else:
            fee_rate = None  # unknown: the configured taker_rate applies
        events = raw.get("events") or ([event] if event else [])
        if not category and events and isinstance(events[0], dict):
            category = events[0].get("category")

        end_ts = parse_ts(raw.get("endDate"))
        yes_token = _find_token(outcomes, token_ids, "yes")
        no_token = _find_token(outcomes, token_ids, "no")
        yes_label = no_label = None
        labels = [str(o).strip() for o in outcomes]
        sports_type = raw.get("sportsMarketType") or None
        teams = [
            str(t.get("name")) for t in ((event or {}).get("teams") or [])
            if isinstance(t, dict) and t.get("name")
        ]
        if (
            self.include_sports
            and yes_token is None
            and len(labels) == 2
            and len(token_ids) == 2
            and labels[0].casefold() != labels[1].casefold()
        ):
            # Named outcomes (e.g. two teams): first outcome is treated as YES.
            # Only the sports matcher may pair these; see matcher.compare.
            yes_token, no_token = str(token_ids[0]), str(token_ids[1])
            yes_label, no_label = labels

        return NormalizedMarket(
            venue=self.venue,
            market_id=condition_id,
            event_id=(
                str(events[0].get("id"))
                if events and isinstance(events[0], dict) and events[0].get("id")
                else None
            ),
            title=str(raw.get("question") or condition_id),
            description=raw.get("description"),
            category=category,
            fee_rate=fee_rate,
            status=status,
            outcomes=[str(o) for o in outcomes] or ["YES", "NO"],
            yes_token=yes_token,
            no_token=no_token,
            yes_label=yes_label,
            no_label=no_label,
            slug=raw.get("slug") or None,
            sports_type=sports_type,
            game_start=parse_ts(raw.get("gameStartTime")) if sports_type else None,
            participants=teams if sports_type else [],
            group_label=raw.get("groupItemTitle") or None,
            line=_optional_decimal(raw.get("line")) if sports_type else None,
            open_time=parse_ts(raw.get("startDate")),
            close_time=end_ts,
            expiration_time=end_ts,
            strike_type=StrikeType.NONE,
            resolution_source=raw.get("resolutionSource"),
            rules=raw.get("description"),
            volume=_optional_decimal(raw.get("volumeNum") or raw.get("volume")),
            liquidity=_optional_decimal(raw.get("liquidityNum") or raw.get("liquidity")),
            accepting_orders=bool(raw.get("acceptingOrders", active and not closed)),
            fetched_at=datetime.now(timezone.utc),
        )

    async def list_markets(self) -> AsyncIterator[NormalizedMarket]:
        """Pages /events/keyset (500 events per page, markets nested) so the
        whole universe fits in max_pages, and sports markets keep their event
        context (teams, kickoff). Close-time slices are paged concurrently."""
        now = datetime.now(timezone.utc)
        stats: dict[str, Any] = {
            "raw": 0, "no_tokens": 0, "not_accepting": 0,
            "stale_games": 0, "yielded": 0, "pages": 0, "events": 0,
            "slices": 0, "complete": False, "truncated": False,
        }
        self.last_stats = stats
        slices = time_slices(now, self.window_hours)
        stats["slices"] = len(slices)
        results = await asyncio.gather(
            *(self._list_slice(lo, hi, now, stats) for lo, hi in slices)
        )
        stats["complete"] = all(complete for _, complete in results)
        stats["truncated"] = not stats["complete"]
        seen: set[str] = set()
        for markets, _ in results:
            for market in markets:
                if market.market_id in seen:
                    continue  # slice edges overlap
                seen.add(market.market_id)
                stats["yielded"] += 1
                yield market
        log.info(
            "Polymarket fetch: slices=%d pages=%d events=%d raw=%d usable=%d "
            "no_yes_no_tokens=%d stale_games=%d not_accepting=%d%s",
            stats["slices"], stats["pages"], stats["events"], stats["raw"],
            stats["yielded"], stats["no_tokens"], stats["stale_games"],
            stats["not_accepting"], " TRUNCATED at max_pages" if stats["truncated"] else "",
        )

    async def _list_slice(
        self, lo: datetime, hi: datetime, now: datetime, stats: dict[str, Any]
    ) -> tuple[list[NormalizedMarket], bool]:
        out: list[NormalizedMarket] = []
        after_cursor: str | None = None
        page_size = max(1, min(self.config.page_limit, PAGE_SIZE))
        for _ in range(self.config.max_pages):
            params: dict[str, Any] = {
                "limit": page_size,
                "closed": "false",
                "end_date_min": _iso_z(lo),
                "end_date_max": _iso_z(hi),
            }
            if after_cursor:
                params["after_cursor"] = after_cursor

            data = await self.gamma.get_json("/events/keyset", params=params)
            events = (
                data.get("events", [])
                if isinstance(data, dict)
                else (data if isinstance(data, list) else [])
            )
            if not events:
                return out, True

            stats["pages"] += 1
            for event in events:
                if not isinstance(event, dict):
                    continue
                stats["events"] += 1
                for raw in event.get("markets") or []:
                    if not isinstance(raw, dict) or raw.get("closed"):
                        continue
                    stats["raw"] += 1
                    market = self._normalise_market(raw, event)
                    if not market.market_id:
                        continue
                    if not (market.yes_token and market.no_token):
                        stats["no_tokens"] += 1
                        continue
                    if market.game_start and market.game_start < now - timedelta(hours=12):
                        stats["stale_games"] += 1  # finished game left open
                        continue
                    if not market.accepting_orders:
                        stats["not_accepting"] += 1
                        continue
                    out.append(market)

            next_cursor = data.get("next_cursor") if isinstance(data, dict) else None
            if not next_cursor:
                return out, True
            if next_cursor == after_cursor:
                raise ConnectorError(
                    self.venue.value, "Pagination cursor did not advance"
                )
            after_cursor = next_cursor
        return out, False

    @staticmethod
    def _parse_levels(raw_levels: Any) -> list[BookLevel]:
        # Prices/sizes are Decimals checked below: skip pydantic re-validation (hot path).
        result: list[BookLevel] = []
        if not isinstance(raw_levels, list):
            return result
        for item in raw_levels:
            if not isinstance(item, dict):
                continue
            try:
                price = D(item.get("price"))
                size = D(item.get("size"))
            except Exception:
                continue
            if D(0) <= price <= D(1) and size > 0:
                result.append(BookLevel.model_construct(price=price, size=size))
        return result

    BATCH_SIZE = 500  # POST /books: 500 tokens per call (1000 -> "Payload exceeds the limit", tested live)

    async def prefetch_order_books(self, markets: list[NormalizedMarket], replace: bool = True) -> int:
        """Many YES-token books per request via the read-only POST /books
        lookup. The next get_order_book(YES) for a market consumes its entry."""
        if replace:  # the fast up/down loop adds to the scan's snapshot
            self._prefetched.clear()
        tokens = list(dict.fromkeys(m.yes_token for m in markets if m.yes_token))
        chunks = [tokens[i:i + self.BATCH_SIZE] for i in range(0, len(tokens), self.BATCH_SIZE)]

        async def one(chunk: list[str]) -> None:
            data = await self.clob.readonly_post_json(
                "/books", [{"token_id": t} for t in chunk]
            )
            fetched = datetime.now(timezone.utc)
            for item in data if isinstance(data, list) else []:
                if isinstance(item, dict) and item.get("asset_id") in chunk:
                    self._prefetched[str(item["asset_id"])] = (time.monotonic(), item, fetched)

        results = await asyncio.gather(*(one(c) for c in chunks), return_exceptions=True)
        failed = [r for r in results if isinstance(r, Exception)]
        if failed:
            log.warning("Polymarket batch books: %d of %d requests failed: %s",
                        len(failed), len(chunks), failed[0])
        return len(self._prefetched)

    def book_signature(self, market: NormalizedMarket) -> int | None:
        """Identity of this scan's batch book (None if not prefetched)."""
        cached = self._prefetched.get(market.yes_token or "")
        if not cached or time.monotonic() - cached[0] >= PREFETCH_TTL:
            return None
        item = cached[1]
        return hash(repr((item.get("bids"), item.get("asks"))))

    def discard_prefetched(self, market: NormalizedMarket) -> None:
        self._prefetched.pop(market.yes_token or "", None)

    async def get_order_books(self, market: NormalizedMarket) -> dict[Side, OrderBook]:
        """Both sides from the YES token's book: the NO book is its mirror
        (NO asks = 1 - YES bids, NO bids = 1 - YES asks), verified on live data."""
        yes = await self.get_order_book(market, Side.YES)
        mirror = lambda levels: [  # noqa: E731
            BookLevel.model_construct(price=D(1) - level.price, size=level.size) for level in levels
        ]
        no = OrderBook(
            venue=self.venue, market_id=market.market_id, side=Side.NO,
            bids=sorted(mirror(yes.asks), key=lambda l: l.price, reverse=True),
            asks=sorted(mirror(yes.bids), key=lambda l: l.price),
            source_ts=yes.source_ts, fetched_at=yes.fetched_at,
        )
        return {Side.YES: yes, Side.NO: no}

    async def get_order_book(self, market: NormalizedMarket, side: Side) -> OrderBook:
        token = market.yes_token if side is Side.YES else market.no_token
        if not token:
            raise ValueError(f"Missing {side.value} token for {market.market_id}")
        cached = self._prefetched.get(token) if side is Side.YES else None
        data = cached[1] if cached and time.monotonic() - cached[0] < PREFETCH_TTL else None
        fetched_at = cached[2] if data is not None else None
        if data is None:
            data = await self.clob.get_json("/book", params={"token_id": token})
        # Books can hold hundreds of 0.1c levels; pricing reads at most
        # arbitrage.depth_levels (20), so keep the best 100.
        bids = sorted(
            self._parse_levels(data.get("bids", [])),
            key=lambda level: level.price, reverse=True,
        )[:BOOK_LEVELS]
        asks = sorted(
            self._parse_levels(data.get("asks", [])),
            key=lambda level: level.price,
        )[:BOOK_LEVELS]
        # The CLOB "timestamp" is when the book last changed, not when it was
        # served: a quiet book can be hours "old" yet current. Staleness is
        # judged from fetched_at instead.
        source_ts = None
        return OrderBook(
            venue=self.venue,
            market_id=market.market_id,
            side=side,
            bids=bids,
            asks=asks,
            source_ts=source_ts,
            fetched_at=fetched_at or datetime.now(timezone.utc),
        )

    async def get_market_result(self, market_id: str) -> str | None:
        """Settled outcome 'YES'/'NO', or None while unresolved."""
        data = await self.gamma.get_json(
            "/markets", params={"condition_ids": market_id, "closed": "true"}
        )
        items = data if isinstance(data, list) else (
            data.get("markets", []) if isinstance(data, dict) else []
        )
        for raw in items:
            if not isinstance(raw, dict):
                continue
            if str(raw.get("conditionId") or "") != market_id or not raw.get("closed"):
                continue
            outcomes = [str(o).strip().lower() for o in _decode_list(raw.get("outcomes"))]
            prices = [D(p) for p in _decode_list(raw.get("outcomePrices"))]
            yes_label = next((o for o in ("yes", "up") if o in outcomes), None)
            if len(outcomes) != len(prices):
                return None
            if yes_label is not None:
                yes_index = outcomes.index(yes_label)
            elif len(outcomes) == 2 and outcomes[0] != outcomes[1]:
                yes_index = 0  # named outcomes: first outcome is YES (see _normalise_market)
            else:
                return None
            yes_price = prices[yes_index]
            if yes_price == D(1):
                return "YES"
            if yes_price == D(0):
                return "NO"
        return None

    async def close(self) -> None:
        await self.gamma.close()
        await self.clob.close()