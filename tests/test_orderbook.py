from datetime import timedelta
from decimal import Decimal

from polykal.core.models import Side, Venue
from polykal.orderbooks.book import (
    available_quantity,
    executable_quantity,
    quote_buy,
    quote_sell,
    validate_book,
)

from tests.conftest import NOW, book


def test_quote_buy_walks_multiple_levels():
    b = book(Venue.KALSHI, "K", Side.YES, [("0.40", 10), ("0.42", 10), ("0.45", 100)])
    q = quote_buy(b, 25)
    assert q.complete
    assert q.gross_cost == Decimal("0.40") * 10 + Decimal("0.42") * 10 + Decimal("0.45") * 5
    assert q.top_price == Decimal("0.40")
    assert q.worst_price == Decimal("0.45")
    # Slippage is the cost above top-of-book caused by depth.
    assert q.slippage == q.gross_cost - Decimal("0.40") * 25


def test_quote_buy_insufficient_liquidity_is_incomplete():
    b = book(Venue.KALSHI, "K", Side.YES, [("0.40", 5)])
    q = quote_buy(b, 10)
    assert not q.complete
    assert q.filled_qty == 5


def test_haircut_reduces_available_depth():
    b = book(Venue.POLYMARKET, "P", Side.YES, [("0.40", 100), ("0.50", 100)])
    assert available_quantity(b) == 200
    assert available_quantity(b, Decimal("0.5")) == 100
    q = quote_buy(b, 60, available_fraction=Decimal("0.5"))
    assert q.levels_used[0] == ("0.40", "50.0")


def test_quote_sell_walks_bids():
    b = book(Venue.KALSHI, "K", Side.YES, [("0.60", 5)], bids=[("0.55", 4), ("0.50", 10)])
    q = quote_sell(b, 6)
    assert q.gross_cost == Decimal("0.55") * 4 + Decimal("0.50") * 2


def test_executable_quantity_uses_both_books():
    a = book(Venue.KALSHI, "K", Side.YES, [("0.40", 30)])
    b = book(Venue.POLYMARKET, "P", Side.NO, [("0.50", 12)])
    assert executable_quantity(a, b, 100) == 12
    assert executable_quantity(a, b, 5) == 5


def test_validate_book_rejects_invalid_books():
    ok = book(Venue.KALSHI, "K", Side.YES, [("0.40", 10)], bids=[("0.38", 10)])
    assert validate_book(ok, NOW, 8) is None
    assert validate_book(book(Venue.KALSHI, "K", Side.YES, []), NOW, 8) == "No asks available"
    crossed = book(Venue.KALSHI, "K", Side.YES, [("0.40", 10)], bids=[("0.41", 10)])
    assert "Crossed" in validate_book(crossed, NOW, 8)
    stale = book(Venue.KALSHI, "K", Side.YES, [("0.40", 10)], fetched_at=NOW - timedelta(seconds=30))
    assert "Stale" in validate_book(stale, NOW, 8)
