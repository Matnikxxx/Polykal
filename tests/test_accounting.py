import sqlite3
from decimal import Decimal

from polykal.database.db import Database
from polykal.database.repository import Repository
from polykal.execution.paper import PaperExecutor
from polykal.execution.recovery import RecoveryManager
from polykal.portfolio.accounting import PortfolioAccounting
from polykal.portfolio.metrics import compute_metrics

from tests.conftest import book, make_opportunity, make_settings, no_sleep
from polykal.core.models import Side, Venue


def _env(tmp_path, clock, **overrides):
    settings = make_settings(tmp_path, **overrides)
    repo = Repository(Database(settings.database.path), settings.capital.starting_capital)
    executor = PaperExecutor(settings, clock, sleep=no_sleep)
    return settings, repo, executor, PortfolioAccounting(repo, settings, clock)


def _metrics(repo):
    cx = repo.db.connect()
    try:
        return compute_metrics(cx)
    finally:
        cx.close()


async def test_hedged_trade_updates_cash_ledger_and_legs_atomically(tmp_path, clock):
    settings, repo, executor, acct = _env(tmp_path, clock)
    opp, books = make_opportunity(settings, clock)
    trade = await executor.execute(opp, 10, books)
    position_id = acct.record(opp, trade, "s1")

    assert repo.cash_balance() == Decimal("1000") - trade.cash_out
    legs = repo.position_legs(position_id)
    assert [(l["leg"], l["qty"]) for l in legs] == [("a", 10), ("b", 10)]
    m = _metrics(repo)
    assert m["invested"] == trade.cash_out
    assert m["market_value"] == Decimal("10")  # 10 hedged pairs pay $1 each
    assert m["unrealized_pnl"] == Decimal("10") - trade.cash_out
    assert m["ledger_consistent"]
    assert m["completed_arbitrages"] == 1
    orders = repo.db.query_all("SELECT * FROM orders")
    fills = repo.db.query_all("SELECT * FROM fills")
    assert len(orders) == 2 and len(fills) == 2
    ledger_sum = sum(Decimal(r["amount"]) for r in repo.db.query_all("SELECT amount FROM ledger"))
    assert ledger_sum == repo.cash_balance()


async def test_duplicate_record_is_ignored(tmp_path, clock):
    settings, repo, executor, acct = _env(tmp_path, clock)
    opp, books = make_opportunity(settings, clock)
    trade = await executor.execute(opp, 10, books)
    assert acct.record(opp, trade) is not None
    cash = repo.cash_balance()
    assert acct.record(opp, trade) is None
    assert repo.cash_balance() == cash
    assert len(repo.db.query_all("SELECT * FROM trades")) == 1


async def test_partial_fill_recovery_losses_are_realized(tmp_path, clock):
    settings, repo, executor, acct = _env(tmp_path, clock)
    opp, books = make_opportunity(settings, clock)
    thin = book(Venue.KALSHI, "K", Side.NO, [("0.50", 4)], bids=[("0.45", 10)])
    gone = book(Venue.KALSHI, "K", Side.NO, [("0.90", 100)], bids=[("0.45", 10)])
    seq = [thin, gone]

    async def provider(venue, market_id, side):
        return (seq.pop(0) if len(seq) > 1 else seq[0]) if venue is Venue.KALSHI else None

    trade = await executor.execute(
        opp, 10, books, book_provider=provider, recovery=RecoveryManager(settings, executor)
    )
    position_id = acct.record(opp, trade)
    position = dict(repo.db.query_one("SELECT * FROM positions WHERE position_id = ?", (position_id,)))
    assert Decimal(position["realized_pnl"]) == Decimal("-0.60")
    assert position["hedged_qty"] == 4 and position["unhedged_qty"] == 0
    actions = repo.db.query_all("SELECT action, outcome FROM recovery_actions")
    assert [tuple(a) for a in actions][-1][0] == "reduce"
    m = _metrics(repo)
    assert m["realized_pnl"] == Decimal("-0.60")
    assert m["ledger_consistent"]
    assert m["partial_trades"] == 1


