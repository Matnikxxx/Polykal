import asyncio
import json
import os
import signal
from datetime import timedelta
from decimal import Decimal

import pytest
import yaml

from polykal.core.models import Side, Venue
from polykal.reporting import build_report, step_summary_markdown
from polykal.scanner import Scanner
from polykal.session import run_session, validate_session_inputs

from tests.conftest import FakeConnector, book, make_settings, market, no_sleep, standard_books

TITLE = "Will Bitcoin be above $100,000 on December 31, 2026?"


def _connectors(kalshi_no=None, results=None):
    books = {(m, s): b for (v, s), b in standard_books().items()
             for m in [("K" if v is Venue.KALSHI else "P")]}
    if kalshi_no is not None:
        books[("K", Side.NO)] = kalshi_no
    kalshi = FakeConnector(Venue.KALSHI, [market(Venue.KALSHI, "K", TITLE)], books, results)
    poly = FakeConnector(Venue.POLYMARKET, [market(Venue.POLYMARKET, "P", TITLE)], books, results)
    return [kalshi, poly]


def _scanner(tmp_path, clock, connectors, **overrides):
    settings = make_settings(tmp_path, **overrides)
    return Scanner(settings, connectors=connectors, session_id="s-test", clock=clock, sleep=no_sleep)


def _q(scanner, sql):
    return [dict(r) for r in scanner.repository.db.query_all(sql)]


async def test_full_scan_discovers_matches_prices_and_executes(tmp_path, clock):
    scanner = _scanner(tmp_path, clock, _connectors())
    result = await scanner.scan_once()
    assert result["status"] == "complete"
    assert result["approved"] == 1 and result["executed"] == 1
    scan = _q(scanner, "SELECT * FROM scans")[0]
    assert scan["complete"] == 1 and scan["kalshi_count"] == 1
    stats = json.loads(scan["discovery_json"])
    assert stats["kalshi"]["retrieved"] == 1 and stats["matching"]["approved"] == 1
    trade = _q(scanner, "SELECT * FROM trades")[0]
    assert trade["status"] == "hedged" and trade["session_id"] == "s-test"
    assert len(_q(scanner, "SELECT * FROM equity_snapshots")) == 1
    assert scanner.repository.get_kv("last_successful_scan")

    # Same pair is not executed twice while the position is open.
    again = await scanner.scan_once()
    assert again["executed"] == 0
    assert len(_q(scanner, "SELECT * FROM trades")) == 1


async def test_incomplete_discovery_marks_scan_partial(tmp_path, clock):
    connectors = _connectors()
    connectors[1].complete = False
    scanner = _scanner(tmp_path, clock, connectors)
    result = await scanner.scan_once()
    assert result["status"] == "partial"
    assert _q(scanner, "SELECT complete FROM scans")[0]["complete"] == 0


async def test_unhedged_position_recovered_after_timeout(tmp_path, clock):
    eval_book = book(Venue.KALSHI, "K", Side.NO, [("0.50", 100)], bids=[("0.45", 500)])
    # Books are read: scan, live re-check before trading, second leg.
    empty = book(Venue.KALSHI, "K", Side.NO, [], bids=[])
    scanner = _scanner(
        tmp_path, clock, _connectors(kalshi_no=[eval_book, eval_book, empty]),
        recovery={"policy": "wait"},
    )
    await scanner.scan_once()
    pos = _q(scanner, "SELECT * FROM positions")[0]
    assert pos["status"] == "unhedged" and pos["recovery_deadline"]

    # Before the deadline: wait policy only completes when liquidity is there.
    clock.advance(60)
    await scanner.scan_once()
    assert _q(scanner, "SELECT status FROM positions")[0]["status"] == "unhedged"

    clock.advance(400)  # past recovery_timeout_seconds (300)
    await scanner.scan_once()
    pos = _q(scanner, "SELECT * FROM positions")[0]
    assert pos["status"] == "closed"
    assert Decimal(pos["realized_pnl"]) < 0
    actions = [r["action"] for r in _q(scanner, "SELECT action FROM recovery_actions")]
    assert "reduce" in actions
    cx = scanner.repository.db.connect()
    from polykal.portfolio.metrics import compute_metrics

    assert compute_metrics(cx)["ledger_consistent"]
    cx.close()


async def test_settlement_after_expiry(tmp_path, clock):
    scanner = _scanner(tmp_path, clock, _connectors(results={"K": "YES", "P": "YES"}))
    await scanner.scan_once()
    clock.advance(3 * 3600)  # markets closed 2h after NOW
    await scanner.scan_once()
    pos = _q(scanner, "SELECT * FROM positions")[0]
    assert pos["status"] == "closed"
    trade = _q(scanner, "SELECT * FROM trades")[0]
    assert Decimal(pos["realized_pnl"]) == Decimal(trade["hedged_qty"]) - Decimal(trade["cash_out"])


