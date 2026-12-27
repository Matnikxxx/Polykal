from datetime import datetime, timedelta, timezone
from decimal import Decimal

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


async def _collect(connector):
    return [m async for m in connector.list_markets()]


def _kalshi_server(close_offsets_hours, page_size, requests):
    """Fake /markets: filters by close window, pages with an offset cursor."""
    now = datetime.now(timezone.utc).replace(microsecond=0)  # connector slices from real time
    rows = [
        {"ticker": f"KXTEST-{i}", "title": f"Market {i}", "status": "active",
         "close_time": (now + timedelta(hours=h)).isoformat(),
         "_ts": int((now + timedelta(hours=h)).timestamp())}
        for i, h in enumerate(close_offsets_hours)
    ]

    async def fake(path, params=None):
        lo, hi = params["min_close_ts"], params["max_close_ts"]
        requests.append((lo, hi, params.get("cursor")))
        hits = [r for r in rows if lo <= r["_ts"] <= hi]
        offset = int(params.get("cursor") or 0)
        more = offset + page_size < len(hits)
        return {"markets": hits[offset:offset + page_size],
                "cursor": str(offset + page_size) if more else ""}

    return fake


async def test_kalshi_follows_cursors_across_time_slices():
    conn = KalshiConnector(KalshiConnCfg(max_pages=10))
    requests = []
    # 8 markets closing at the same second (cursor pages needed) plus 3 spread out.
    conn.http.get_json = _kalshi_server([5] * 8 + [5.5, 30, 100], 3, requests)
    markets = await _collect(conn)
    assert sorted(m.market_id for m in markets) == sorted(f"KXTEST-{i}" for i in range(11))
    assert conn.last_stats["complete"] and not conn.last_stats["truncated"]
    assert any(c is not None for _, _, c in requests)  # same-second bucket used cursors
    # Seed slices are contiguous and cover the whole discovery window.
    seeds = sorted({(lo, hi) for lo, hi, _ in requests})
    window = (min(s[0] for s in seeds), max(s[1] for s in seeds))
    assert window[1] - window[0] == conn.window_hours * 3600
    await conn.close()


async def test_kalshi_reads_only_new_markets_between_full_reads():
    conn = KalshiConnector(KalshiConnCfg(full_refresh_seconds=600))
    requests = []
    conn.http.get_json = _kalshi_server([5, 30], 10, requests)
    assert len(await _collect(conn)) == 2
    assert conn.last_stats["mode"] == "full"

    now = datetime.now(timezone.utc)
    new_rows = [
        {"ticker": "KXNEW-1", "title": "New", "status": "active",
         "close_time": (now + timedelta(hours=8)).isoformat()},
        {"ticker": "KXNEW-FAR", "title": "Too far", "status": "active",
         "close_time": (now + timedelta(hours=conn.window_hours + 5)).isoformat()},
    ]
    # A 15-minute window created yesterday that opened just now.
    opened = {"ticker": "KXBTC15M-OPENED", "title": "BTC up in next 15 mins?",
              "status": "active", "close_time": (now + timedelta(minutes=14)).isoformat()}
    created_params = []

    async def incremental(path, params=None):
        # Kalshi rejects created-time and close-time filters together.
        assert not ("min_close_ts" in params and "min_created_ts" in params)
        created_params.append(params)
        rows = new_rows if "min_created_ts" in params else [opened]
        return {"markets": rows, "cursor": ""}

    conn.http.get_json = incremental
    ids = {m.market_id for m in await _collect(conn)}
    # kept + new + the window that just opened; the far one dropped
    assert ids == {"KXTEST-0", "KXTEST-1", "KXNEW-1", "KXBTC15M-OPENED"}
    assert conn.last_stats["mode"] == "incremental" and conn.last_stats["new"] == 2
    assert sum("min_created_ts" in p for p in created_params) == 1
    soon = [p for p in created_params if "max_close_ts" in p]
    assert len(soon) == 1 and soon[0]["max_close_ts"] - soon[0]["min_close_ts"] == 3600

    conn._last_full -= 601  # full read due again: markets gone upstream disappear
    conn.http.get_json = _kalshi_server([5], 10, [])
    assert {m.market_id for m in await _collect(conn)} == {"KXTEST-0"}
    assert conn.last_stats["mode"] == "full"
    await conn.close()


async def test_kalshi_truncation_is_reported_not_silent():
    conn = KalshiConnector(KalshiConnCfg(max_pages=2))
    conn.http.get_json = _kalshi_server([5] * 10, 2, [])  # one second: 5 pages needed
    markets = await _collect(conn)
    assert len(markets) == 4
    assert conn.last_stats["truncated"] and not conn.last_stats["complete"]
    await conn.close()


async def test_kalshi_rejects_stuck_cursor():
    conn = KalshiConnector(KalshiConnCfg(max_pages=5))
    calls = {"n": 0}

    async def fake(path, params=None):
        calls["n"] += 1
        return {"markets": [{"ticker": f"KXTEST-{calls['n']}", "title": "M",
                             "status": "active",
                             "close_time": (NOW + timedelta(hours=5)).isoformat()}],
                "cursor": "same"}

    conn.http.get_json = fake
    with pytest.raises(ConnectorError):
        await _collect(conn)
    await conn.close()


