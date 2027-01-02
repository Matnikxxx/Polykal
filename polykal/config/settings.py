from __future__ import annotations

import os
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field

from ..core.errors import ConfigError


class _M(BaseModel):
    model_config = ConfigDict(extra="forbid")


class RuntimeCfg(_M):
    scan_interval_seconds: int = 5
    max_concurrent_book_fetches: int = 8
    stop_file: str = "data/STOP"
    log_level: str = "INFO"
    log_dir: str = "logs"
    # Upper bound on approved matches whose books are fetched per scan.
    max_matches_per_scan: int = 8000
    # Pairs further than cold_pair_margin from an arb are re-priced every
    # cold_pair_every_scans scans instead of every scan (1 = price all, always).
    cold_pair_margin: Decimal = Decimal("0.03")
    cold_pair_every_scans: int = 4
    # Crypto up/down pairs are re-priced on their own fast loop (0 = off).
    updown_scan_interval_seconds: float = 1.0
    # Full market paging + matching runs this often; faster scans only
    # re-price the cached approved pairs.
    discovery_interval_seconds: int = 30
    # Seconds a stop request waits for the in-flight scan before cancelling it.
    stop_grace_seconds: float = 5.0


class DatabaseCfg(_M):
    path: str = "data/polykal.db"


class CapitalCfg(_M):
    starting_capital: Decimal = Decimal("1000.00")
    reporting_currency: str = "USD"


class RiskCfg(_M):
    max_risk_per_trade_pct: Decimal = Decimal("0.02")
    max_concurrent_positions: int = 50
    max_total_exposure_pct: Decimal = Decimal("0.90")
    max_unhedged_exposure_pct: Decimal = Decimal("0.02")
    max_daily_loss_pct: Decimal = Decimal("0.05")
    max_drawdown_pct: Decimal = Decimal("0.15")
    # Change to any new value to restart the drawdown peak from the current equity
    # once (the next session applies it and remembers the value).
    high_water_reset: str = ""
    min_contracts_per_trade: int = 1
    duplicate_cooldown_seconds: int = 900
    # Circuit breaker: this many one-sided entries (a leg filled, the other not)
    # within an hour stop new trades until the hour has passed.
    max_one_sided_per_hour: int = 3
    # No new trade on a venue whose order-book read failed this recently.
    venue_failure_cooldown_seconds: int = 30
    max_book_age_seconds: float = 8.0
    min_leg_liquidity_contracts: int = 5
    max_capital_per_opportunity: Decimal = Decimal("50.00")
    max_position_contracts: int = 500
    max_platform_exposure_pct: Decimal = Decimal("0.60")
    min_net_profit: Decimal = Decimal("0.01")
    max_slippage_pct: Decimal = Decimal("0.02")
    max_spread: Decimal = Decimal("0.25")
    recovery_timeout_seconds: int = 300


class ArbitrageCfg(_M):
    min_net_edge_pct: Decimal = Decimal("0.001")
    # Crypto up/down pairs settle on different price feeds (~0.7% both-lose).
    # Off: venues read different price feeds and both legs lost on 2 of 50 live
    # paper trades (windows where the price barely moved), more than the edge pays.
    updown_trading: bool = False
    updown_min_net_edge_pct: Decimal = Decimal("0.01")
    # No new up/down trade this close to the window's end: prices jump.
    updown_min_seconds_to_close: int = 300
    # Larger edges are almost always a mismatch (postponed game, different rules).
    max_net_edge_pct: Decimal = Decimal("0.15")
    max_contracts_per_opportunity: int = 2000
    depth_levels: int = 20
    slippage_buffer_ticks: int = 1
    settlement_payout: Decimal = Decimal("1.00")
    # Fraction of displayed depth assumed NOT available to the bot.
    liquidity_haircut_pct: Decimal = Decimal("0.25")


class KalshiFeeCfg(_M):
    taker_rate: Decimal = Decimal("0")
    maker_rate: Decimal = Decimal("0")
    per_series_taker_rate: dict[str, Decimal] = Field(default_factory=dict)
    settlement_fee_per_contract: Decimal = Decimal("0")


