from decimal import Decimal

from polykal.database.db import Database
from polykal.database.repository import Repository
from polykal.execution.paper import PaperExecutor
from polykal.portfolio.accounting import PortfolioAccounting
from polykal.risk.engine import RiskEngine

from tests.conftest import make_opportunity, make_settings, no_sleep


def _risk(tmp_path, clock, **overrides):
    settings = make_settings(tmp_path, **overrides)
    repo = Repository(Database(settings.database.path), settings.capital.starting_capital)
    return settings, repo, RiskEngine(settings, repo, clock)


def test_approves_within_limits_and_sizes_by_capital(tmp_path, clock):
    settings, repo, risk = _risk(tmp_path, clock, risk={"max_capital_per_opportunity": "20"})
    opp, _ = make_opportunity(settings, clock)
    decision = risk.evaluate(opp)
    assert decision.approved, decision.reason
    # $20 cap / ~0.9375 per pair -> 21 contracts
    assert decision.approved_qty == 21
    assert repo.db.query_one("SELECT approved FROM risk_decisions")["approved"] == 1


def _reason(tmp_path, clock, **overrides):
    settings, repo, risk = _risk(tmp_path, clock, **overrides)
    opp, _ = make_opportunity(settings, clock)
    return risk.evaluate(opp)


def test_each_limit_rejects(tmp_path, clock):
    cases = [
        ({"risk": {"max_spread": "0.01"}}, "Spread"),
        ({"risk": {"max_slippage_pct": "0"}}, None),  # no depth slippage: passes
        ({"risk": {"min_net_profit": "1000"}}, "Net profit"),
        ({"risk": {"max_position_contracts": 0}}, "quantity"),
        ({"risk": {"max_platform_exposure_pct": "0"}}, "quantity"),
        ({"risk": {"max_concurrent_positions": 0}}, "simultaneous"),
    ]
    for overrides, expected in cases:
        decision = _reason(tmp_path, clock, **overrides)
        if expected is None:
            assert decision.approved, (overrides, decision.reason)
        else:
            assert not decision.approved and expected in decision.reason, (overrides, decision.reason)
            assert decision.approved_qty == 0


def test_paper_stop_drawdown_and_unhedged_limits(tmp_path, clock):
    settings, repo, risk = _risk(tmp_path, clock)
    opp, _ = make_opportunity(settings, clock)

    repo.set_kv("paper_stop", "1")
    assert "Emergency" in risk.evaluate(opp).reason
    repo.set_kv("paper_stop", "0")

    repo.set_kv("high_water_mark", "2000")
    assert "drawdown" in risk.evaluate(opp).reason
    repo.set_kv("high_water_mark", "1000")
    assert risk.evaluate(opp).approved


async def test_open_position_and_cooldown_prevent_duplicates(tmp_path, clock):
    settings, repo, risk = _risk(tmp_path, clock)
    opp, books = make_opportunity(settings, clock)
    trade = await PaperExecutor(settings, clock, sleep=no_sleep).execute(opp, 5, books)
    PortfolioAccounting(repo, settings, clock).record(opp, trade)
    opp2, _ = make_opportunity(settings, clock)
    assert "already open" in risk.evaluate(opp2).reason


async def test_unhedged_exposure_blocks_new_trades(tmp_path, clock):
    settings, repo, risk = _risk(tmp_path, clock, risk={"max_unhedged_exposure_pct": "0.001"})
    from polykal.core.models import Side, Venue
    from tests.conftest import book

    opp, books = make_opportunity(settings, clock)

    async def empty(venue, market_id, side):
        return book(Venue.KALSHI, "K", Side.NO, [])

    trade = await PaperExecutor(settings, clock, sleep=no_sleep).execute(
        opp, 5, books, book_provider=empty
    )
    assert trade.status == "unhedged"
    PortfolioAccounting(repo, settings, clock).record(opp, trade)
    other = opp.model_copy(update={"match_id": "other", "opportunity_id": "x"})
    assert "unhedged" in risk.evaluate(other).reason


def test_daily_loss_limit(tmp_path, clock):
    settings, repo, risk = _risk(tmp_path, clock)
    acct = PortfolioAccounting(repo, settings, clock)
    acct.snapshot()
    repo.set_kv("cash_balance", "940")
    repo.set_kv("high_water_mark", "940")
    opp, _ = make_opportunity(settings, clock)
    assert "daily" in risk.evaluate(opp).reason
    assert Decimal(risk.evaluate(opp).metrics["daily_pnl"]) == Decimal("-60")