async def test_polymarket_keyset_pagination_and_up_down_tokens():
    conn = PolymarketConnector(PolyConnCfg(max_pages=5), window_hours=2)  # one slice
    raw = lambda i, outcomes=('Yes', 'No'): {  # noqa: E731
        "conditionId": f"0x{i}", "question": f"Q{i}", "active": True,
        "closed": False, "acceptingOrders": True,
        "outcomes": list(outcomes), "clobTokenIds": [f"t{i}a", f"t{i}b"],
        "endDate": (NOW + timedelta(hours=3)).isoformat(),
    }
    pages = {
        None: {"events": [{"id": "e1", "markets": [raw(1), raw(2, ("Up", "Down"))]}],
               "next_cursor": "n1"},
        "n1": {"events": [{"id": "e2", "markets": [raw(3, ("Lakers", "Celtics"))]}],
               "next_cursor": None},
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
    conn = PolymarketConnector(PolyConnCfg(max_pages=5), window_hours=2, include_sports=False)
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


async def test_polymarket_game_events_keep_sports_context():
    from datetime import datetime, timezone
    conn = PolymarketConnector(PolyConnCfg(max_pages=2), window_hours=2)  # one slice
    soon = datetime.now(timezone.utc) + timedelta(hours=3)
    old = datetime.now(timezone.utc) - timedelta(days=3)

    def mk(i, kind, start, outcomes=("Yes", "No"), group=None):
        return {
            "conditionId": f"0x{i}", "question": f"Q{i}", "active": True, "closed": False,
            "acceptingOrders": True, "outcomes": list(outcomes),
            "clobTokenIds": [f"t{i}a", f"t{i}b"], "endDate": soon.isoformat(),
            "sportsMarketType": kind, "gameStartTime": start.isoformat(),
            "groupItemTitle": group,
        }

    event = {"id": "ev1", "teams": [{"name": "Aston Villa FC"}, {"name": "Leeds United FC"}],
             "markets": [mk(1, "moneyline", soon, group="Aston Villa FC"),
                         mk(2, "spreads", soon), mk(3, "moneyline", old)]}

    async def fake(path, params=None):
        assert path == "/events/keyset"
        return {"events": [event], "next_cursor": None}

    conn.gamma.get_json = fake
    markets = await _collect(conn)
    assert [m.market_id for m in markets] == ["0x1", "0x2"]  # spreads kept, stale dropped
    game = markets[0]
    assert game.sports_type == "moneyline" and game.event_id == "ev1"
    assert game.participants == ["Aston Villa FC", "Leeds United FC"]
    assert game.group_label == "Aston Villa FC" and game.game_start is not None
    assert conn.last_stats["stale_games"] == 1
    await conn.close()


async def test_polymarket_no_book_is_mirror_of_yes_and_batch_prefetch_shared_until_discarded():
    from polykal.core.models import Side
    conn = PolymarketConnector(PolyConnCfg())
    m = market(Venue.POLYMARKET, "0x1", "Q").model_copy(update={"yes_token": "ty", "no_token": "tn"})
    book = {"asset_id": "ty", "bids": [{"price": "0.40", "size": "10"}],
            "asks": [{"price": "0.45", "size": "7"}]}
    calls = {"post": 0, "get": 0}

    async def post(path, payload):
        calls["post"] += 1
        assert path == "/books" and payload == [{"token_id": "ty"}]
        return [book]

    async def get(path, params=None):
        calls["get"] += 1
        return book

    conn.clob.readonly_post_json, conn.clob.get_json = post, get
    await conn.prefetch_order_books([m])
    books = await conn.get_order_books(m)
    assert calls == {"post": 1, "get": 0}
    no = books[Side.NO]
    assert [(lv.price, lv.size) for lv in no.asks] == [(Decimal("0.60"), Decimal("10"))]
    assert [(lv.price, lv.size) for lv in no.bids] == [(Decimal("0.55"), Decimal("7"))]
    await conn.get_order_books(m)  # another pair with this market: same snapshot
    assert calls == {"post": 1, "get": 0}
    conn.discard_prefetched(m)  # execution: always fetch live
    await conn.get_order_books(m)
    assert calls == {"post": 1, "get": 1}
    await conn.close()


async def test_kalshi_batch_prefetch_one_request_per_100():
    conn = KalshiConnector(KalshiConnCfg())
    ms = [market(Venue.KALSHI, f"KX-{i}", "Q") for i in range(160)]
    calls = []

    async def fake(path, params=None):
        calls.append(path)
        if path == "/markets/orderbooks":
            return {"orderbooks": [
                {"ticker": t, "orderbook_fp": {"yes_dollars": [["0.40", "5"]], "no_dollars": []}}
                for _, t in params
            ]}
        return {"orderbook_fp": {"yes_dollars": [], "no_dollars": []}}

    conn.http.get_json = fake
    await conn.prefetch_order_books(ms)
    assert calls == ["/markets/orderbooks", "/markets/orderbooks"]
    for m in ms + ms:  # a market in two pairs is not fetched again
        await conn.get_order_books(m)
    assert len(calls) == 2  # every book came from the batch
    conn.discard_prefetched(ms[0])
    await conn.get_order_books(ms[0])
    assert calls[-1] == "/markets/KX-0/orderbook"
    await conn.get_order_books(ms[0])
    assert calls[-1] == "/markets/KX-0/orderbook"
    await conn.close()


async def test_kalshi_fair_price_result():
    conn = KalshiConnector(KalshiConnCfg())
    rows = {
        "dnp": {"status": "finalized", "result": "scalar", "settlement_value_dollars": "0.6100"},
        "won": {"status": "finalized", "result": "yes"},
        "open": {"status": "active", "result": ""},
    }

    async def fake(path, params=None):
        return {"market": rows[path.rsplit("/", 1)[1]]}

    conn.http.get_json = fake
    assert await conn.get_market_result("dnp") == "0.6100"
    assert await conn.get_market_result("won") == "YES"
    assert await conn.get_market_result("open") is None
    await conn.close()
