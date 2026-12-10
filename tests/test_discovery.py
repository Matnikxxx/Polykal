from datetime import timedelta

import httpx
import pytest

from polykal.config.settings import KalshiConnCfg, PolyConnCfg
from polykal.connectors import http as http_module
from polykal.connectors.http import ReadOnlyHttpClient
from polykal.connectors.kalshi import KalshiConnector
from polykal.connectors.polymarket import PolymarketConnector
from polykal.core.errors import ConnectorError, LiveTradingForbidden
from polykal.core.models import MarketStatus, Venue
from polykal.discovery.service import DiscoveryService

from tests.conftest import NOW, FakeConnector, make_settings, market


def _kalshi_page(n, start, cursor):
    return {
        "markets": [
            {"ticker": f"KXTEST-{i}", "title": f"Market {i}", "status": "active",
             "close_time": (NOW + timedelta(hours=5)).isoformat()}
            for i in range(start, start + n)
        ],
        "cursor": cursor,
    }


async def _collect(connector):
    return [m async for m in connector.list_markets()]


async def test_kalshi_follows_cursors_until_exhausted():
    conn = KalshiConnector(KalshiConnCfg(max_pages=10))
    pages = {None: _kalshi_page(3, 0, "c1"), "c1": _kalshi_page(3, 3, "c2"), "c2": _kalshi_page(2, 6, "")}
    seen = []

    async def fake(path, params=None):
        seen.append(params.get("cursor"))
        return pages[params.get("cursor")]

    conn.http.get_json = fake
    markets = await _collect(conn)
    assert len(markets) == 8
    assert seen == [None, "c1", "c2"]
    assert conn.last_stats["complete"] and not conn.last_stats["truncated"]
    assert conn.last_stats["pages"] == 3
    await conn.close()


async def test_kalshi_truncation_is_reported_not_silent():
    conn = KalshiConnector(KalshiConnCfg(max_pages=2))

    async def fake(path, params=None):
        page = int((params.get("cursor") or "c0")[1:])
        return _kalshi_page(2, page * 2, f"c{page + 1}")

    conn.http.get_json = fake
    markets = await _collect(conn)
    assert len(markets) == 4
    assert conn.last_stats["truncated"] and not conn.last_stats["complete"]
    await conn.close()


async def test_kalshi_rejects_stuck_cursor():
    conn = KalshiConnector(KalshiConnCfg(max_pages=5))
    calls = {"n": 0}

    async def fake(path, params=None):
        calls["n"] += 1
        return _kalshi_page(1, calls["n"], "same")

    conn.http.get_json = fake
    with pytest.raises(ConnectorError):
        await _collect(conn)
    await conn.close()


async def test_polymarket_keyset_pagination_and_up_down_tokens():
    conn = PolymarketConnector(PolyConnCfg(max_pages=5))
    raw = lambda i, outcomes=('Yes', 'No'): {  # noqa: E731
        "conditionId": f"0x{i}", "question": f"Q{i}", "active": True,
        "closed": False, "acceptingOrders": True,
        "outcomes": list(outcomes), "clobTokenIds": [f"t{i}a", f"t{i}b"],
        "endDate": (NOW + timedelta(hours=3)).isoformat(),
    }
    pages = {
        None: {"markets": [raw(1), raw(2, ("Up", "Down"))], "next_cursor": "n1"},
        "n1": {"markets": [raw(3, ("Lakers", "Celtics"))], "next_cursor": None},
    }

    async def fake(path, params=None):
        return pages[params.get("after_cursor")]

    conn.gamma.get_json = fake
    markets = await _collect(conn)
    assert [m.market_id for m in markets] == ["0x1", "0x2", "0x3"]
    assert markets[1].yes_token == "t2a" and markets[1].no_token == "t2b"
    named = markets[2]
    assert (named.yes_token, named.no_token) == ("t3a", "t3b")
    assert (named.yes_label, named.no_label) == ("Lakers", "Celtics")
    assert conn.last_stats["complete"]
    await conn.close()

    # Without sports, named-outcome markets have no YES/NO token and are skipped.
    conn = PolymarketConnector(PolyConnCfg(max_pages=5), include_sports=False)
    conn.gamma.get_json = fake
    markets = await _collect(conn)
    assert [m.market_id for m in markets] == ["0x1", "0x2"]
    assert conn.last_stats["no_tokens"] == 1
    await conn.close()


