from decimal import Decimal

import pytest

from polykal.core.models import Side, Venue
from polykal.execution.paper import DuplicateExecution, PaperExecutor
from polykal.execution.recovery import RecoveryManager

from tests.conftest import book, make_opportunity, make_settings, no_sleep


def _setup(tmp_path, clock, **overrides):
    settings = make_settings(tmp_path, **overrides)
    executor = PaperExecutor(settings, clock, sleep=no_sleep)
    return settings, executor, RecoveryManager(settings, executor)


def _provider(sequence):
    """Second-leg books returned in order; the last one repeats."""
    books = list(sequence)

    async def provider(venue, market_id, side):
        if venue is Venue.KALSHI:
            return books.pop(0) if len(books) > 1 else books[0]
        return None

    return provider


def _kalshi_no(asks, bids=(("0.45", 500),)):
    return book(Venue.KALSHI, "K", Side.NO, list(asks), bids=list(bids))


async def test_both_legs_fill_and_are_recorded_separately(tmp_path, clock):
    settings, executor, recovery = _setup(tmp_path, clock)
    opp, books = make_opportunity(settings, clock)
    trade = await executor.execute(opp, 10, books, recovery=recovery)
    assert trade.status == "hedged"
    assert [o.filled_qty for o in trade.legs] == [10, 10]
    assert [o.leg for o in trade.legs] == ["a", "b"]
    assert trade.hedged_qty == 10 and trade.unhedged_qty == 0
    kalshi_fee = Decimal("0.18")  # ceil(0.07*10*0.5*0.5 = 0.175)
    assert trade.fees == kalshi_fee
    assert trade.cash_out == Decimal("4.00") + Decimal("5.00") + kalshi_fee


async def test_partial_second_leg_completed_when_economic(tmp_path, clock):
    settings, executor, recovery = _setup(tmp_path, clock)
    opp, books = make_opportunity(settings, clock)
    provider = _provider([_kalshi_no([("0.50", 4)]), _kalshi_no([("0.52", 100)])])
    trade = await executor.execute(opp, 10, books, book_provider=provider, recovery=recovery)
    entry_b = trade.legs[1]
    assert entry_b.status == "partial" and entry_b.filled_qty == 4
    assert trade.audit["entry_filled"] == {"a": 10, "b": 4}
    assert trade.recovery[0]["action"] == "complete"
    assert trade.recovery[0]["filled_qty"] == 6
    assert trade.hedged_qty == 10 and trade.unhedged_qty == 0
    assert "recovery" in trade.result


async def test_uneconomic_completion_reduces_the_long_leg(tmp_path, clock):
    settings, executor, recovery = _setup(tmp_path, clock)
    opp, books = make_opportunity(settings, clock)
    provider = _provider([_kalshi_no([("0.50", 4)]), _kalshi_no([("0.70", 100)])])
    trade = await executor.execute(opp, 10, books, book_provider=provider, recovery=recovery)
    actions = [(s["action"], s["outcome"]) for s in trade.recovery]
    assert actions[0] == ("complete", "skipped")
    assert actions[1][0] == "reduce" and trade.recovery[1]["filled_qty"] == 6
    # Sold 6 Polymarket YES bought at 0.40 into the 0.30 bid: loss 0.60.
    assert trade.realized_pnl == Decimal("-0.60")
    assert trade.leg_a_qty == trade.leg_b_qty == 4
    assert trade.status == "partially_hedged"


async def test_one_sided_fill_is_never_reported_as_hedged(tmp_path, clock):
    settings, executor, recovery = _setup(tmp_path, clock, recovery={"policy": "complete"})
    opp, books = make_opportunity(settings, clock)
    provider = _provider([_kalshi_no([], bids=[])])
    trade = await executor.execute(opp, 10, books, book_provider=provider, recovery=recovery)
    assert trade.legs[1].filled_qty == 0
    assert trade.status == "unhedged"
    assert trade.unhedged_qty == 10 and trade.hedged_qty == 0
    assert all(s["outcome"] == "skipped" for s in trade.recovery)


async def test_wait_policy_leaves_exposure_tracked(tmp_path, clock):
    settings, executor, recovery = _setup(tmp_path, clock, recovery={"policy": "wait"})
    opp, books = make_opportunity(settings, clock)
    provider = _provider([_kalshi_no([("0.50", 3)])])
    trade = await executor.execute(opp, 10, books, book_provider=provider, recovery=recovery)
    assert trade.status == "partially_hedged"
    assert trade.unhedged_qty == 7
    assert trade.recovery[0]["outcome"] == "waiting"


async def test_rejected_first_leg_creates_no_exposure(tmp_path, clock):
    settings, executor, recovery = _setup(tmp_path, clock, execution={"leg_failure_prob": "1"})
    opp, books = make_opportunity(settings, clock)
    trade = await executor.execute(opp, 10, books, recovery=recovery)
    assert trade.status == "rejected"
    assert trade.legs[0].status == "rejected"
    assert trade.legs[1].filled_qty == 0 and "Not sent" in trade.legs[1].reason
    assert trade.cash_out == 0


async def test_duplicate_execution_is_refused(tmp_path, clock):
    settings, executor, recovery = _setup(tmp_path, clock)
    opp, books = make_opportunity(settings, clock)
    await executor.execute(opp, 5, books)
    with pytest.raises(DuplicateExecution):
        await executor.execute(opp, 5, books)


