from datetime import timedelta
from decimal import Decimal

from polykal.arbitrage.engine import ArbitrageEngine
from polykal.core.models import MatchDecision, MatchStatus, Side, Venue
from polykal.execution.maker import MakerDesk

from tests.conftest import book, make_settings, market


def _setup(tmp_path, clock, **overrides):
    settings = make_settings(tmp_path, **overrides)
    desk = MakerDesk(settings, ArbitrageEngine(settings, clock), clock)
    match = MatchDecision(
        match_id="m1", kalshi_market_id="K", polymarket_market_id="P",
        status=MatchStatus.APPROVED, confidence=Decimal("1"), method="test",
        created_at=clock.now(),
    )
    return settings, desk, match


def _books(clock, poly_yes_ask="0.50", kalshi_no_ask="0.47"):
    now = clock.now()
    return {
        # No taker arb: 0.50 + 0.47 + Kalshi fee + 2c buffer > 1; maker at 0.49 clears.
        (Venue.POLYMARKET, Side.YES): book(Venue.POLYMARKET, "P", Side.YES,
                                           [(poly_yes_ask, 100)], bids=[("0.45", 100)], fetched_at=now),
        (Venue.KALSHI, Side.NO): book(Venue.KALSHI, "K", Side.NO, [(kalshi_no_ask, 100)],
                                      bids=[("0.40", 100)], fetched_at=now),
        (Venue.KALSHI, Side.YES): book(Venue.KALSHI, "K", Side.YES, [("0.60", 100)], fetched_at=now),
        (Venue.POLYMARKET, Side.NO): book(Venue.POLYMARKET, "P", Side.NO, [("0.60", 100)], fetched_at=now),
    }


def _markets():
    return market(Venue.KALSHI, "K", "t"), market(Venue.POLYMARKET, "P", "t")


def test_candidate_uses_zero_fee_and_one_tick_below(tmp_path, clock):
    _, desk, match = _setup(tmp_path, clock)
    books = _books(clock)
    taker = ArbitrageEngine(desk.settings, clock).evaluate(match, *_markets(), books)
    assert not any(o.qualified for o in taker)
    opp = desk.candidate(match, *_markets(), books)
    assert opp is not None and opp.qualified and opp.direction == "A"
    assert opp.label.startswith("MAKER ")
    assert opp.leg_a.venue is Venue.POLYMARKET and opp.leg_a.vwap == Decimal("0.49")
    assert opp.leg_a.fee == Decimal("0")


def test_no_asks_gives_no_candidate(tmp_path, clock):
    _, desk, match = _setup(tmp_path, clock)
    books = _books(clock)
    books[(Venue.POLYMARKET, Side.YES)] = book(Venue.POLYMARKET, "P", Side.YES, [],
                                               bids=[("0.45", 100)], fetched_at=clock.now())
    assert desk.candidate(match, *_markets(), books) is None


def test_fill_needs_a_later_book(tmp_path, clock):
    _, desk, match = _setup(tmp_path, clock)
    opp = desk.candidate(match, *_markets(), _books(clock))
    assert desk.rest("m1", opp, 20, Decimal("1000"))
    through = book(Venue.POLYMARKET, "P", Side.YES, [("0.49", 50)], fetched_at=clock.now())
    assert desk.fill("m1", through) == 0  # same snapshot the order was priced from
    clock.advance(2)
    later = through.model_copy(update={"fetched_at": clock.now()})
    assert desk.fill("m1", book(Venue.POLYMARKET, "P", Side.YES, [("0.50", 50)],
                                fetched_at=clock.now())) == 0  # ask still above our bid
    assert desk.fill("m1", later) == 20
    desk.take("m1")
    assert "m1" not in desk.orders and desk.counts["filled"] == 1


def test_fill_qty_is_haircut_ask_size(tmp_path, clock):
    _, desk, match = _setup(tmp_path, clock, arbitrage={"liquidity_haircut_pct": "0.25"})
    opp = desk.candidate(match, *_markets(), _books(clock))
    assert desk.rest("m1", opp, 20, Decimal("1000"))
    clock.advance(2)
    thin = book(Venue.POLYMARKET, "P", Side.YES, [("0.48", 8), ("0.49", 4), ("0.50", 99)],
                fetched_at=clock.now())
    assert desk.fill("m1", thin) == 9  # (8 + 4) x 0.75


def test_rest_respects_cash_and_max_orders(tmp_path, clock):
    _, desk, match = _setup(tmp_path, clock, maker={"max_orders": 1})
    opp = desk.candidate(match, *_markets(), _books(clock))
    assert not desk.rest("m1", opp, 20, Decimal("5"))  # 20 x ~0.98 > 5 cash
    assert desk.orders == {}
    assert desk.rest("m1", opp, 20, Decimal("1000"))
    assert desk.reserved() == opp.cost_per_contract * 20
    assert not desk.rest("m2", opp, 20, Decimal("1000"))  # max_orders reached
    posted = desk.orders["m1"].posted_at
    clock.advance(1)
    assert desk.rest("m1", opp, 20, Decimal("1000"))  # unchanged: keeps queue time
    assert desk.orders["m1"].posted_at == posted


def test_maker_leg_keeps_its_real_fee_rate_for_unwinds(tmp_path, clock):
    _, desk, match = _setup(tmp_path, clock)
    kalshi, poly = _markets()
    poly = poly.model_copy(update={"fee_rate": Decimal("0.05")})
    opp = desk.candidate(match, kalshi, poly, _books(clock))
    assert opp.leg_a.fee == Decimal("0")  # resting: no fee to buy
    assert opp.leg_a.fee_rate == Decimal("0.05")  # selling it back is a taker order


def test_crossed_or_stale_book_does_not_fill(tmp_path, clock):
    _, desk, match = _setup(tmp_path, clock)
    opp = desk.candidate(match, *_markets(), _books(clock))
    assert desk.rest("m1", opp, 20, Decimal("1000"))
    clock.advance(2)
    crossed = book(Venue.POLYMARKET, "P", Side.YES, [("0.49", 50)], bids=[("0.49", 10)],
                   fetched_at=clock.now())
    assert desk.fill("m1", crossed) == 0 and "m1" in desk.orders


def test_stale_book_gives_no_candidate(tmp_path, clock):
    _, desk, match = _setup(tmp_path, clock)
    old = _books(clock)[(Venue.POLYMARKET, Side.YES)]
    clock.advance(120)  # max_book_age_seconds is 60 in tests
    books = {**_books(clock), (Venue.POLYMARKET, Side.YES): old}  # only Polymarket is stale
    assert desk.candidate(match, *_markets(), books) is None


def test_unchanged_bid_is_cancelled_when_cash_runs_out(tmp_path, clock):
    _, desk, match = _setup(tmp_path, clock)
    opp = desk.candidate(match, *_markets(), _books(clock))
    assert desk.rest("m1", opp, 20, Decimal("1000"))
    reserved = desk.reserved()
    assert not desk.rest("m1", opp, 20, Decimal("5") - reserved)  # cash fell to 5
    assert desk.orders == {}