class PolymarketFeeCfg(_M):
    taker_rate: Decimal = Decimal("0")
    fee_basis: Literal["symmetric", "notional"] = "symmetric"
    per_category_taker_rate: dict[str, Decimal] = Field(default_factory=dict)
    gas_cost_per_trade: Decimal = Decimal("0")
    # When the fee for a market is not verified: reject it, or price it with a
    # conservative upper-bound rate so any reported edge survives the real fee.
    unverified_fee_policy: Literal["reject", "upper_bound"] = "upper_bound"
    unverified_upper_bound_rate: Decimal = Decimal("0")


class FxCfg(_M):
    usd_per_quote: dict[str, Decimal] = Field(default_factory=lambda: {"USD": Decimal("1")})


class FeesCfg(_M):
    kalshi: KalshiFeeCfg = KalshiFeeCfg()
    polymarket: PolymarketFeeCfg = PolymarketFeeCfg()
    fx: FxCfg = FxCfg()


class MatchingCfg(_M):
    strike_tolerance_abs: Decimal = Decimal("0")
    # Venues list different close times for the same event (hours apart is common).
    max_expiry_delta_seconds: int = 43200
    review_expiry_delta_seconds: int = 172800
    # Crypto up/down windows must line up closely or they are different contracts.
    structural_expiry_delta_seconds: int = 60
    allow_boundary_mismatch: bool = False
    require_same_resolution_source: bool = False
    source_equivalence_file: str = "config/source_equivalence.yaml"
    manual_mappings_file: str = "config/mappings.yaml"
    min_auto_confidence: Decimal = Decimal("0.80")
    title_similarity_review_threshold: Decimal = Decimal("0.86")
    # Trade "review" pairs automatically too (owner's choice). Pairs whose
    # titles differ in names/numbers, or that are ambiguous, stay in review.
    auto_approve_review: bool = True


class ExecutionCfg(_M):
    mode: Literal["automatic", "manual"] = "automatic"
    legs_sequential: bool = True
    latency_ms_mean: int = 350
    latency_ms_jitter: int = 250
    price_drift_ticks_std: Decimal = Decimal("0.7")
    liquidity_decay_pct: Decimal = Decimal("0.20")
    leg_failure_prob: Decimal = Decimal("0.03")
    partial_fill_floor_pct: Decimal = Decimal("0.35")
    unwind_extra_slippage_ticks: int = 1
    max_unwind_attempts: int = 2
    rng_seed: int | None = None
    # Limit price = worst quoted level + this many ticks (IOC semantics).
    limit_slippage_ticks: int = 1
    latency_ms_max: int = 2000
    # Re-read the live book before the second leg (real price movement).
    refetch_second_leg_book: bool = True
    thinner_leg_first: bool = True  # buy the leg with less spare depth first


class RecoveryCfg(_M):
    # auto: complete the short leg when economic, otherwise reduce the long leg.
    # complete / reduce: only that action. wait: hold until the risk
    # recovery_timeout_seconds, then act as auto.
    policy: Literal["auto", "complete", "reduce", "wait"] = "auto"
    # Largest loss per pair accepted to complete a hedge instead of reducing.
    max_completion_loss_per_contract: Decimal = Decimal("0.02")


class KalshiConnCfg(_M):
    base_url: str = "https://api.elections.kalshi.com/trade-api/v2"
    page_limit: int = 1000
    max_pages: int = 300
    requests_per_second: float = 15
    timeout_seconds: float = 12
    max_retries: int = 8  # Kalshi throttles /markets hard (429)
    full_refresh_seconds: float = 600  # in between, only newly created markets are read


class PolyConnCfg(_M):
    gamma_url: str = "https://gamma-api.polymarket.com"
    clob_url: str = "https://clob.polymarket.com"
    page_limit: int = 500
    max_pages: int = 300
    requests_per_second: float = 15
    timeout_seconds: float = 12
    max_retries: int = 4


