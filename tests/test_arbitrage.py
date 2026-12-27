from datetime import timedelta
from decimal import Decimal

from polykal.arbitrage.engine import ArbitrageEngine, direction_legs
from polykal.arbitrage.fees import FeeCalculator
from polykal.core.models import MatchDecision, MatchStatus, OppStatus, Side, Venue

from tests.conftest import NOW, book, make_settings, market


def _match(polarity="same", status=MatchStatus.APPROVED):
    return MatchDecision(
        match_id="m1", kalshi_market_id="K", polymarket_market_id="P",
        status=status, confidence=Decimal("0.95"), method="test",
        created_at=NOW, polarity=polarity,
    )


def _books(py="0.40", kn="0.50", ky="0.62", pn="0.61", size=100):
    return {
        (Venue.POLYMARKET, Side.YES): book(Venue.POLYMARKET, "P", Side.YES, [(py, size)], bids=[("0.30", 50)]),
        (Venue.KALSHI, Side.NO): book(Venue.KALSHI, "K", Side.NO, [(kn, size)], bids=[("0.45", 50)]),
        (Venue.KALSHI, Side.YES): book(Venue.KALSHI, "K", Side.YES, [(ky, size)], bids=[("0.40", 50)]),
        (Venue.POLYMARKET, Side.NO): book(Venue.POLYMARKET, "P", Side.NO, [(pn, size)], bids=[("0.50", 50)]),
    }


def _engine(tmp_path, clock, **kw):
    return ArbitrageEngine(make_settings(tmp_path, **kw), clock)


def test_kalshi_fee_formula_rounds_up_to_cent(settings):
    fees = FeeCalculator(settings.fees)
    # 0.07 * 100 * 0.5 * 0.5 = 1.75
    assert fees.kalshi_taker_fee(100, Decimal("0.5")).amount == Decimal("1.75")
    # 0.07 * 3 * 0.3 * 0.7 = 0.0441 -> 0.05
    assert fees.kalshi_taker_fee(3, Decimal("0.3")).amount == Decimal("0.05")


def test_polymarket_unverified_fee_policies(tmp_path):
    reject = FeeCalculator(make_settings(tmp_path).fees)
    est = reject.polymarket_taker_fee(100, Decimal("0.5"), "Politics")
    assert not est.reliable
    bound = FeeCalculator(
        make_settings(tmp_path, fees={"polymarket": {"unverified_fee_policy": "upper_bound"}}).fees
    )
    est = bound.polymarket_taker_fee(100, Decimal("0.5"), "Politics")
    assert est.reliable and est.bounded
    assert est.amount == Decimal("0.10") * 100 * Decimal("0.25")


def test_both_directions_evaluated_with_full_costs(tmp_path, clock):
    engine = _engine(tmp_path, clock)
    k = market(Venue.KALSHI, "K", "t")
    p = market(Venue.POLYMARKET, "P", "t")
    opps = {o.direction: o for o in engine.evaluate(_match(), k, p, _books())}
    # B: best asks 0.62 + 0.61 >= 1.00, no size can profit: not priced at all.
    assert set(opps) == {"A"}
    opps.update({o.direction: o for o in engine.evaluate(
        _match(), k, p, _books(ky="0.50", pn="0.49"))})  # B: 0.99 before costs

    a = opps["A"]
    assert a.leg_a.venue is Venue.POLYMARKET and a.leg_a.side is Side.YES
    assert a.leg_b.venue is Venue.KALSHI and a.leg_b.side is Side.NO
    assert a.qty == 100
    assert a.combined_cost == Decimal("90.00")
    assert a.fees_total == Decimal("1.75")
    assert a.slippage_allowance == Decimal("2.00")
    assert a.capital_required == Decimal("93.75")
    assert a.net_profit == Decimal("6.25")
    assert a.gross_profit == Decimal("10.00")
    assert a.roi == a.net_edge_pct == Decimal("6.25") / Decimal("93.75")
    assert a.status is OppStatus.EXECUTABLE and a.qualified

    b = opps["B"]
    assert b.net_profit < 0
    assert not b.qualified and b.status is OppStatus.REJECTED
    assert any("below" in r for r in b.reasons)


