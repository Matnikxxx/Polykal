"""Paper account ledger: every cash movement goes through one transaction."""
from __future__ import annotations

import logging
import sqlite3
from datetime import timedelta
from decimal import Decimal
from typing import Any, Iterable

from ..core.clock import Clock, SystemClock, parse_ts
from ..core.logging_setup import log_event
from ..core.models import Opportunity, OrderResult, Side, TradeResult, Venue
from ..core.money import D
from ..database.repository import Repository, _json
from ..execution.paper import LegState, PositionState

log = logging.getLogger(__name__)

ACTIVE_SQL = "('open', 'hedged', 'partially_hedged', 'unhedged')"


def _kv(cx: sqlite3.Connection, key: str, default: str = "0") -> str:
    row = cx.execute("SELECT value FROM system_kv WHERE key = ?", (key,)).fetchone()
    return str(row[0]) if row else default


def _set_kv(cx: sqlite3.Connection, key: str, value: Any, now: str) -> None:
    cx.execute(
        """
        INSERT INTO system_kv(key, value, updated_at) VALUES (?, ?, ?)
        ON CONFLICT(key) DO UPDATE SET value = excluded.value,
            updated_at = excluded.updated_at
        """,
        (key, str(value), now),
    )


class PortfolioAccounting:
    def __init__(
        self,
        repository: Repository,
        settings=None,
        clock: Clock | None = None,
    ) -> None:
        self.repository = repository
        self.settings = settings
        self.clock = clock or SystemClock()
        # (venue, market_id, side) of active legs: mark() runs for every book in
        # every scan and must not open a DB transaction for books nobody holds.
        # A superset is fine (closed legs just cost one query); reset on new legs.
        self._open_legs: set[tuple[str, str, str]] | None = None

    def holds(self, venue: Venue, market_id: str) -> bool:
        """An active position has a leg on this market (either side)."""
        if self._open_legs is None:
            self._load_open_legs()
        return any(v == venue.value and m == market_id for v, m, _ in self._open_legs)

    def reset_mark_cache(self) -> None:
        self._open_legs = None

    @property
    def payout(self) -> Decimal:
        if self.settings is None:
            return D(1)
        return self.settings.arbitrage.settlement_payout

    # ----- low-level writers (inside a transaction) ---------------------

    def _cash_move(
        self,
        cx: sqlite3.Connection,
        amount: Decimal,
        entry_type: str,
        reference: str,
        note: str,
        now: str,
    ) -> Decimal:
        balance = D(_kv(cx, "cash_balance")) + amount
        _set_kv(cx, "cash_balance", balance, now)
        cx.execute(
            """
            INSERT INTO ledger(entry_type, reference_id, amount, balance_after,
                               created_at, note)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (entry_type, reference, str(amount), str(balance), now, note),
        )
        return balance

    def _write_order(
        self,
        cx: sqlite3.Connection,
        order: OrderResult,
        trade_id: str | None,
        position_id: str | None,
        now: str,
    ) -> None:
        created = (order.created_at.isoformat() if order.created_at else now)
        cx.execute(
            """
            INSERT OR IGNORE INTO orders(
                order_id, trade_id, position_id, venue, market_id, side, leg,
                action, purpose, intent_qty, filled_qty, limit_price, avg_price,
                fees, slippage, status, reason, latency_ms, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                order.order_id, trade_id, position_id, order.venue.value,
                order.market_id, order.side.value, order.leg, order.action,
                order.purpose, order.intent_qty, order.filled_qty,
                str(order.limit_price) if order.limit_price is not None else None,
                str(order.avg_price), str(order.fees), str(order.slippage),
                order.status, order.reason, order.latency_ms, created,
            ),
        )
        for fill in order.fills:
            cx.execute(
                """
                INSERT INTO fills(order_id, venue, market_id, side, price, qty,
                                  fee, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    order.order_id, fill.venue.value, fill.market_id,
                    fill.side.value, str(fill.price), fill.qty, str(fill.fee),
                    fill.at.isoformat(),
                ),
            )
        if order.filled_qty > 0:
            notional = order.avg_price * D(order.filled_qty)
            if order.action == "buy":
                amount, kind = -(notional + order.fees), "paper_buy"
            else:
                amount, kind = notional - order.fees, "paper_sell"
            self._cash_move(
                cx, amount, kind, order.order_id,
                f"{order.purpose} {order.action} {order.filled_qty} "
                f"{order.side.value} {order.venue.value} @ {order.avg_price:.4f}; "
                "simulated, no real money moved",
                now,
            )

    def _write_recovery(
        self,
        cx: sqlite3.Connection,
        position_id: str,
        trade_id: str | None,
        steps: Iterable[dict[str, Any]],
        now: str,
    ) -> None:
        for step in steps:
            cx.execute(
                """
                INSERT INTO recovery_actions(
                    position_id, trade_id, attempt, action, outcome, qty,
                    filled_qty, realized_pnl, reason, details_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    position_id, trade_id, step["attempt"], step["action"],
                    step["outcome"], step["qty"], step["filled_qty"],
                    step["realized_pnl"], step["reason"],
                    _json(step.get("details", {})), now,
                ),
            )

    def _write_position(
        self,
        cx: sqlite3.Connection,
        state: PositionState,
        now: str,
        recovery_status: str | None = None,
    ) -> None:
        cost = state.a.cost + state.b.cost
        fees = state.a.fees + state.b.fees
        status = state.status
        cx.execute(
            """
            UPDATE positions
            SET qty = ?, status = ?, capital_at_risk = ?, cost_basis = ?,
                hedged_qty = ?, unhedged_qty = ?, fees = ?, realized_pnl = ?,
                expected_payout = ?, recovery_status = ?, updated_at = ?,
                closed_at = CASE WHEN ? = 'closed' THEN ? ELSE closed_at END
            WHERE position_id = ?
            """,
            (
                max(state.a.qty, state.b.qty), status, str(cost), str(cost),
                state.hedged_qty, state.unhedged_qty, str(fees),
                str(state.realized), str(D(state.hedged_qty) * self.payout),
                recovery_status, now, status, now, state.position_id,
            ),
        )
        self._open_legs = None
        for leg in (state.a, state.b):
            cx.execute(
                """
                INSERT INTO position_legs(position_id, leg, venue, market_id,
                    token, side, qty, cost, fees, close_time, title)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(position_id, leg) DO UPDATE SET
                    qty = excluded.qty, cost = excluded.cost, fees = excluded.fees
                """,
                (
                    state.position_id, leg.leg, leg.venue.value, leg.market_id,
                    leg.token, leg.side.value, leg.qty, str(leg.cost),
                    str(leg.fees),
                    leg.close_time.isoformat() if leg.close_time else None,
                    leg.title,
                ),
            )
        self._refresh_value(cx, state.position_id)

    # ----- public API ---------------------------------------------------

    def record(
        self,
        opportunity: Opportunity,
        trade: TradeResult,
        session_id: str | None = None,
    ) -> str | None:
        """Persist a paper trade atomically. Returns the position id."""
        now = self.clock.now().isoformat()
        key = trade.idempotency_key or trade.trade_id
        position_id = f"position-{trade.trade_id}"

        with self.repository.db.transaction() as cx:
            duplicate = cx.execute(
                "SELECT 1 FROM trades WHERE trade_id = ? OR idempotency_key = ?",
                (trade.trade_id, key),
            ).fetchone()
            if duplicate:
                log.warning("Duplicate trade %s ignored", trade.trade_id)
                return None

            filled_any = any(o.filled_qty > 0 for o in trade.legs)
            pos_ref = position_id if filled_any else None
            trade.position_id = pos_ref

            cx.execute(
                """
                INSERT INTO trades(
                    trade_id, opportunity_id, match_id, status, result,
                    hedged_qty, unhedged_qty, cash_out, fees, slippage,
                    realized_pnl, payload_json, created_at, idempotency_key,
                    position_id, session_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    trade.trade_id, trade.opportunity_id, trade.match_id,
                    trade.status, trade.result, trade.hedged_qty,
                    trade.unhedged_qty, str(trade.cash_out), str(trade.fees),
                    str(trade.slippage), str(trade.realized_pnl), _json(trade),
                    trade.created_at.isoformat(), key, pos_ref, session_id,
                ),
            )

            if pos_ref:
                timeout = (
                    self.settings.risk.recovery_timeout_seconds
                    if self.settings else 300
                )
                deadline = (
                    (self.clock.now() + timedelta(seconds=timeout)).isoformat()
                    if trade.unhedged_qty > 0 else None
                )
                cx.execute(
                    """
                    INSERT INTO positions(
                        position_id, match_id, direction, qty, status,
                        capital_at_risk, expected_payout, opened_at,
                        payload_json, trade_id, polarity, recovery_deadline
                    ) VALUES (?, ?, ?, 0, 'open', '0', '0', ?, ?, ?, ?, ?)
                    """,
                    (
                        position_id, opportunity.match_id, opportunity.direction,
                        now,
                        _json({
                            "trade_id": trade.trade_id,
                            "label": opportunity.label,
                            "paper_only": True,
                        }),
                        trade.trade_id, opportunity.polarity, deadline,
                    ),
                )

            for order in trade.legs:
                self._write_order(cx, order, trade.trade_id, pos_ref, now)

            if pos_ref:
                state = self._replay(opportunity, trade.legs)
                state.position_id = position_id
                recovery_status = (
                    "pending" if state.unhedged_qty > 0
                    else ("resolved" if trade.recovery else None)
                )
                self._write_position(cx, state, now, recovery_status)
                self._write_recovery(cx, position_id, trade.trade_id, trade.recovery, now)

            self._update_high_water(cx, now)

        log_event(
            log, logging.INFO,
            f"Recorded paper trade {trade.trade_id} ({trade.status})",
            component="portfolio",
            trade_id=trade.trade_id,
            position_id=pos_ref,
            cash_out=str(trade.cash_out),
        )
        return pos_ref

    @staticmethod
    def _replay(opportunity: Opportunity, orders: list[OrderResult]) -> PositionState:
        from ..execution.paper import leg_state_from_quote

        state = PositionState(
            a=leg_state_from_quote("a", opportunity.leg_a),
            b=leg_state_from_quote("b", opportunity.leg_b),
        )
        for order in orders:
            state.leg(order.leg or "a").apply(order)
        return state

    def load_state(self, position_id: str) -> PositionState | None:
        legs = {row["leg"]: row for row in self.repository.position_legs(position_id)}
        if set(legs) != {"a", "b"}:
            return None
        position = self.repository.db.query_one(
            "SELECT realized_pnl FROM positions WHERE position_id = ?",
            (position_id,),
        )

        def _leg(row: dict) -> LegState:
            return LegState(
                leg=row["leg"],
                venue=Venue(row["venue"]),
                market_id=row["market_id"],
                side=Side(row["side"]),
                token=row["token"],
                qty=int(row["qty"]),
                cost=D(row["cost"]),
                fees=D(row["fees"]),
                close_time=parse_ts(row["close_time"]),
                title=row["title"],
            )

        state = PositionState(a=_leg(legs["a"]), b=_leg(legs["b"]), position_id=position_id)
        # Carry prior realized PnL so the position total stays cumulative.
        state.a.realized = D(position["realized_pnl"]) if position else D(0)
        return state

    def apply_recovery(
        self,
        state: PositionState,
        steps: list,
    ) -> None:
        """Persist recovery orders and the updated position atomically."""
        now = self.clock.now().isoformat()
        with self.repository.db.transaction() as cx:
            for step in steps:
                if step.order is not None:
                    self._write_order(cx, step.order, None, state.position_id, now)
            self._write_recovery(
                cx, state.position_id, None, [s.as_dict() for s in steps], now
            )
            if state.unhedged_qty == 0:
                status = "resolved"
            elif any(s.outcome == "waiting" for s in steps):
                status = "waiting"
            elif steps and all(s.outcome == "skipped" for s in steps):
                status = "stuck"
            else:
                status = "pending"
            self._write_position(cx, state, now, status)
            self._update_high_water(cx, now)

    def settle(
        self,
        position_id: str,
        results: dict[str, str],
    ) -> Decimal:
        """Close a position with venue results {'a': 'YES'|'NO'|'0.61', 'b': ...}."""
        state = self.load_state(position_id)
        if state is None:
            raise ValueError(f"Position {position_id} has no legs")
        now = self.clock.now().isoformat()
        total = D(0)
        with self.repository.db.transaction() as cx:
            for leg in (state.a, state.b):
                if leg.qty <= 0:
                    continue
                outcome = results[leg.leg]
                yes_share = {"YES": D(1), "NO": D(0)}.get(outcome)
                if yes_share is None:
                    yes_share = D(outcome)  # fair-price settlement, e.g. '0.61'
                share = yes_share if leg.side.value == "YES" else D(1) - yes_share
                payout = D(leg.qty) * self.payout * share
                pnl = payout - leg.cost
                total += pnl
                if payout > 0:
                    self._cash_move(
                        cx, payout, "settlement", position_id,
                        f"Leg {leg.leg} {leg.side.value} settled "
                        f"{results[leg.leg]} on {leg.venue.value}",
                        now,
                    )
                leg.realized += pnl
                leg.cost = D(0)
                leg.qty = 0
            self._write_position(cx, state, now, None)
            cx.execute(
                "UPDATE positions SET market_value = '0' WHERE position_id = ?",
                (position_id,),
            )
            self._update_high_water(cx, now)
        log_event(
            log, logging.INFO,
            f"Position {position_id} settled: pnl={total}",
            component="portfolio",
            position_id=position_id,
            results=results,
        )
        return total

    def _load_open_legs(self) -> None:
        with self.repository.db.transaction() as cx:
            self._open_legs = {
                tuple(row) for row in cx.execute(
                    f"""
                    SELECT l.venue, l.market_id, l.side FROM position_legs l
                    JOIN positions p ON p.position_id = l.position_id
                    WHERE p.status IN {ACTIVE_SQL}
                    """
                ).fetchall()
            }

    def mark(self, venue: Venue, market_id: str, side: Side, bid: Decimal | None) -> None:
        """Store the latest liquidation price for open legs on this book."""
        if bid is None:
            return
        if self._open_legs is None:
            self._load_open_legs()
        if (venue.value, market_id, side.value) not in self._open_legs:
            return
        now = self.clock.now().isoformat()
        with self.repository.db.transaction() as cx:
            rows = cx.execute(
                f"""
                SELECT l.position_id FROM position_legs l
                JOIN positions p ON p.position_id = l.position_id
                WHERE l.venue = ? AND l.market_id = ? AND l.side = ?
                  AND p.status IN {ACTIVE_SQL}
                """,
                (venue.value, market_id, side.value),
            ).fetchall()
            if not rows:
                return
            cx.execute(
                """
                UPDATE position_legs SET mark_price = ?, marked_at = ?
                WHERE venue = ? AND market_id = ? AND side = ?
                """,
                (str(bid), now, venue.value, market_id, side.value),
            )
            for row in rows:
                self._refresh_value(cx, row[0])

    def _refresh_value(self, cx: sqlite3.Connection, position_id: str) -> None:
        cx.row_factory = sqlite3.Row
        legs = {
            row["leg"]: dict(row)
            for row in cx.execute(
                "SELECT * FROM position_legs WHERE position_id = ?", (position_id,)
            ).fetchall()
        }
        if set(legs) != {"a", "b"}:
            return
        qa, qb = int(legs["a"]["qty"]), int(legs["b"]["qty"])
        hedged = min(qa, qb)
        value = D(hedged) * self.payout
        for leg in (legs["a"], legs["b"]):
            excess = int(leg["qty"]) - hedged
            if excess > 0:
                if leg["mark_price"] is not None:
                    price = D(leg["mark_price"])
                else:
                    price = D(leg["cost"]) / D(leg["qty"])
                value += D(excess) * price
        cx.execute(
            "UPDATE positions SET market_value = ? WHERE position_id = ?",
            (str(value), position_id),
        )

    # ----- valuation ----------------------------------------------------

    def valuation(self, cx: sqlite3.Connection | None = None) -> dict[str, Decimal]:
        def _q(sql: str) -> list:
            if cx is not None:
                return cx.execute(sql).fetchall()
            return self.repository.db.query_all(sql)

        cash = D(
            (_q("SELECT value FROM system_kv WHERE key = 'cash_balance'") or [["0"]])[0][0]
        )
        initial = D(
            (_q("SELECT value FROM system_kv WHERE key = 'initial_capital'") or [["0"]])[0][0]
        )
        invested = D(0)
        market_value = D(0)
        for row in _q(
            f"""
            SELECT cost_basis, capital_at_risk, market_value,
                   (SELECT COUNT(*) FROM position_legs l
                    WHERE l.position_id = p.position_id) AS legs
            FROM positions p WHERE status IN {ACTIVE_SQL}
            """
        ):
            if row[3]:
                invested += D(row[0])
                market_value += D(row[2])
            else:  # legacy position without leg records
                invested += D(row[1])
                market_value += D(row[1])
        realized = sum(
            (D(row[0]) for row in _q("SELECT realized_pnl FROM positions")), D(0)
        )
        equity = cash + market_value
        return {
            "initial": initial,
            "cash": cash,
            "invested": invested,
            "market_value": market_value,
            "equity": equity,
            "realized": realized,
            "unrealized": market_value - invested,
        }

    def _update_high_water(self, cx: sqlite3.Connection, now: str) -> None:
        cx.row_factory = sqlite3.Row
        equity = self.valuation(cx)["equity"]
        high = D(_kv(cx, "high_water_mark", str(equity)))
        if equity > high:
            _set_kv(cx, "high_water_mark", equity, now)

    def snapshot(self, session_id: str | None = None) -> dict[str, Decimal]:
        now = self.clock.now().isoformat()
        with self.repository.db.transaction() as cx:
            cx.row_factory = sqlite3.Row
            value = self.valuation(cx)
            self._update_high_water(cx, now)
            high = D(_kv(cx, "high_water_mark", str(value["equity"])))
            drawdown = (high - value["equity"]) / high if high > 0 else D(0)
            cx.execute(
                """
                INSERT INTO equity_snapshots(created_at, session_id, cash, invested,
                    market_value, equity, realized_pnl, unrealized_pnl, drawdown)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    now, session_id, str(value["cash"]), str(value["invested"]),
                    str(value["market_value"]), str(value["equity"]),
                    str(value["realized"]), str(value["unrealized"]), str(drawdown),
                ),
            )
        value["drawdown"] = drawdown
        log_event(
            log, logging.INFO,
            f"PnL update: equity={value['equity']:.2f} cash={value['cash']:.2f} "
            f"realized={value['realized']:.2f} unrealized={value['unrealized']:.2f}",
            component="portfolio",
            **{k: str(v) for k, v in value.items()},
        )
        return value