def test_session_input_validation():
    validate_session_inputs(30, 60)
    with pytest.raises(ValueError):
        validate_session_inputs(0, 60)
    with pytest.raises(ValueError):
        validate_session_inputs(30, 1)


async def test_session_cancel_signal_saves_state(tmp_path, clock):
    scanner = _scanner(tmp_path, clock, _connectors())
    scanner.repository.start_session("old", None, 30, 60, Decimal("1000"), {})
    loop = asyncio.get_running_loop()
    loop.call_later(0.3, os.kill, os.getpid(), signal.SIGINT)
    outcome = await run_session(
        scanner.settings, 1, 15, run_id="42", session_id="s-test", scanner=scanner,
    )
    assert outcome.status == "cancelled" and "SIGINT" in outcome.reason
    assert outcome.scans >= 1
    sessions = {r["session_id"]: r for r in _q(scanner, "SELECT * FROM sessions")}
    assert sessions["s-test"]["status"] == "cancelled"
    assert sessions["s-test"]["end_equity"]
    assert sessions["old"]["status"] == "interrupted"
    assert scanner.repository.get_kv("bot_status") == "stopped"


async def test_stop_during_slow_scan_cancels_after_grace(tmp_path, clock):
    class Slow(FakeConnector):
        async def list_markets(self):
            await asyncio.sleep(30)
            yield market(Venue.KALSHI, "K", TITLE)

    scanner = _scanner(
        tmp_path, clock, [Slow(Venue.KALSHI), FakeConnector(Venue.POLYMARKET)],
        runtime={"stop_grace_seconds": 0.1},
    )
    asyncio.get_running_loop().call_later(0.2, scanner.request_stop)
    reason = await asyncio.wait_for(scanner.run(), timeout=5)
    assert reason == "stop_requested"
    assert _q(scanner, "SELECT status FROM scans")[0]["status"] == "cancelled"


async def test_report_contains_all_sections(tmp_path, clock):
    scanner = _scanner(tmp_path, clock, _connectors())
    await scanner.scan_once()
    out = tmp_path / "reports"
    summary = build_report(
        tmp_path / "test.db", out, run_id="1", risk_limits={"max_spread": "0.1"}
    )
    page = (out / "index.html").read_text()
    for text in (
        "PAPER TRADING ONLY", "Bot status", "Last successful scan", "Kalshi markets",
        "Best opportunities", "Unhedged", "Recovery actions", "Orders", "Provider health",
        "Realized PnL", "Unrealized PnL", "Fees / slippage", "max_spread",
    ):
        assert text in page, text
    assert summary["metrics"]["executed_trades"] == 1
    assert json.loads((out / "summary.json").read_text())["paper_only"] is True
    assert yaml.safe_load((out / "review_queue.yaml").read_text()) == {"mappings": []}
    assert (out / "orders.csv").read_text().count("\n") == 3
    assert "equity" in step_summary_markdown(summary)
    size = {r["measure"]: r["value"] for r in summary["trade_size"]}
    assert size["Trades"] == 1 and size["Filled in full"] == "100%"
    assert any(k.startswith("Size limited by ") for k in size)
    assert "Trade size" in page and "Trade size" in step_summary_markdown(summary)


def test_report_without_database(tmp_path):
    assert build_report(tmp_path / "none.db", tmp_path / "r") == {"error": "no database"}


async def test_fast_scans_reuse_discovery_until_interval(tmp_path, clock):
    connectors = _connectors()
    pages = {"n": 0}
    original = connectors[0].list_markets

    async def counted():
        pages["n"] += 1
        async for m in original():
            yield m

    connectors[0].list_markets = counted
    scanner = _scanner(tmp_path, clock, connectors, runtime={"discovery_interval_seconds": 300})
    await scanner.scan_once()
    calls_after_first = connectors[0].book_calls
    clock.advance(10)
    second = await scanner.scan_once()
    assert pages["n"] == 1  # second scan only re-priced the cached pair
    assert second["status"] == "complete" and second["approved"] == 1
    assert connectors[0].book_calls > calls_after_first  # books re-fetched every scan
    clock.advance(300)
    await scanner.scan_once()
    await scanner._refresh_task  # refresh runs in the background
    assert pages["n"] == 2


