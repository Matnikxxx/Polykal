from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from enum import Enum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from .money import D


class Venue(str, Enum):
    KALSHI = "kalshi"
    POLYMARKET = "polymarket"


class Side(str, Enum):
    YES = "YES"
    NO = "NO"

    @property
    def other(self) -> "Side":
        return Side.NO if self is Side.YES else Side.YES


class StrikeType(str, Enum):
    GREATER = "greater"
    GREATER_EQ = "greater_or_equal"
    LESS = "less"
    LESS_EQ = "less_or_equal"
    BETWEEN = "between"
    CUSTOM = "custom"
    NONE = "none"


class MarketStatus(str, Enum):
    OPEN = "open"
    CLOSED = "closed"
    SETTLED = "settled"
    UNKNOWN = "unknown"


class Base(BaseModel):
    model_config = ConfigDict(arbitrary_types_allowed=True, extra="forbid")


class NormalizedMarket(Base):
    venue: Venue
    market_id: str
    event_id: str | None = None
    title: str
    description: str | None = None
    category: str | None = None
    status: MarketStatus = MarketStatus.UNKNOWN
    outcomes: list[str] = Field(default_factory=lambda: ["YES", "NO"])
    yes_token: str | None = None
    no_token: str | None = None
    open_time: datetime | None = None
    close_time: datetime | None = None
    expiration_time: datetime | None = None
    strike_type: StrikeType = StrikeType.NONE
    floor_strike: Decimal | None = None
    cap_strike: Decimal | None = None
    underlying: str | None = None
    resolution_source: str | None = None
    rules: str | None = None
    volume: Decimal | None = None
    liquidity: Decimal | None = None
    accepting_orders: bool = True
    settled_result: str | None = None
    # Outcome names when they are not plain Yes/No (e.g. team names).
    yes_label: str | None = None
    no_label: str | None = None
    slug: str | None = None
    # Sports metadata (Polymarket game events): market type, kickoff, teams,
    # and the outcome a Yes/No market is about (e.g. "Arsenal", "Draw (...)").
    sports_type: str | None = None
    game_start: datetime | None = None
    participants: list[str] = Field(default_factory=list)
    group_label: str | None = None
    line: Decimal | None = None  # spread / total line (Polymarket "line")
    fee_rate: Decimal | None = None  # Polymarket taker rate from the market's feeSchedule
    fetched_at: datetime

    @property
    def effective_close(self) -> datetime | None:
        return self.expiration_time or self.close_time


class BookLevel(Base):
    price: Decimal
    size: Decimal

    @field_validator("price", "size", mode="before")
    @classmethod
    def _dec(cls, v: Any) -> Decimal:
        return D(v)


class OrderBook(Base):
    venue: Venue
    market_id: str
    side: Side
    bids: list[BookLevel] = Field(default_factory=list)
    asks: list[BookLevel] = Field(default_factory=list)
    source_ts: datetime | None = None
    fetched_at: datetime

    @property
    def best_bid(self) -> BookLevel | None:
        return self.bids[0] if self.bids else None

    @property
    def best_ask(self) -> BookLevel | None:
        return self.asks[0] if self.asks else None

    @property
    def spread(self) -> Decimal | None:
        if self.best_bid and self.best_ask:
            return self.best_ask.price - self.best_bid.price
        return None

    @property
    def mid(self) -> Decimal | None:
        if self.best_bid and self.best_ask:
            return (self.best_bid.price + self.best_ask.price) / 2
        if self.best_bid:
            return self.best_bid.price
        if self.best_ask:
            return self.best_ask.price
        return None

    def ask_depth(self) -> Decimal:
        return sum((lvl.size for lvl in self.asks), D(0))

    def age_seconds(self, now: datetime) -> float:
        ref = self.source_ts or self.fetched_at
        return max(0.0, (now - ref).total_seconds())


class MatchStatus(str, Enum):
    APPROVED = "approved"
    REVIEW = "review"
    REJECTED = "rejected"


class MatchDecision(Base):
    match_id: str
    kalshi_market_id: str
    polymarket_market_id: str
    status: MatchStatus
    confidence: Decimal
    method: str
    reasons: list[str] = Field(default_factory=list)
    evidence: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime
    # "same": Kalshi YES == Polymarket YES. "inverted": Kalshi YES == Polymarket NO.
    polarity: Literal["same", "inverted"] = "same"


class LegQuote(Base):
    venue: Venue
    market_id: str
    side: Side
    token: str | None = None
    qty: int
    gross_cost: Decimal
    vwap: Decimal
    fee: Decimal
    top_price: Decimal
    levels_used: list[tuple[str, str]] = Field(default_factory=list)
    book_age_s: float
    best_bid: Decimal | None = None
    spread: Decimal | None = None
    available_qty: int = 0
    slippage: Decimal = Decimal("0")
    close_time: datetime | None = None
    title: str | None = None
    event_id: str | None = None
    category: str | None = None
    fee_rate: Decimal | None = None


class OppStatus(str, Enum):
    EXECUTABLE = "executable"
    ESTIMATED = "estimated"
    DISCOVERY_ONLY = "discovery_only"
    REJECTED = "rejected"


class Opportunity(Base):
    opportunity_id: str
    scan_id: int | None = None
    match_id: str
    direction: Literal["A", "B"]
    label: str
    qty: int
    leg_a: LegQuote
    leg_b: LegQuote
    combined_cost: Decimal
    cost_per_contract: Decimal
    gross_edge_per_contract: Decimal
    fees_total: Decimal
    slippage_allowance: Decimal
    expected_payout: Decimal
    net_profit: Decimal
    capital_required: Decimal
    net_edge_pct: Decimal
    qualified: bool
    status: OppStatus
    reasons: list[str] = Field(default_factory=list)
    confidence: Decimal
    max_book_age_s: float
    created_at: datetime
    polarity: Literal["same", "inverted"] = "same"
    gross_profit: Decimal = Decimal("0")
    slippage_cost: Decimal = Decimal("0")
    available_liquidity: int = 0
    max_executable_qty: int = 0
    roi: Decimal = Decimal("0")
    remaining_exposure: Decimal = Decimal("0")
    max_spread: Decimal | None = None


class FillRecord(Base):
    venue: Venue
    market_id: str
    side: Side
    price: Decimal
    qty: int
    fee: Decimal
    at: datetime


class OrderResult(Base):
    order_id: str
    venue: Venue
    market_id: str
    side: Side
    intent_qty: int
    filled_qty: int
    status: Literal["filled", "partial", "unfilled", "failed", "rejected"]
    reason: str
    requested_vwap: Decimal
    avg_price: Decimal
    fees: Decimal
    fills: list[FillRecord] = Field(default_factory=list)
    action: Literal["buy", "sell"] = "buy"
    purpose: str = "entry"
    limit_price: Decimal | None = None
    slippage: Decimal = Decimal("0")
    leg: Literal["a", "b"] | None = None
    latency_ms: int = 0
    created_at: datetime | None = None


class TradeResult(Base):
    trade_id: str
    opportunity_id: str
    match_id: str
    status: Literal[
        "hedged", "partially_hedged", "unhedged", "aborted", "rejected"
    ]
    result: str
    legs: list[OrderResult]
    hedged_qty: int
    unhedged_qty: int
    cash_out: Decimal
    fees: Decimal
    slippage: Decimal
    realized_pnl: Decimal
    audit: dict[str, Any]
    created_at: datetime
    position_id: str | None = None
    idempotency_key: str | None = None
    leg_a_qty: int = 0
    leg_b_qty: int = 0
    recovery: list[dict[str, Any]] = Field(default_factory=list)