"""Diagnostic: fetch real sports markets and show how the bot reads them.

Read-only and paper-only. Saves raw venue samples plus a summary to
reports/samples/ so the sports parser can be checked against live payloads:
how many markets resolve to a game, and how many games pair across venues.
"""
from __future__ import annotations

import asyncio
import json
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from polykal.config.settings import load_settings  # noqa: E402
from polykal.connectors.kalshi import KalshiConnector  # noqa: E402
from polykal.connectors.polymarket import PolymarketConnector  # noqa: E402
from polykal.core.clock import SystemClock  # noqa: E402
from polykal.core.models import Venue  # noqa: E402
from polykal.discovery.service import DiscoveryService  # noqa: E402
from polykal.matching.matcher import MarketMatcher  # noqa: E402
from polykal.matching.sports import LEAGUES, game_info  # noqa: E402

OUT = Path("reports/samples")
RAW_LIMIT = 20


async def _raw(client, path: str, params: dict) -> object:
    try:
        return await client.get_json(path, params=params)
    except Exception as exc:  # diagnostic: record the failure, keep going
        return {"error": f"{type(exc).__name__}: {exc}"}


async def main() -> int:
    settings = load_settings()
    OUT.mkdir(parents=True, exist_ok=True)
    clock = SystemClock()
    window = settings.universe.max_time_to_expiry_hours
    kalshi = KalshiConnector(settings.connectors.kalshi, window_hours=window)
    poly = PolymarketConnector(settings.connectors.polymarket, window_hours=window)
    try:
        raw = {
            f"kalshi_{lg.lower()}": await _raw(
                kalshi.http, "/markets",
                {"series_ticker": f"KX{lg}GAME", "status": "open", "limit": RAW_LIMIT},
            )
            for lg in LEAGUES
        }
        raw["polymarket_markets"] = await _raw(
            poly.gamma, "/markets",
            {"closed": "false", "limit": RAW_LIMIT, "tag_slug": "sports"},
        )
        (OUT / "raw.json").write_text(json.dumps(raw, indent=2, default=str))

        result = await DiscoveryService(settings, [kalshi, poly], clock).discover()
    finally:
        await kalshi.close()
        await poly.close()

    k_markets = result.by_venue[Venue.KALSHI]
    p_markets = result.by_venue[Venue.POLYMARKET]
    k_games = {m.market_id: game_info(m) for m in k_markets}
    p_games = {m.market_id: game_info(m) for m in p_markets}
    k_sports = [m for m in k_markets if "GAME-" in (m.event_id or m.market_id).upper()]
    p_named = [m for m in p_markets if m.yes_label]

    matcher = MarketMatcher(settings.matching, clock, settings.sports)
    decisions = [d for d in matcher.match_all(k_markets, p_markets) if d.method == "sports"]

    summary = {
        "discovery_errors": {v.value: e for v, e in result.errors.items()},
        "kalshi": {
            "eligible": len(k_markets),
            "game_tickers": len(k_sports),
            "parsed_games": sum(1 for g in k_games.values() if g),
            "unparsed_examples": [
                {"id": m.market_id, "title": m.title, "yes_label": m.yes_label}
                for m in k_sports if not k_games[m.market_id]
            ][:RAW_LIMIT],
        },
        "polymarket": {
            "eligible": len(p_markets),
            "named_outcomes": len(p_named),
            "parsed_games": sum(1 for g in p_games.values() if g),
            "unparsed_examples": [
                {"id": m.market_id, "title": m.title, "slug": m.slug,
                 "labels": [m.yes_label, m.no_label]}
                for m in p_named if not p_games[m.market_id]
            ][:RAW_LIMIT],
        },
        "sports_decisions": dict(Counter(d.status.value for d in decisions)),
        "decisions": [
            {"kalshi": d.kalshi_market_id, "polymarket": d.polymarket_market_id,
             "status": d.status.value, "polarity": d.polarity, "reasons": d.reasons}
            for d in decisions
        ],
    }
    (OUT / "summary.json").write_text(json.dumps(summary, indent=2, default=str))
    print(json.dumps({k: v for k, v in summary.items() if k != "decisions"},
                     indent=2, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