async def test_slow_rediscovery_does_not_block_price_scans(tmp_path, clock):
    import asyncio
    connectors = _connectors()
    release = asyncio.Event()
    original = connectors[0].list_markets
    first = {"done": False}

    async def slow():
        if first["done"]:
            await release.wait()  # second discovery hangs until released
        first["done"] = True
        async for m in original():
            yield m

    connectors[0].list_markets = slow
    scanner = _scanner(tmp_path, clock, connectors, runtime={"discovery_interval_seconds": 60})
    await scanner.scan_once()
    clock.advance(61)
    result = await asyncio.wait_for(scanner.scan_once(), timeout=5)
    assert result["approved"] == 1  # cached pair still priced
    assert not scanner._refresh_task.done()
    release.set()
    await scanner._refresh_task
    assert scanner._discovered_at == clock.now()


async def test_cached_pairs_drop_once_expired(tmp_path, clock):
    scanner = _scanner(tmp_path, clock, _connectors(), runtime={"discovery_interval_seconds": 9999})
    await scanner.scan_once()
    clock.advance(3 * 3600)  # past both markets' close
    result = await scanner.scan_once()
    assert result["approved"] == 0


async def test_kalshi_books_come_from_one_request():
    from polykal.config.settings import KalshiConnCfg
    from polykal.connectors.kalshi import KalshiConnector

    conn = KalshiConnector(KalshiConnCfg())
    calls = []

    async def fake(path, params=None):
        calls.append(path)
        return {"orderbook_fp": {"yes_dollars": [["0.40", 10]], "no_dollars": [["0.55", 20]]}}

    conn.http.get_json = fake
    books = await conn.get_order_books(market(Venue.KALSHI, "K", "t"))
    assert len(calls) == 1
    assert books[Side.YES].asks[0].price == Decimal("0.45")  # 1 - best NO bid
    assert books[Side.NO].asks[0].price == Decimal("0.60")   # 1 - best YES bid
    await conn.close()


async def test_live_events_can_be_excluded(tmp_path, clock):
    from datetime import timedelta
    from polykal.discovery.service import DiscoveryService
    from tests.conftest import NOW

    live = market(Venue.KALSHI, "live", "Game", open_time=NOW - timedelta(hours=1))
    pre = market(Venue.KALSHI, "pre", "Game 2", open_time=NOW + timedelta(hours=1))
    for flag, expected in ((True, {"live", "pre"}), (False, {"pre"})):
        s = make_settings(tmp_path, universe={"include_live_events": flag})
        res = await DiscoveryService(s, [FakeConnector(Venue.KALSHI, [live, pre])], clock).discover()
        assert {m.market_id for m in res.by_venue[Venue.KALSHI]} == expected


async def test_failed_venue_refresh_keeps_previous_pairs(tmp_path, clock):
    connectors = _connectors()
    scanner = _scanner(tmp_path, clock, connectors, runtime={"discovery_interval_seconds": 30})
    assert (await scanner.scan_once())["approved"] == 1

    async def broken():
        raise RuntimeError("HTTP 429")
        yield  # pragma: no cover

    connectors[0].list_markets = broken
    clock.advance(31)
    await scanner.scan_once()
    await scanner._refresh_task
    after = await scanner.scan_once()
    assert after["approved"] == 1  # last good match list still priced
    assert scanner._universe["errors"]


def test_far_from_arb_pairs_are_priced_in_rotation(tmp_path, clock):
    from decimal import Decimal
    from types import SimpleNamespace
    scanner = _scanner(tmp_path, clock, _connectors())
    k = market(Venue.KALSHI, "K", TITLE)
    p = market(Venue.POLYMARKET, "P", TITLE)
    pairs = [(SimpleNamespace(match_id=f"m{i}"), k.model_copy(update={"market_id": f"K{i}"}),
              p.model_copy(update={"market_id": f"P{i}"})) for i in range(40)]
    scanner._pair_edge.update({f"m{i}": Decimal("-0.10") for i in range(30)})  # far
    scanner._pair_edge["m30"] = Decimal("-0.01")  # near an arb: every scan
    seen = {f"m{i}": 0 for i in range(40)}
    for _ in range(4):
        for d, _, _ in scanner._due_pairs(pairs):
            seen[d.match_id] += 1
    assert all(seen[f"m{i}"] == 1 for i in range(30))  # once per 4 scans
    assert all(seen[f"m{i}"] == 4 for i in range(30, 40))  # near or never priced