async def test_http_client_retries_with_backoff(monkeypatch):
    sleeps = []

    async def fake_sleep(seconds):
        sleeps.append(seconds)

    monkeypatch.setattr(http_module.asyncio, "sleep", fake_sleep)
    responses = iter([
        httpx.Response(429, headers={"Retry-After": "2"}),
        httpx.Response(503),
        httpx.Response(200, json={"ok": True}),
    ])
    client = ReadOnlyHttpClient("test", "https://example.invalid", requests_per_second=0, max_retries=3)
    client.client = httpx.AsyncClient(
        base_url="https://example.invalid",
        transport=httpx.MockTransport(lambda request: next(responses)),
    )
    assert await client.get_json("/markets") == {"ok": True}
    assert sleeps[0] == 2.0 and len(sleeps) == 2
    with pytest.raises(LiveTradingForbidden):
        await client.request_json("POST", "/orders")
    await client.close()


async def test_discovery_filters_and_counts(tmp_path, clock):
    settings = make_settings(tmp_path)
    kalshi = FakeConnector(Venue.KALSHI, [
        market(Venue.KALSHI, "ok", "Fine"),
        market(Venue.KALSHI, "closed", "Closed", status=MarketStatus.CLOSED),
        market(Venue.KALSHI, "expired", "Old", close=NOW - timedelta(minutes=1)),
        market(Venue.KALSHI, "far", "Far", close=NOW + timedelta(days=400)),
    ])
    poly = FakeConnector(Venue.POLYMARKET, [market(Venue.POLYMARKET, "p", "Fine")], complete=False)
    result = await DiscoveryService(settings, [kalshi, poly], clock).discover()

    stats = result.stats["kalshi"]
    assert stats["retrieved"] == 4 and stats["eligible"] == 1 and stats["filtered"] == 3
    assert stats["filtered_by_reason"] == {
        "status_closed": 1, "expired": 1, "beyond_expiry_window": 1,
    }
    assert [m.market_id for m in result.by_venue[Venue.KALSHI]] == ["ok"]
    # Polymarket pagination did not finish: the result must say so.
    assert not result.complete
    assert Venue.POLYMARKET in result.errors


async def test_discovery_provider_error_keeps_partial_result(tmp_path, clock):
    class Broken(FakeConnector):
        async def list_markets(self):
            yield market(Venue.KALSHI, "first", "First")
            raise RuntimeError("HTTP 500")

    settings = make_settings(tmp_path)
    result = await DiscoveryService(
        settings, [Broken(Venue.KALSHI), FakeConnector(Venue.POLYMARKET)], clock
    ).discover()
    assert "HTTP 500" in result.errors[Venue.KALSHI]
    assert len(result.by_venue[Venue.KALSHI]) == 1
    assert not result.complete


async def test_crypto_can_be_disabled(tmp_path, clock):
    settings = make_settings(tmp_path, universe={"crypto_enabled": False})
    kalshi = FakeConnector(Venue.KALSHI, [
        market(Venue.KALSHI, "btc", "Bitcoin above 100k?"),
        market(Venue.KALSHI, "fed", "Fed cuts rates?", category="Economics"),
    ])
    result = await DiscoveryService(settings, [kalshi], clock).discover()
    assert [m.market_id for m in result.by_venue[Venue.KALSHI]] == ["fed"]


async def test_polymarket_result_for_named_and_yes_no_outcomes():
    conn = PolymarketConnector(PolyConnCfg())
    rows = {
        "0xg": {"outcomes": ["Lakers", "Celtics"], "outcomePrices": ["0", "1"]},
        "0xy": {"outcomes": ["No", "Yes"], "outcomePrices": ["0", "1"]},
        "0xv": {"outcomes": ["Lakers", "Celtics"], "outcomePrices": ["0.5", "0.5"]},
    }

    async def fake(path, params=None):
        cid = params["condition_ids"]
        return [{"conditionId": cid, "closed": True, **rows[cid]}]

    conn.gamma.get_json = fake
    assert await conn.get_market_result("0xg") == "NO"  # first outcome (YES) lost
    assert await conn.get_market_result("0xy") == "YES"
    assert await conn.get_market_result("0xv") is None  # void/50-50 stays unsettled
    await conn.close()