def test_quantity_stops_where_depth_becomes_unprofitable(tmp_path, clock):
    engine = _engine(tmp_path, clock)
    k = market(Venue.KALSHI, "K", "t")
    p = market(Venue.POLYMARKET, "P", "t")
    books = _books()
    books[(Venue.POLYMARKET, Side.YES)] = book(
        Venue.POLYMARKET, "P", Side.YES, [("0.40", 50), ("0.58", 500)]
    )
    books[(Venue.KALSHI, Side.NO)] = book(Venue.KALSHI, "K", Side.NO, [("0.50", 1000)])
    a = next(o for o in engine.evaluate(_match(), k, p, books) if o.direction == "A")
    assert a.qty == 50  # deeper level would make every pair lose money
    assert a.max_executable_qty == 550
    assert a.qualified


def test_min_edge_is_configurable(tmp_path, clock):
    engine = _engine(tmp_path, clock, arbitrage={"min_net_edge_pct": "0.10"})
    k = market(Venue.KALSHI, "K", "t")
    p = market(Venue.POLYMARKET, "P", "t")
    a = next(o for o in engine.evaluate(_match(), k, p, _books()) if o.direction == "A")
    assert not a.qualified


def test_stale_book_and_unverified_fee_block_execution(tmp_path, clock):
    engine = _engine(tmp_path, clock)
    k = market(Venue.KALSHI, "K", "t")
    p = market(Venue.POLYMARKET, "P", "t", category="Politics")  # fee unverified
    a = next(o for o in engine.evaluate(_match(), k, p, _books()) if o.direction == "A")
    assert a.status is OppStatus.ESTIMATED and not a.qualified

    p = market(Venue.POLYMARKET, "P", "t")
    books = _books()
    books[(Venue.KALSHI, Side.NO)] = book(
        Venue.KALSHI, "K", Side.NO, [("0.50", 100)], fetched_at=NOW - timedelta(minutes=5)
    )
    a = next(o for o in engine.evaluate(_match(), k, p, books) if o.direction == "A")
    assert not a.qualified
    assert any("Stale" in r for r in a.reasons)


def test_unapproved_match_is_never_executable(tmp_path, clock):
    engine = _engine(tmp_path, clock)
    k = market(Venue.KALSHI, "K", "t")
    p = market(Venue.POLYMARKET, "P", "t")
    opps = engine.evaluate(_match(status=MatchStatus.REVIEW), k, p, _books())
    assert opps and not any(o.qualified for o in opps)


def test_inverted_polarity_buys_same_sides():
    first, second, _ = direction_legs("A", "inverted")
    assert first == (Venue.POLYMARKET, Side.YES) and second == (Venue.KALSHI, Side.YES)
    first, second, _ = direction_legs("B", "inverted")
    assert first == (Venue.KALSHI, Side.NO) and second == (Venue.POLYMARKET, Side.NO)


def test_inverted_opportunity_prices_yes_yes(tmp_path, clock):
    engine = _engine(tmp_path, clock)
    k = market(Venue.KALSHI, "K", "t")
    p = market(Venue.POLYMARKET, "P", "t")
    books = _books(ky="0.50")
    a = next(o for o in engine.evaluate(_match("inverted"), k, p, books) if o.direction == "A")
    assert a.leg_b.side is Side.YES
    assert a.combined_cost == Decimal("90.00")
    assert a.polarity == "inverted"


def test_size_shrinks_to_fit_slippage_limit(tmp_path, clock):
    # Deeper size earns more in total but walks the book past the 2% limit:
    # the engine must pick the size risk will accept, not the deepest.
    engine = _engine(tmp_path, clock, risk={"max_slippage_pct": "0.02"})
    k = market(Venue.KALSHI, "K", "t")
    p = market(Venue.POLYMARKET, "P", "t")
    books = _books(size=2000)
    books[(Venue.POLYMARKET, Side.YES)] = book(
        Venue.POLYMARKET, "P", Side.YES, [("0.40", 100), ("0.45", 1900)], bids=[("0.30", 50)]
    )
    a = next(o for o in engine.evaluate(_match(), k, p, books) if o.direction == "A")
    assert a.qualified and a.qty == 100
    assert a.slippage_cost / a.capital_required <= Decimal("0.02")


def test_implausibly_large_edge_is_not_traded(tmp_path, clock):
    engine = _engine(tmp_path, clock)
    k = market(Venue.KALSHI, "K", "t")
    p = market(Venue.POLYMARKET, "P", "t")
    a = next(o for o in engine.evaluate(_match(), k, p, _books(py="0.05", kn="0.30"))
             if o.direction == "A")
    assert not a.qualified
    assert any("suspicious" in r for r in a.reasons)