async def test_unchanged_no_edge_books_are_not_repriced(tmp_path, clock):
    connectors = _connectors(kalshi_no=book(Venue.KALSHI, "K", Side.NO, [("0.70", 100)]))
    version = {"v": 1}
    for c in connectors:
        c.book_signature = lambda m: version["v"]
    scanner = _scanner(tmp_path, clock, connectors, runtime={"cold_pair_every_scans": 1})
    first = await scanner.scan_once()
    assert first["executed"] == 0 and first["priced"] == 1
    calls = connectors[0].book_calls
    second = await scanner.scan_once()
    assert second.get("unchanged") == 1 and connectors[0].book_calls == calls
    version["v"] = 2  # a book changed: priced again
    third = await scanner.scan_once()
    assert not third.get("unchanged") and connectors[0].book_calls > calls


async def test_edge_gone_on_live_recheck_is_not_traded(tmp_path, clock):
    # Scan snapshot shows 0.40 + 0.50; by trade time Kalshi NO is 0.65 (no arb).
    good = book(Venue.KALSHI, "K", Side.NO, [("0.50", 100)], bids=[("0.45", 500)])
    moved = book(Venue.KALSHI, "K", Side.NO, [("0.65", 100)], bids=[("0.45", 500)])
    scanner = _scanner(tmp_path, clock, _connectors(kalshi_no=[good, moved, moved]))
    result = await scanner.scan_once()
    assert result["executed"] == 0
    assert _q(scanner, "SELECT * FROM trades") == []


async def test_updown_pairs_are_priced_by_their_own_fast_pass(tmp_path, clock):
    scanner = _scanner(tmp_path, clock, _connectors(), arbitrage={"updown_trading": True})
    await scanner._refresh_universe({}, [])
    u = scanner._universe
    u["pairs"] = [
        (d.model_copy(update={"evidence": {**d.evidence, "crypto_updown": True}}), k, p)
        for d, k, p in u["pairs"]
    ]
    scanner._fast_updown = True  # as while run() has the up/down loop going

    full = await scanner.scan_once()
    assert full["approved"] == 0 and full["executed"] == 0  # left to the fast pass

    fast = await scanner.updown_pass()
    assert fast["pairs"] == 1 and fast["executed"] == 1
    assert len(_q(scanner, "SELECT * FROM trades")) == 1


async def test_held_pairs_are_not_rechecked_or_stored_again(tmp_path, clock):
    connectors = _connectors()
    scanner = _scanner(tmp_path, clock, connectors)
    assert (await scanner.scan_once())["executed"] == 1
    stored = len(_q(scanner, "SELECT * FROM opportunities"))
    calls = connectors[0].book_calls
    again = await scanner.scan_once()
    assert again["executed"] == 0 and again.get("blocked") == 1
    assert len(_q(scanner, "SELECT * FROM opportunities")) == stored
    # Only the scan's own reads (pair + open position), no live re-check.
    assert connectors[0].book_calls - calls <= 4



async def test_no_trade_while_a_venue_book_read_is_failing(tmp_path, clock):
    from tests.conftest import make_opportunity
    scanner = _scanner(tmp_path, clock, _connectors())
    opp, _ = make_opportunity(scanner.settings, clock)
    assert scanner._entry_blocked(opp) is None
    scanner.health.failure("kalshi_books", "HTTP 503")
    assert "kalshi order books failing" in scanner._entry_blocked(opp)
    clock.advance(31)  # past venue_failure_cooldown_seconds
    assert scanner._entry_blocked(opp) is None
    scanner.health.failure("kalshi_books", "HTTP 503")
    scanner.health.success("kalshi_books")  # a later read worked
    assert scanner._entry_blocked(opp) is None


async def test_missing_book_of_a_closed_market_does_not_block_trading(tmp_path, clock):
    # A held market that closed has no book (HTTP 404): not a venue outage.
    from polykal.core.errors import ConnectorError
    from tests.conftest import make_opportunity
    connectors = _connectors()
    scanner = _scanner(tmp_path, clock, connectors)

    async def gone(market, side):
        raise ConnectorError("polymarket-clob", "No orderbook exists", status=404)

    connectors[1].get_order_book = gone
    assert await scanner.fetch_book(Venue.POLYMARKET, "P", Side.YES, "tok") is None
    opp, _ = make_opportunity(scanner.settings, clock)
    assert scanner._entry_blocked(opp) is None