async def test_price_movement_never_fills_through_the_limit(tmp_path, clock):
    settings, executor, _ = _setup(
        tmp_path, clock,
        execution={"price_drift_ticks_std": "3", "liquidity_decay_pct": "0.5", "rng_seed": 3},
    )
    deep = book(Venue.POLYMARKET, "P", Side.YES, [("0.40", 5), ("0.41", 5), ("0.45", 50)])
    from polykal.execution.paper import LegState

    leg = LegState(leg="a", venue=Venue.POLYMARKET, market_id="P", side=Side.YES)
    statuses = set()
    for _ in range(40):
        order = executor.buy_leg(leg, deep, 10, "entry", 0)
        statuses.add(order.status)
        if order.filled_qty:
            assert order.avg_price <= order.limit_price
            assert order.filled_qty <= 10
    assert "partial" in statuses or "unfilled" in statuses  # liquidity/price moved



async def test_second_leg_capped_at_the_cheaper_of_completing_or_unwinding(tmp_path, clock):
    settings, executor, recovery = _setup(tmp_path, clock)
    # Polymarket YES bought at 0.40 first; Kalshi NO then jumps 0.50 -> 0.65,
    # so the pair would cost 1.05 for a 1.00 payout.
    jumped = _provider([_kalshi_no([("0.65", 100)])])

    # Narrow first-leg spread (bid 0.39): selling back loses 0.02 < 0.05.
    opp, books = make_opportunity(settings, clock)
    books[(Venue.POLYMARKET, Side.YES)] = book(
        Venue.POLYMARKET, "P", Side.YES, [("0.40", 100)], bids=[("0.39", 500)]
    )
    trade = await executor.execute(opp, 10, books, book_provider=jumped, recovery=recovery)
    assert trade.legs[1].filled_qty == 0 and trade.legs[1].limit_price == Decimal("0.62")
    assert trade.status == "aborted" and trade.leg_a_qty == trade.leg_b_qty == 0
    assert trade.realized_pnl == Decimal("-0.10")  # 10 x (0.40 - 0.39)

    # Wide first-leg spread (bid 0.30): completing at 0.65 loses less than selling.
    opp, books = make_opportunity(settings, clock)
    opp = opp.model_copy(update={"opportunity_id": "wide"})
    trade = await executor.execute(opp, 10, books, book_provider=jumped, recovery=recovery)
    assert trade.status == "hedged" and trade.legs[1].avg_price == Decimal("0.65")


async def test_thinner_leg_is_bought_first(tmp_path, clock):
    settings, executor, recovery = _setup(tmp_path, clock)
    opp, books = make_opportunity(settings, clock)
    # Kalshi NO (leg b) shows far less spare depth than Polymarket YES.
    opp = opp.model_copy(update={
        "leg_a": opp.leg_a.model_copy(update={"available_qty": 500}),
        "leg_b": opp.leg_b.model_copy(update={"available_qty": 12}),
    })
    trade = await executor.execute(opp, 10, books, recovery=recovery)
    assert [o.leg for o in trade.legs] == ["b", "a"]
    assert trade.status == "hedged" and trade.leg_a_qty == trade.leg_b_qty == 10


async def test_maker_leg_fills_at_its_price_without_fee(tmp_path, clock):
    settings, executor, recovery = _setup(
        tmp_path, clock, execution={"leg_failure_prob": "1"},  # maker leg skips the roll
        fees={"polymarket": {"gas_cost_per_trade": "0.01", "per_category_taker_rate": {"Crypto": "0.05"}}},
    )
    opp, books = make_opportunity(settings, clock)
    # Even with every taker order rejected, the maker leg (a) is already filled.
    trade = await executor.execute(opp, 10, books, recovery=recovery, maker_leg="a")
    maker = trade.legs[0]
    assert maker.leg == "a" and maker.status == "filled" and maker.filled_qty == 10
    assert maker.avg_price == Decimal("0.40") and maker.fees == Decimal("0.01")
    assert maker.reason == "Simulated maker fill"


async def test_maker_fill_with_moved_hedge_runs_recovery(tmp_path, clock):
    settings, executor, recovery = _setup(tmp_path, clock)
    opp, books = make_opportunity(settings, clock)
    jumped = _provider([_kalshi_no([("0.70", 100)])])  # Kalshi moved against us
    trade = await executor.execute(
        opp, 10, books, book_provider=jumped, recovery=recovery, maker_leg="a"
    )
    # Completing at 0.70 loses less than selling 0.40 YES into the 0.30 bid:
    # hedged, but the pair costs more than it pays (loss booked).
    assert trade.legs[1].avg_price == Decimal("0.70") and trade.status == "hedged"
    assert trade.cash_out > Decimal("10")  # 10 pairs pay 10.00

    # Narrow spread: unwinding is cheaper, the hedge is not sent above the cap.
    opp, books = make_opportunity(settings, clock)
    opp = opp.model_copy(update={"opportunity_id": "narrow"})
    books[(Venue.POLYMARKET, Side.YES)] = book(
        Venue.POLYMARKET, "P", Side.YES, [("0.40", 100)], bids=[("0.39", 500)]
    )
    trade = await executor.execute(
        opp, 10, books, book_provider=jumped, recovery=recovery, maker_leg="a"
    )
    assert trade.legs[1].filled_qty == 0 and trade.recovery
    assert trade.status != "hedged" and trade.realized_pnl < 0
