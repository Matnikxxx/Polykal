from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from polykal.config.settings import Settings
from polykal.connectors.base import MarketDataConnector
from polykal.core.models import (
    BookLevel,
    MarketStatus,
    NormalizedMarket,
    OrderBook,
    Side,
    Venue,
)

NOW = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)


class FixedClock:
    def __init__(self, now: datetime = NOW) -> None:
        self._now = now

    def now(self) -> datetime:
        return self._now

    def advance(self, seconds: float) -> None:
        self._now += timedelta(seconds=seconds)


async def no_sleep(_: float) -> None:
    return None


def make_settings(tmp_path: Path, **overrides: Any) -> Settings:
    mappings = tmp_path / "mappings.yaml"
    if not mappings.exists():
        mappings.write_text("mappings: []\n", encoding="utf-8")
    raw: dict[str, Any] = {
        "database": {"path": str(tmp_path / "test.db")},
        "runtime": {"stop_file": str(tmp_path / "STOP"), "log_dir": str(tmp_path / "logs")},
        "matching": {
            "manual_mappings_file": str(mappings),
            "source_equivalence_file": str(tmp_path / "missing.yaml"),
        },
        "execution": {
            "latency_ms_mean": 0,
            "latency_ms_jitter": 1,
            "latency_ms_max": 0,
            "price_drift_ticks_std": "0",
            "liquidity_decay_pct": "0",
            "leg_failure_prob": "0",
            "rng_seed": 7,
        },
        "arbitrage": {"liquidity_haircut_pct": "0"},
        # Real venue fee rates, so tests cover fee-inclusive pricing even
        # though the shipped defaults turn fees off.
        "fees": {"kalshi": {"taker_rate": "0.07", "maker_rate": "0.0025"},
                 "polymarket": {"unverified_fee_policy": "reject",
                                "unverified_upper_bound_rate": "0.10",
                                "per_category_taker_rate": {"Crypto": "0"}}},
        "risk": {
            "max_risk_per_trade_pct": "0.10",
            "max_capital_per_opportunity": "100",
            "max_concurrent_positions": 5,
            "max_book_age_seconds": 60,
            "min_leg_liquidity_contracts": 1,
            "min_net_profit": "0.01",
            "max_slippage_pct": "0.50",
            "max_spread": "0.50",
        },
    }
    for section, values in overrides.items():
        if isinstance(values, dict):
            merged = dict(raw.get(section, {}))
            for key, value in values.items():
                if isinstance(value, dict) and isinstance(merged.get(key), dict):
                    merged[key] = {**merged[key], **value}
                else:
                    merged[key] = value
            raw[section] = merged
        else:
            raw[section] = values
    return Settings(**raw)


def market(
    venue: Venue,
    market_id: str,
    title: str,
    *,
    close: datetime | None = None,
    source: str = "https://example.com/source",
    category: str = "Crypto",
    status: MarketStatus = MarketStatus.OPEN,
    open_time: datetime | None = None,
) -> NormalizedMarket:
    return NormalizedMarket(
        venue=venue,
        market_id=market_id,
        title=title,
        category=category,
        status=status,
        yes_token=f"{market_id}-yes",
        no_token=f"{market_id}-no",
        open_time=open_time,
        close_time=close or NOW + timedelta(hours=2),
        resolution_source=source,
        accepting_orders=status is MarketStatus.OPEN,
        fetched_at=NOW,
    )


def book(
    venue: Venue,
    market_id: str,
    side: Side,
    asks: list[tuple[str, int]],
    bids: list[tuple[str, int]] | None = None,
    fetched_at: datetime = NOW,
) -> OrderBook:
    return OrderBook(
        venue=venue,
        market_id=market_id,
        side=side,
        asks=[BookLevel(price=Decimal(p), size=Decimal(s)) for p, s in asks],
        bids=[BookLevel(price=Decimal(p), size=Decimal(s)) for p, s in (bids or [])],
        fetched_at=fetched_at,
    )


class FakeConnector(MarketDataConnector):
    def __init__(
        self,
        venue: Venue,
        markets: list[NormalizedMarket] | None = None,
        books: dict[tuple[str, Side], OrderBook] | None = None,
        results: dict[str, str] | None = None,
        complete: bool = True,
    ) -> None:
        self.venue = venue
        self.markets = markets or []
        self.books = books or {}
        self.results = results or {}
        self.complete = complete
        self.last_stats: dict[str, Any] = {}
        self.book_calls = 0

    async def list_markets(self):
        self.last_stats = {"pages": 1, "complete": self.complete, "truncated": not self.complete}
        for item in self.markets:
            yield item

    async def get_order_book(self, market: NormalizedMarket, side: Side) -> OrderBook:
        self.book_calls += 1
        found = self.books.get((market.market_id, side))
        if isinstance(found, list):  # scripted sequence; last entry repeats
            found = found.pop(0) if len(found) > 1 else found[0]
        if found is None:
            raise RuntimeError("no book")
        return found.model_copy(deep=True)

    async def get_market_result(self, market_id: str) -> str | None:
        return self.results.get(market_id)


@pytest.fixture
def clock() -> FixedClock:
    return FixedClock()


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return make_settings(tmp_path)


def standard_books(py="0.40", kn="0.50", size=100):
    from polykal.core.models import Side as S, Venue as V

    return {
        (V.POLYMARKET, S.YES): book(V.POLYMARKET, "P", S.YES, [(py, size)], bids=[("0.30", 500)]),
        (V.KALSHI, S.NO): book(V.KALSHI, "K", S.NO, [(kn, size)], bids=[("0.45", 500)]),
        (V.KALSHI, S.YES): book(V.KALSHI, "K", S.YES, [("0.62", size)], bids=[("0.48", 500)]),
        (V.POLYMARKET, S.NO): book(V.POLYMARKET, "P", S.NO, [("0.61", size)], bids=[("0.55", 500)]),
    }


def make_opportunity(settings, clock, books=None, polarity="same"):
    """Direction A: buy Polymarket YES at 0.40 + Kalshi NO at 0.50."""
    from polykal.arbitrage.engine import ArbitrageEngine
    from polykal.core.models import MatchDecision, MatchStatus, Venue as V

    match = MatchDecision(
        match_id="match-1", kalshi_market_id="K", polymarket_market_id="P",
        status=MatchStatus.APPROVED, confidence=Decimal("1"), method="test",
        created_at=clock.now(), polarity=polarity,
    )
    books = books or standard_books()
    opps = ArbitrageEngine(settings, clock).evaluate(
        match, market(V.KALSHI, "K", "t"), market(V.POLYMARKET, "P", "t"), books
    )
    return next(o for o in opps if o.direction == "A"), books