async def test_maker_order_rests_then_fills_and_hedges(tmp_path, clock):
    connectors = _connectors(kalshi_no=book(Venue.KALSHI, "K", Side.NO, [("0.47", 100)],
                                            bids=[("0.45", 500)]))
    first = book(Venue.POLYMARKET, "P", Side.YES, [("0.50", 100)], bids=[("0.30", 500)])
    traded = book(Venue.POLYMARKET, "P", Side.YES, [("0.49", 50), ("0.50", 100)],
                  bids=[("0.30", 500)], fetched_at=clock.now() + timedelta(seconds=10))
    for c in connectors:
        c.books[("P", Side.YES)] = [first, traded]
    scanner = _scanner(tmp_path, clock, connectors, maker={"enabled": True})

    one = await scanner.scan_once()  # no taker arb: a bid rests at 0.49
    assert one["executed"] == 0 and one.get("maker_resting") == 1
    (order,) = scanner.maker.orders.values()
    assert order.price == Decimal("0.49") and order.poly_side is Side.YES

    clock.advance(10)
    two = await scanner.scan_once()  # an ask at 0.49: our bid traded
    assert two["executed"] == 1 and two.get("maker_filled") == 1
    trade = _q(scanner, "SELECT t.status, o.label FROM trades t JOIN opportunities o USING(opportunity_id)")
    assert len(trade) == 1 and trade[0]["label"].startswith("MAKER ")
    assert trade[0]["status"] == "hedged"
    assert scanner.maker.orders == {}

    report = build_report(tmp_path / "test.db", tmp_path / "rep")
    assert "Waiting orders" in (tmp_path / "rep" / "index.html").read_text()
    assert "Waiting orders" in step_summary_markdown(report)
    assert report["maker"]["filled_trades"] == 1 and report["maker"]["orders"]["filled"] == 1


def _maker_scanner(tmp_path, clock):
    connectors = _connectors(kalshi_no=book(Venue.KALSHI, "K", Side.NO, [("0.47", 100)],
                                            bids=[("0.45", 500)]))
    first = book(Venue.POLYMARKET, "P", Side.YES, [("0.50", 100)], bids=[("0.30", 500)])
    traded = book(Venue.POLYMARKET, "P", Side.YES, [("0.49", 50), ("0.50", 100)],
                  bids=[("0.30", 500)], fetched_at=clock.now() + timedelta(seconds=10))
    for c in connectors:
        c.books[("P", Side.YES)] = [first, traded]
    return _scanner(tmp_path, clock, connectors, maker={"enabled": True})


async def test_maker_fill_is_capped_by_cash_at_fill_time(tmp_path, clock):
    scanner = _maker_scanner(tmp_path, clock)
    await scanner.scan_once()
    (order,) = scanner.maker.orders.values()
    # Other resting bids now hold all but ~5 contracts' worth of the 90% exposure limit.
    held = Decimal("900") - Decimal("5.5") * order.opportunity.cost_per_contract
    own = scanner.maker.reserved
    scanner.maker.reserved = lambda: own() + held
    clock.advance(10)
    await scanner.scan_once()
    (trade,) = _q(scanner, "SELECT hedged_qty FROM trades")
    assert 1 <= trade["hedged_qty"] <= 5 < order.qty


async def test_taker_risk_sees_cash_reserved_by_resting_bids(tmp_path, clock):
    scanner = _maker_scanner(tmp_path, clock)
    await scanner.scan_once()
    from tests.conftest import make_opportunity
    opp, _ = make_opportunity(scanner.settings, clock)
    opp = opp.model_copy(update={"match_id": "other"})
    free = scanner.risk.evaluate(opp).approved_qty
    scanner.repository.set_kv("cash_balance", str(scanner.maker.reserved() + Decimal("2")))
    assert scanner.risk.evaluate(opp, reserved=scanner.maker.reserved()).approved_qty <= 2 < free


async def test_bid_on_a_pair_that_left_the_scan_is_cancelled(tmp_path, clock):
    scanner = _maker_scanner(tmp_path, clock)
    await scanner.scan_once()
    assert len(scanner.maker.orders) == 1
    scanner._open_pairs = lambda pairs: []  # market closed / dropped from the universe
    clock.advance(10)
    await scanner.scan_once()
    assert scanner.maker.orders == {} and scanner.maker.counts["cancelled"] == 1


def test_high_water_reset_applies_once(tmp_path, clock):
    from polykal.session import apply_high_water_reset
    scanner = _scanner(tmp_path, clock, _connectors(), risk={"high_water_reset": "2027-01-02"})
    repo = scanner.repository
    repo.set_kv("high_water_mark", "1199.54")  # a peak that was never real
    assert apply_high_water_reset(scanner.settings, repo, Decimal("946.79"))
    assert repo.get_kv("high_water_mark") == "946.79"
    repo.set_kv("high_water_mark", "990")  # a real new peak later on
    assert not apply_high_water_reset(scanner.settings, repo, Decimal("946.79"))
    assert repo.get_kv("high_water_mark") == "990"