async def test_settlement_closes_position_and_realizes_pnl(tmp_path, clock):
    settings, repo, executor, acct = _env(tmp_path, clock)
    opp, books = make_opportunity(settings, clock)
    trade = await executor.execute(opp, 10, books)
    position_id = acct.record(opp, trade)
    pnl = acct.settle(position_id, {"a": "YES", "b": "YES"})  # Poly YES won, Kalshi NO lost
    assert pnl == Decimal("10") - trade.cash_out
    m = _metrics(repo)
    assert m["open_positions"] == 0 and m["closed_positions"] == 1
    assert m["cash"] == Decimal("1000") - trade.cash_out + Decimal("10")
    assert m["realized_pnl"] == pnl and m["unrealized_pnl"] == 0
    assert m["win_rate"] == 1
    assert m["ledger_consistent"]


async def test_account_persists_across_restarts_without_reset(tmp_path, clock):
    settings, repo, executor, acct = _env(tmp_path, clock)
    opp, books = make_opportunity(settings, clock)
    trade = await executor.execute(opp, 10, books)
    acct.record(opp, trade)
    cash = repo.cash_balance()

    # New process, different configured capital: existing account must survive.
    reopened = Repository(Database(settings.database.path), Decimal("5000"))
    assert reopened.get_kv("initial_capital") == "1000.00"
    assert reopened.cash_balance() == cash
    assert len(reopened.active_positions()) == 1
    cx = sqlite3.connect(settings.database.path)
    assert cx.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    cx.close()


def test_old_schema_is_migrated(tmp_path):
    path = tmp_path / "old.db"
    cx = sqlite3.connect(path)
    cx.executescript(
        "CREATE TABLE scans (id INTEGER PRIMARY KEY, started_at TEXT, status TEXT);"
        "CREATE TABLE positions (position_id TEXT PRIMARY KEY, status TEXT);"
    )
    cx.close()
    Database(str(path))
    cx = sqlite3.connect(path)
    cols = {r[1] for r in cx.execute("PRAGMA table_info(positions)")}
    assert {"hedged_qty", "recovery_deadline", "cost_basis"} <= cols
    tables = {r[0] for r in cx.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"orders", "fills", "position_legs", "recovery_actions", "sessions"} <= tables
    cx.close()


async def test_equity_snapshot_and_drawdown(tmp_path, clock):
    settings, repo, executor, acct = _env(tmp_path, clock)
    acct.snapshot("s1")
    repo.set_kv("cash_balance", "900")  # simulate a loss
    value = acct.snapshot("s1")
    assert value["drawdown"] == Decimal("0.1")
    assert _metrics(repo)["max_drawdown"] == Decimal("0.1")


async def test_mark_updates_only_held_legs_and_sees_new_positions(tmp_path, clock):
    settings, repo, executor, acct = _env(tmp_path, clock)
    acct.mark(Venue.KALSHI, "NOT-HELD", Side.YES, Decimal("0.40"))  # caches: nothing held
    opp, books = make_opportunity(settings, clock)
    trade = await executor.execute(opp, 10, books)
    position_id = acct.record(opp, trade, "s1")
    leg = repo.position_legs(position_id)[0]
    acct.mark(Venue(leg["venue"]), leg["market_id"], Side(leg["side"]), Decimal("0.33"))
    marked = {l["leg"]: l["mark_price"] for l in repo.position_legs(position_id)}
    assert marked[leg["leg"]] == "0.33"  # the cache was refreshed by the new position
    acct.mark(Venue.KALSHI, "NOT-HELD", Side.YES, Decimal("0.40"))
    assert len(repo.db.query_all("SELECT * FROM position_legs WHERE mark_price IS NOT NULL")) == 1


async def test_fair_price_settlement_pays_the_kalshi_value(tmp_path, clock):
    # Kalshi pays YES a fixed value (player did not play); NO gets the rest.
    settings, repo, executor, acct = _env(tmp_path, clock)
    opp, books = make_opportunity(settings, clock)
    trade = await executor.execute(opp, 10, books)
    position_id = acct.record(opp, trade)
    pnl = acct.settle(position_id, {"a": "0.61", "b": "0.61"})  # YES 6.10 + NO 3.90
    assert pnl == Decimal("10") - trade.cash_out
    m = _metrics(repo)
    assert m["open_positions"] == 0 and m["ledger_consistent"]
    assert m["cash"] == Decimal("1000") - trade.cash_out + Decimal("10")


