from __future__ import annotations

import json
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any

from ..core.models import (
    MatchDecision,
    NormalizedMarket,
    Opportunity,
    TradeResult,
)
from ..core.money import D
from .db import Database


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _json(value: Any) -> str:
    if hasattr(value, "model_dump"):
        value = value.model_dump(mode="json")

    return json.dumps(value, default=str, separators=(",", ":"))


class Repository:
    def __init__(
        self,
        db: Database,
        starting_capital: Decimal,
    ) -> None:
        self.db = db

        # Initialise the paper account once, atomically. An existing account
        # (restored from a previous session) is never reset.
        with self.db.transaction() as cx:
            exists = cx.execute(
                "SELECT 1 FROM system_kv WHERE key = 'initial_capital'"
            ).fetchone()
            if exists is None:
                capital = str(D(starting_capital))
                now = _now()
                cx.executemany(
                    """
                    INSERT OR REPLACE INTO system_kv(key, value, updated_at)
                    VALUES (?, ?, ?)
                    """,
                    [
                        ("initial_capital", capital, now),
                        ("cash_balance", capital, now),
                        ("high_water_mark", capital, now),
                        ("paper_stop", "0", now),
                    ],
                )
                cx.execute(
                    """
                    INSERT INTO ledger
                    (entry_type, reference_id, amount, balance_after, created_at, note)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    ("initial_capital", None, capital, capital, now,
                     "Initial paper capital"),
                )

    def get_kv(
        self,
        key: str,
        default: str | None = None,
    ) -> str | None:
        row = self.db.query_one(
            "SELECT value FROM system_kv WHERE key = ?",
            (key,),
        )
        return str(row["value"]) if row else default

    def set_kv(self, key: str, value: str) -> None:
        self.db.execute(
            """
            INSERT INTO system_kv(key, value, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET
                value = excluded.value,
                updated_at = excluded.updated_at
            """,
            (key, str(value), _now()),
        )

    def cash_balance(self) -> Decimal:
        return D(self.get_kv("cash_balance", "0"))

    def start_scan(self, session_id: str | None = None) -> int:
        with self.db.transaction() as connection:
            cursor = connection.execute(
                """
                INSERT INTO scans(started_at, status, session_id)
                VALUES (?, ?, ?)
                """,
                (_now(), "running", session_id),
            )
            return int(cursor.lastrowid)

    def finish_scan(
        self,
        scan_id: int,
        *,
        status: str,
        kalshi_count: int,
        polymarket_count: int,
        approved_matches: int,
        opportunities: int,
        error: str | None = None,
        discovery: dict[str, Any] | None = None,
        review_matches: int = 0,
        executed: int = 0,
        rejected: int = 0,
        complete: bool = False,
    ) -> None:
        self.db.execute(
            """
            UPDATE scans
            SET finished_at = ?,
                status = ?,
                kalshi_count = ?,
                polymarket_count = ?,
                approved_matches = ?,
                opportunities = ?,
                error = ?,
                discovery_json = ?,
                review_matches = ?,
                executed = ?,
                rejected = ?,
                complete = ?
            WHERE id = ?
            """,
            (
                _now(),
                status,
                kalshi_count,
                polymarket_count,
                approved_matches,
                opportunities,
                error,
                _json(discovery or {}),
                review_matches,
                executed,
                rejected,
                int(complete),
                scan_id,
            ),
        )

    _MARKET_SQL = """
        INSERT INTO markets(
            venue, market_id, event_id, title, status, category,
            close_time, resolution_source, fetched_at, raw_json
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(venue, market_id) DO UPDATE SET
            event_id = excluded.event_id,
            title = excluded.title,
            status = excluded.status,
            category = excluded.category,
            close_time = excluded.close_time,
            resolution_source = excluded.resolution_source,
            fetched_at = excluded.fetched_at,
            raw_json = excluded.raw_json
    """

    @staticmethod
    def _market_row(market: NormalizedMarket) -> tuple:
        return (
            market.venue.value,
            market.market_id,
            market.event_id,
            market.title,
            market.status.value,
            market.category,
            (
                market.effective_close.isoformat()
                if market.effective_close
                else None
            ),
            market.resolution_source,
            market.fetched_at.isoformat(),
            _json(market),
        )

    def upsert_market(self, market: NormalizedMarket) -> None:
        self.upsert_markets([market])

    def upsert_markets(self, markets: list[NormalizedMarket]) -> None:
        """One transaction for the whole batch (one fsync, not thousands)."""
        if not markets:
            return
        with self.db.transaction() as cx:
            cx.executemany(
                self._MARKET_SQL, [self._market_row(m) for m in markets]
            )

    _MATCH_SQL = """
        INSERT INTO matches(
            match_id, kalshi_market_id, polymarket_market_id,
            status, confidence, method, reasons_json,
            evidence_json, created_at, polarity
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(match_id) DO UPDATE SET
            status = excluded.status,
            polarity = excluded.polarity,
            confidence = excluded.confidence,
            method = excluded.method,
            reasons_json = excluded.reasons_json,
            evidence_json = excluded.evidence_json,
            created_at = excluded.created_at
    """

    def save_match(self, decision: MatchDecision) -> None:
        self.save_matches([decision])

    def save_matches(self, decisions: list[MatchDecision]) -> None:
        if not decisions:
            return
        with self.db.transaction() as cx:
            cx.executemany(
                self._MATCH_SQL,
                [
                    (
                        d.match_id,
                        d.kalshi_market_id,
                        d.polymarket_market_id,
                        d.status.value,
                        str(d.confidence),
                        d.method,
                        _json(d.reasons),
                        _json(d.evidence),
                        d.created_at.isoformat(),
                        d.polarity,
                    )
                    for d in decisions
                ],
            )

    def save_opportunity(
        self,
        opportunity: Opportunity,
        scan_id: int | None = None,
    ) -> None:
        self.db.execute(
            """
            INSERT OR IGNORE INTO opportunities(
                opportunity_id, scan_id, match_id, direction, label,
                qty, capital_required, net_profit, net_edge_pct,
                qualified, status, reasons_json, payload_json, created_at,
                fees_total, slippage_cost, available_liquidity, max_spread
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                opportunity.opportunity_id,
                scan_id,
                opportunity.match_id,
                opportunity.direction,
                opportunity.label,
                opportunity.qty,
                str(opportunity.capital_required),
                str(opportunity.net_profit),
                str(opportunity.net_edge_pct),
                int(opportunity.qualified),
                opportunity.status.value,
                _json(opportunity.reasons),
                _json(opportunity),
                opportunity.created_at.isoformat(),
                str(opportunity.fees_total),
                str(opportunity.slippage_cost),
                opportunity.available_liquidity,
                (
                    str(opportunity.max_spread)
                    if opportunity.max_spread is not None
                    else None
                ),
            ),
        )

    def save_trade(self, trade: TradeResult) -> None:
        self.db.execute(
            """
            INSERT OR IGNORE INTO trades(
                trade_id, opportunity_id, match_id, status, result,
                hedged_qty, unhedged_qty, cash_out, fees, slippage,
                realized_pnl, payload_json, created_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                trade.trade_id,
                trade.opportunity_id,
                trade.match_id,
                trade.status,
                trade.result,
                trade.hedged_qty,
                trade.unhedged_qty,
                str(trade.cash_out),
                str(trade.fees),
                str(trade.slippage),
                str(trade.realized_pnl),
                _json(trade),
                trade.created_at.isoformat(),
            ),
        )

    def open_position(
        self,
        position_id: str,
        opportunity: Opportunity,
        qty: int,
        capital_at_risk: Decimal,
        payload: dict[str, Any],
    ) -> None:
        self.db.execute(
            """
            INSERT OR IGNORE INTO positions(
                position_id, match_id, direction, qty, status,
                capital_at_risk, expected_payout, opened_at,
                payload_json
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                position_id,
                opportunity.match_id,
                opportunity.direction,
                qty,
                "open",
                str(capital_at_risk),
                str(
                    self._scaled_payout(
                        opportunity.expected_payout,
                        opportunity.qty,
                        qty,
                    )
                ),
                _now(),
                _json(payload),
            ),
        )

    @staticmethod
    def _scaled_payout(
        payout: Decimal,
        original_qty: int,
        new_qty: int,
    ) -> Decimal:
        if original_qty <= 0:
            return D(0)
        return payout * D(new_qty) / D(original_qty)

    def active_positions(self) -> list[dict[str, Any]]:
        rows = self.db.query_all(
            """
            SELECT *
            FROM positions
            WHERE status IN ('open', 'hedged', 'unhedged', 'partially_hedged')
            ORDER BY opened_at DESC
            """
        )
        return [dict(row) for row in rows]

    def active_exposure(self) -> Decimal:
        rows = self.db.query_all(
            """
            SELECT capital_at_risk
            FROM positions
            WHERE status IN ('open', 'hedged', 'unhedged', 'partially_hedged')
            """
        )
        return sum((D(row["capital_at_risk"]) for row in rows), D(0))

    def duplicate_recent(
        self,
        match_id: str,
        direction: str,
        since_iso: str,
    ) -> bool:
        row = self.db.query_one(
            """
            SELECT 1
            FROM positions
            WHERE match_id = ?
              AND direction = ?
              AND opened_at >= ?
            LIMIT 1
            """,
            (match_id, direction, since_iso),
        )
        return row is not None

    def risk_decision(
        self,
        opportunity_id: str,
        approved: bool,
        reason: str,
        metrics: dict[str, Any],
    ) -> None:
        self.db.execute(
            """
            INSERT INTO risk_decisions(
                opportunity_id, approved, reason, metrics_json, created_at
            )
            VALUES (?, ?, ?, ?, ?)
            """,
            (
                opportunity_id,
                int(approved),
                reason,
                _json(metrics),
                _now(),
            ),
        )

    def system_event(
        self,
        level: str,
        component: str,
        message: str,
        details: dict[str, Any] | None = None,
    ) -> None:
        self.db.execute(
            """
            INSERT INTO system_events(
                level, component, message, details_json, created_at
            )
            VALUES (?, ?, ?, ?, ?)
            """,
            (
                level,
                component,
                message,
                _json(details or {}),
                _now(),
            ),
        )

    def recent_rows(
        self,
        table: str,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        allowed = {
            "scans",
            "markets",
            "matches",
            "opportunities",
            "trades",
            "positions",
            "risk_decisions",
            "system_events",
            "ledger",
            "orders",
            "fills",
            "position_legs",
            "recovery_actions",
            "sessions",
            "equity_snapshots",
        }

        if table not in allowed:
            raise ValueError("Unsupported table")

        rows = self.db.query_all(
            f"SELECT * FROM {table} ORDER BY rowid DESC LIMIT ?",
            (int(limit),),
        )
        return [dict(row) for row in rows]
    # ----- positions, legs, sessions ------------------------------------

    ACTIVE_STATUSES = ("open", "hedged", "partially_hedged", "unhedged")

    def one_sided_since(self, since_iso: str) -> int:
        """Trades since then where one leg filled and the other did not at entry
        (recovery had to act). 'No exposure' aborts and rejections do not count."""
        rows = self.db.query_all(
            "SELECT payload_json FROM trades WHERE created_at >= ?", (since_iso,)
        )
        count = 0
        for (payload,) in rows:
            filled = (json.loads(payload).get("audit") or {}).get("entry_filled") or {}
            if len(set(filled.values())) > 1:
                count += 1
        return count

    def has_active_position(self, match_id: str) -> bool:
        row = self.db.query_one(
            """
            SELECT 1 FROM positions
            WHERE match_id = ?
              AND status IN ('open', 'hedged', 'partially_hedged', 'unhedged')
            LIMIT 1
            """,
            (match_id,),
        )
        return row is not None

    def position_legs(self, position_id: str) -> list[dict[str, Any]]:
        rows = self.db.query_all(
            "SELECT * FROM position_legs WHERE position_id = ? ORDER BY leg",
            (position_id,),
        )
        return [dict(row) for row in rows]

    def active_legs(self) -> list[dict[str, Any]]:
        rows = self.db.query_all(
            """
            SELECT l.*, p.status AS position_status
            FROM position_legs l
            JOIN positions p ON p.position_id = l.position_id
            WHERE p.status IN ('open', 'hedged', 'partially_hedged', 'unhedged')
            """
        )
        return [dict(row) for row in rows]

    def start_session(
        self,
        session_id: str,
        run_id: str | None,
        planned_minutes: float,
        scan_interval_seconds: float,
        start_equity: Decimal,
        config: dict[str, Any],
    ) -> int:
        """Record a new session; returns how many stale sessions were closed."""
        with self.db.transaction() as cx:
            stale = cx.execute(
                """
                UPDATE sessions
                SET status = 'interrupted',
                    ended_at = COALESCE(ended_at, ?),
                    end_reason = COALESCE(end_reason,
                        'Runner stopped before the session closed')
                WHERE status = 'running' AND session_id != ?
                """,
                (_now(), session_id),
            ).rowcount
            cx.execute(
                """
                INSERT OR REPLACE INTO sessions(
                    session_id, run_id, started_at, status, planned_minutes,
                    scan_interval_seconds, start_equity, config_json
                )
                VALUES (?, ?, ?, 'running', ?, ?, ?, ?)
                """,
                (
                    session_id,
                    run_id,
                    _now(),
                    planned_minutes,
                    scan_interval_seconds,
                    str(start_equity),
                    _json(config),
                ),
            )
            return int(stale or 0)

    def finish_session(
        self,
        session_id: str,
        status: str,
        end_reason: str,
        end_equity: Decimal,
    ) -> None:
        with self.db.transaction() as cx:
            scans = cx.execute(
                "SELECT COUNT(*) FROM scans WHERE session_id = ?",
                (session_id,),
            ).fetchone()[0]
            trades = cx.execute(
                "SELECT COUNT(*) FROM trades WHERE session_id = ?",
                (session_id,),
            ).fetchone()[0]
            cx.execute(
                """
                UPDATE sessions
                SET ended_at = ?, status = ?, end_reason = ?,
                    end_equity = ?, scans = ?, trades = ?
                WHERE session_id = ?
                """,
                (
                    _now(),
                    status,
                    end_reason,
                    str(end_equity),
                    scans,
                    trades,
                    session_id,
                ),
            )
