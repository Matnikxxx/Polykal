"""Diagnostic: fetch real sports markets and show how the bot reads them.

Read-only and paper-only. Saves raw venue samples plus a summary to
reports/samples/ so the sports parser can be checked against live payloads:
how many markets resolve to a game, and how many games pair across venues.
"""
from __future__ import annotations

import asyncio
import json
import sys
import time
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
from polykal.matching.sports import kalshi_event, polymarket_game  # noqa: E402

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
            "kalshi_epl": await _raw(
                kalshi.http, "/markets",
                {"series_ticker": "KXEPLGAME", "status": "open", "limit": RAW_LIMIT},
            ),
            "polymarket_game_events": await _raw(
                poly.gamma, "/events/keyset",
                {"tag_id": 100639, "closed": "false", "limit": 5},
            ),
        }
        (OUT / "raw.json").write_text(json.dumps(raw, indent=2, default=str))

        started = time.monotonic()
        result = await DiscoveryService(settings, [kalshi, poly], clock).discover()
        discovery_seconds = round(time.monotonic() - started, 1)
    finally:
        await kalshi.close()
        await poly.close()

    k_markets = result.by_venue[Venue.KALSHI]
    p_markets = result.by_venue[Venue.POLYMARKET]
    k_game_events = {
        m.event_id for m in k_markets if kalshi_event(m.event_id)
    }
    p_games = {m.market_id: polymarket_game(m) for m in p_markets}
    p_moneyline = [m for m in p_markets if m.sports_type in ("moneyline", "spreads", "totals")]

    matcher = MarketMatcher(settings.matching, clock, settings.sports)
    started = time.monotonic()
    all_decisions = matcher.match_all(k_markets, p_markets)
    match_seconds = round(time.monotonic() - started, 1)
    decisions = [d for d in all_decisions if d.method == "sports"]
    matched_events = {
        d.kalshi_market_id.rsplit("-", 1)[0] for d in decisions
        if d.status.value != "rejected"
    }

    summary = {
        "discovery_errors": {v.value: e for v, e in result.errors.items()},
        "discovery_seconds": discovery_seconds,
        "match_seconds": match_seconds,
        "matcher_stats": matcher.last_stats,
        "all_decisions": dict(Counter(f"{d.method}:{d.status.value}" for d in all_decisions)),
        "kalshi": {
            "eligible": len(k_markets),
            "game_events": len(k_game_events),
            "game_events_paired": len(matched_events),
            "unpaired_examples": sorted(k_game_events - matched_events)[:RAW_LIMIT],
        },
        "polymarket": {
            "eligible": len(p_markets),
            "moneyline_markets": len(p_moneyline),
            "parsed_games": sum(1 for g in p_games.values() if g),
            "unparsed_examples": [
                {"id": m.market_id, "title": m.title, "group": m.group_label,
                 "labels": [m.yes_label, m.no_label], "teams": m.participants}
                for m in p_moneyline if not p_games[m.market_id]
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