def test_crypto_updown_pairs_need_the_higher_minimum_edge(tmp_path, clock):
    engine = _engine(
        tmp_path, clock,
        fees={"kalshi": {"taker_rate": "0", "maker_rate": "0"},
              "polymarket": {"unverified_fee_policy": "upper_bound",
                             "unverified_upper_bound_rate": "0"}},
        arbitrage={"slippage_buffer_ticks": 0, "updown_trading": True},
    )
    k = market(Venue.KALSHI, "K", "t")
    p = market(Venue.POLYMARKET, "P", "t")
    books = _books(py="0.49", kn="0.505")  # direction A: ~0.5% edge, no fees

    plain = {o.direction: o for o in engine.evaluate(_match(), k, p, books)}["A"]
    assert Decimal("0.001") < plain.net_edge_pct < Decimal("0.01")
    assert plain.status is OppStatus.EXECUTABLE

    updown = _match().model_copy(update={"evidence": {"crypto_updown": True}})
    gated = {o.direction: o for o in engine.evaluate(updown, k, p, books)}["A"]
    assert gated.status is not OppStatus.EXECUTABLE
    assert any("below the 0.01 threshold" in r for r in gated.reasons)


def test_updown_trading_off_by_default(tmp_path, clock):
    engine = _engine(tmp_path, clock)
    updown = _match().model_copy(update={"evidence": {"crypto_updown": True}})
    k = market(Venue.KALSHI, "K", "t")
    p = market(Venue.POLYMARKET, "P", "t")
    a = {o.direction: o for o in engine.evaluate(updown, k, p, _books())}["A"]
    assert a.status is not OppStatus.EXECUTABLE
    assert any("up/down trading is off" in r for r in a.reasons)


def test_no_new_updown_trade_near_the_window_close(tmp_path, clock):
    engine = _engine(tmp_path, clock, arbitrage={"updown_trading": True})
    updown = _match().model_copy(update={"evidence": {"crypto_updown": True}})
    books = _books()  # direction A: 0.40 + 0.50, a clear edge

    def direction_a(minutes):
        close = NOW + timedelta(minutes=minutes)
        k = market(Venue.KALSHI, "K", "t", close=close)
        p = market(Venue.POLYMARKET, "P", "t", close=close)
        return {o.direction: o for o in engine.evaluate(updown, k, p, books)}["A"]

    assert direction_a(10).status is OppStatus.EXECUTABLE
    late = direction_a(4)
    assert late.status is not OppStatus.EXECUTABLE
    assert any("closes in 240s" in r for r in late.reasons)
    # Other markets are not affected by the cutoff.
    k = market(Venue.KALSHI, "K", "t", close=NOW + timedelta(minutes=4))
    p = market(Venue.POLYMARKET, "P", "t", close=NOW + timedelta(minutes=4))
    plain = {o.direction: o for o in engine.evaluate(_match(), k, p, books)}["A"]
    assert plain.status is OppStatus.EXECUTABLE


def test_polymarket_market_fee_rate_is_used(tmp_path):
    from polykal.config.settings import PolyConnCfg
    from polykal.connectors.polymarket import PolymarketConnector

    fees = FeeCalculator(make_settings(tmp_path).fees)
    # Polymarket docs table: 100 shares at 0.30, sports rate 0.05 -> $1.05.
    est = fees.taker_fee(Venue.POLYMARKET, 100, Decimal("0.30"), fee_rate=Decimal("0.05"))
    assert est.amount == Decimal("1.05000") and est.reliable
    conn = PolymarketConnector(PolyConnCfg())
    base = {"conditionId": "0xa", "question": "Q?", "outcomes": '["Yes","No"]',
            "clobTokenIds": '["1","2"]', "endDate": "2026-12-30T00:00:00Z"}
    rate = lambda extra: conn._normalise_market({**base, **extra}).fee_rate
    assert rate({"feesEnabled": True, "feeSchedule": {"exponent": 1, "rate": 0.01}}) == Decimal("0.01")
    assert rate({"feesEnabled": False}) == 0
    assert rate({}) is None  # unknown: configured taker_rate applies