class ConnectorsCfg(_M):
    kalshi: KalshiConnCfg = KalshiConnCfg()
    polymarket: PolyConnCfg = PolyConnCfg()


class UniverseCfg(_M):
    categories: str | list[str] = "all"
    crypto_enabled: bool = True
    crypto_assets: list[str] = Field(default_factory=lambda: ["BTC", "ETH"])
    crypto_intervals: list[str] = Field(default_factory=lambda: ["5m", "15m", "1h", "1d"])
    include_live_events: bool = True
    include_pre_event: bool = True
    max_time_to_expiry_hours: int = 240
    exclude_title_keywords: list[str] = Field(default_factory=list)
    include_sports: bool = True


class SportsCfg(_M):
    # Every matched game is auto-approved except these sports (Kalshi series
    # base like KXNFL, or Polymarket league prefix like nfl), which go to review.
    review_sports: list[str] = Field(default_factory=list)
    # Sports settle on the official league result, so differing source URLs
    # on the two venues do not block a sports match.
    trust_official_results: bool = True
    # Off: when a player sits out, Kalshi pays a fair price but Polymarket
    # resolves No/Under, and those pairs lost money in paper sessions.
    player_props: bool = False
    # Never traded (Kalshi league base or Polymarket league prefix).
    exclude_sports: list[str] = Field(default_factory=list)


class MakerCfg(_M):
    enabled: bool = False   # paper resting bids on Polymarket, hedged on Kalshi
    max_orders: int = 50


class Settings(_M):
    mode: Literal["paper"] = "paper"
    runtime: RuntimeCfg = RuntimeCfg()
    database: DatabaseCfg = DatabaseCfg()
    capital: CapitalCfg = CapitalCfg()
    risk: RiskCfg = RiskCfg()
    arbitrage: ArbitrageCfg = ArbitrageCfg()
    fees: FeesCfg = FeesCfg()
    matching: MatchingCfg = MatchingCfg()
    execution: ExecutionCfg = ExecutionCfg()
    recovery: RecoveryCfg = RecoveryCfg()
    sports: SportsCfg = SportsCfg()
    connectors: ConnectorsCfg = ConnectorsCfg()
    universe: UniverseCfg = UniverseCfg()
    maker: MakerCfg = MakerCfg()


_ENV_OVERRIDES = {
    "POLYKAL_DB_PATH": ("database", "path"),
    "POLYKAL_LOG_LEVEL": ("runtime", "log_level"),
    "POLYKAL_SCAN_INTERVAL_SECONDS": ("runtime", "scan_interval_seconds"),
    "POLYKAL_DISCOVERY_INTERVAL_SECONDS": ("runtime", "discovery_interval_seconds"),
    "POLYKAL_MAX_MATCHES_PER_SCAN": ("runtime", "max_matches_per_scan"),
    "POLYKAL_MIN_NET_EDGE_PCT": ("arbitrage", "min_net_edge_pct"),
    "POLYKAL_MAX_CAPITAL_PER_OPPORTUNITY": ("risk", "max_capital_per_opportunity"),
    "POLYKAL_RECOVERY_POLICY": ("recovery", "policy"),
}


def _apply_env(raw: dict[str, Any]) -> dict[str, Any]:
    for env_key, (section, key) in _ENV_OVERRIDES.items():
        value = os.getenv(env_key)
        if value:
            raw.setdefault(section, {})[key] = value
    return raw


def load_settings(path: str | None = None) -> Settings:
    cfg_path = Path(path or os.getenv("POLYKAL_CONFIG", "config/default.yaml"))
    raw: dict[str, Any] = {}
    if cfg_path.exists():
        loaded = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
        if not isinstance(loaded, dict):
            raise ConfigError(f"{cfg_path} must contain a YAML mapping")
        raw = loaded
    raw = _apply_env(raw)
    try:
        return Settings(**raw)
    except Exception as exc:
        raise ConfigError(f"Invalid configuration in {cfg_path}: {exc}") from exc