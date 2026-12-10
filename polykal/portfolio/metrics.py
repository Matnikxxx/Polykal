"""Performance metrics computed straight from the SQLite state."""
from __future__ import annotations

import sqlite3
from decimal import Decimal
from typing import Any

from ..core.money import D

ACTIVE = "('open', 'hedged', 'partially_hedged', 'unhedged')"


def _scalar(cx: sqlite3.Connection, sql: str, params: tuple = (), default: Any = 0) -> Any:
    try:
        row = cx.execute(sql, params).fetchone()
    except sqlite3.Error:
        return default
    return row[0] if row and row[0] is not None else default


def _rows(cx: sqlite3.Connection, sql: str, params: tuple = ()) -> list[tuple]:
    try:
        return list(cx.execute(sql, params).fetchall())
    except sqlite3.Error:
        return []


def _sum(cx: sqlite3.Connection, sql: str, params: tuple = ()) -> Decimal:
    return sum((D(row[0]) for row in _rows(cx, sql, params) if row[0] is not None), D(0))


def compute_metrics(cx: sqlite3.Connection) -> dict[str, Any]:
    """All account and performance figures, as Decimals and ints.

    Identity kept by the ledger: equity == initial + realized + unrealized.
    """
    initial = D(_scalar(cx, "SELECT value FROM system_kv WHERE key='initial_capital'", default="0"))
    cash = D(_scalar(cx, "SELECT value FROM system_kv WHERE key='cash_balance'", default="0"))

    invested = D(0)
    market_value = D(0)
    for cost, legacy, value, legs in _rows(
        cx,
        f"""
        SELECT cost_basis, capital_at_risk, market_value,
               (SELECT COUNT(*) FROM position_legs l WHERE l.position_id = p.position_id)
        FROM positions p WHERE status IN {ACTIVE}
        """,
    ):
        if legs:
            invested += D(cost)
            market_value += D(value)
        else:
            invested += D(legacy)
            market_value += D(legacy)

    realized = _sum(cx, "SELECT realized_pnl FROM positions")
    unrealized = market_value - invested
    equity = cash + market_value

    closed = _rows(cx, "SELECT realized_pnl FROM positions WHERE status = 'closed'")
    wins = sum(1 for (pnl,) in closed if D(pnl) > 0)
    closed_count = len(closed)

    equities = [D(e) for (e,) in _rows(cx, "SELECT equity FROM equity_snapshots ORDER BY id")]
    equities.append(equity)
    peak = initial if initial > 0 else (equities[0] if equities else D(0))
    max_dd = D(0)
    for value in equities:
        peak = max(peak, value)
        if peak > 0:
            max_dd = max(max_dd, (peak - value) / peak)

    trade_status = dict(_rows(cx, "SELECT status, COUNT(*) FROM trades GROUP BY status"))
    executed = sum(trade_status.values())

    platforms: dict[str, dict[str, Any]] = {}
    for venue, orders, contracts, fees, slip, notional in _rows(
        cx,
        """
        SELECT venue, COUNT(*), COALESCE(SUM(filled_qty), 0),
               GROUP_CONCAT(fees, '|'), GROUP_CONCAT(slippage, '|'),
               GROUP_CONCAT(CAST(filled_qty AS TEXT) || '*' || avg_price, '|')
        FROM orders GROUP BY venue
        """,
    ):
        def _total(blob: str | None) -> Decimal:
            return sum((D(x) for x in (blob or "").split("|") if x), D(0))

        volume = D(0)
        for item in (notional or "").split("|"):
            if "*" in item:
                q, p = item.split("*", 1)
                volume += D(q) * D(p)
        platforms[venue] = {
            "orders": orders,
            "contracts": int(contracts),
            "fees": _total(fees),
            "slippage": _total(slip),
            "volume": volume,
        }
    for venue, cost in _rows(
        cx,
        f"""
        SELECT l.venue, l.cost FROM position_legs l
        JOIN positions p ON p.position_id = l.position_id
        WHERE p.status IN {ACTIVE}
        """,
    ):
        entry = platforms.setdefault(
            venue, {"orders": 0, "contracts": 0, "fees": D(0), "slippage": D(0), "volume": D(0)}
        )
        entry["exposure"] = entry.get("exposure", D(0)) + D(cost)

    unhedged_exposure = D(0)
    for qa, qb, ca, cb in _rows(
        cx,
        f"""
        SELECT a.qty, b.qty, a.cost, b.cost
        FROM positions p
        JOIN position_legs a ON a.position_id = p.position_id AND a.leg = 'a'
        JOIN position_legs b ON b.position_id = p.position_id AND b.leg = 'b'
        WHERE p.status IN ('unhedged', 'partially_hedged')
        """,
    ):
        if qa > qb and qa:
            unhedged_exposure += D(ca) * D(qa - qb) / D(qa)
        elif qb > qa and qb:
            unhedged_exposure += D(cb) * D(qb - qa) / D(qb)

    fees_total = _sum(cx, "SELECT fees FROM orders")
    if not _scalar(cx, "SELECT COUNT(*) FROM orders"):
        fees_total = _sum(cx, "SELECT fees FROM trades")  # pre-orders history

    return {
        "initial_capital": initial,
        "cash": cash,
        "invested": invested,
        "market_value": market_value,
        "equity": equity,
        "realized_pnl": realized,
        "unrealized_pnl": unrealized,
        "total_pnl": equity - initial,
        "return_on_capital": (equity - initial) / initial if initial > 0 else D(0),
        "fees": fees_total,
        "slippage": _sum(cx, "SELECT slippage FROM orders"),
        "opportunities": int(_scalar(cx, "SELECT COUNT(*) FROM opportunities")),
        "executable_opportunities": int(
            _scalar(cx, "SELECT COUNT(*) FROM opportunities WHERE qualified = 1")
        ),
        "executed_trades": executed,
        "completed_arbitrages": int(trade_status.get("hedged", 0)),
        "partial_trades": int(trade_status.get("partially_hedged", 0)),
        "unhedged_trades": int(trade_status.get("unhedged", 0)),
        "failed_executions": int(trade_status.get("aborted", 0) + trade_status.get("rejected", 0)),
        "open_positions": int(_scalar(cx, f"SELECT COUNT(*) FROM positions WHERE status IN {ACTIVE}")),
        "unhedged_positions": int(
            _scalar(cx, "SELECT COUNT(*) FROM positions WHERE status IN ('unhedged', 'partially_hedged')")
        ),
        "unhedged_exposure": unhedged_exposure,
        "closed_positions": closed_count,
        "win_rate": D(wins) / D(closed_count) if closed_count else None,
        "avg_profit_per_trade": (
            sum((D(p) for (p,) in closed), D(0)) / D(closed_count) if closed_count else None
        ),
        "max_drawdown": max_dd,
        "recovery_actions": int(_scalar(cx, "SELECT COUNT(*) FROM recovery_actions")),
        "platforms": platforms,
        "ledger_consistent": abs(equity - (initial + realized + unrealized)) < D("0.000001"),
    }
