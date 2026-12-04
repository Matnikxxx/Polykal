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

        if self.get_kv("initial_capital") is None:
            capital = str(D(starting_capital))
            self.set_kv("initial_capital", capital)
            self.set_kv("cash_balance", capital)
            self.set_kv("high_water_mark", capital)
            self.set_kv("paper_stop", "0")

            self.db.execute(
                """
                INSERT INTO ledger
                (entry_type, reference_id, amount, balance_after, created_at, note)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    "initial_capital",
                    None,
                    capital,
                    capital,
                    _now(),
                    "Initial paper capital",
                ),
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

    def start_scan(self) -> int:
        with self.db.transaction() as connection:
            cursor = connection.execute(
                """
                INSERT INTO scans(started_at, status)
                VALUES (?, ?)
                """,
                (_now(), "running"),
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
                error = ?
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
                scan_id,
            ),
        )

    def upsert_market(self, market: NormalizedMarket) -> None:
        self.db.execute(
            """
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
            """,
            (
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
            ),
        )

    def save_match(self, decision: MatchDecision) -> None:
        self.db.execute(
            """
            INSERT INTO matches(
                match_id, kalshi_market_id, polymarket_market_id,
                status, confidence, method, reasons_json,
                evidence_json, created_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(match_id) DO UPDATE SET
                status = excluded.status,
                confidence = excluded.confidence,
                method = excluded.method,
                reasons_json = excluded.reasons_json,
                evidence_json = excluded.evidence_json,
                created_at = excluded.created_at
            """,
            (
                decision.match_id,
                decision.kalshi_market_id,
                decision.polymarket_market_id,
                decision.status.value,
                str(decision.confidence),
                decision.method,
                _json(decision.reasons),
                _json(decision.evidence),
                decision.created_at.isoformat(),
            ),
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
                qualified, status, reasons_json, payload_json, created_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
            WHERE status IN ('open', 'unhedged', 'partially_hedged')
            ORDER BY opened_at DESC
            """
        )
        return [dict(row) for row in rows]

    def active_exposure(self) -> Decimal:
        rows = self.db.query_all(
            """
            SELECT capital_at_risk
            FROM positions
            WHERE status IN ('open', 'unhedged', 'partially_hedged')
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
        }

        if table not in allowed:
            raise ValueError("Unsupported table")

        rows = self.db.query_all(
            f"SELECT * FROM {table} ORDER BY rowid DESC LIMIT ?",
            (int(limit),),
        )
        return [dict(row) for row in rows]