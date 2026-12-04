from __future__ import annotations

import csv
import html
import json
import os
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

DB_PATH = Path(os.getenv("POLYKAL_DB_PATH", "data/polykal.db"))
REPORT_DIR = Path("reports")


def rows(connection: sqlite3.Connection, sql: str, params: tuple = ()) -> list[dict[str, Any]]:
    connection.row_factory = sqlite3.Row
    return [dict(row) for row in connection.execute(sql, params).fetchall()]


def write_csv(path: Path, data: list[dict[str, Any]]) -> None:
    if not data:
        path.write_text("", encoding="utf-8")
        return
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(data[0].keys()))
        writer.writeheader()
        writer.writerows(data)


def table(title: str, data: list[dict[str, Any]]) -> str:
    if not data:
        return f"<h2>{html.escape(title)}</h2><p>No records.</p>"

    headers = list(data[0].keys())
    out = [f"<h2>{html.escape(title)}</h2>", "<table><thead><tr>"]
    out.extend(f"<th>{html.escape(str(header))}</th>" for header in headers)
    out.append("</tr></thead><tbody>")

    for row in data:
        out.append("<tr>")
        for header in headers:
            value = row.get(header, "")
            if isinstance(value, str) and len(value) > 220:
                value = value[:220] + "..."
            out.append(f"<td>{html.escape(str(value))}</td>")
        out.append("</tr>")

    out.append("</tbody></table>")
    return "".join(out)


def scalar(connection: sqlite3.Connection, sql: str, default: Any = 0) -> Any:
    row = connection.execute(sql).fetchone()
    if not row:
        return default
    return row[0]


def main() -> None:
    REPORT_DIR.mkdir(parents=True, exist_ok=True)

    if not DB_PATH.exists():
        (REPORT_DIR / "index.html").write_text(
            "<h1>PolyKal report</h1><p>No database was found.</p>",
            encoding="utf-8",
        )
        print("No database found. Empty report written.")
        return

    connection = sqlite3.connect(DB_PATH)
    connection.row_factory = sqlite3.Row

    try:
        scans = rows(
            connection,
            """
            SELECT id, started_at, finished_at, status, kalshi_count,
                   polymarket_count, approved_matches, opportunities, error
            FROM scans
            ORDER BY id DESC
            LIMIT 50
            """,
        )
        opportunities = rows(
            connection,
            """
            SELECT created_at, direction, label, qty, capital_required,
                   net_profit, net_edge_pct, qualified, status, reasons_json
            FROM opportunities
            ORDER BY created_at DESC
            LIMIT 250
            """,
        )
        trades = rows(
            connection,
            """
            SELECT created_at, trade_id, status, result, hedged_qty,
                   unhedged_qty, cash_out, fees, slippage, realized_pnl
            FROM trades
            ORDER BY created_at DESC
            LIMIT 250
            """,
        )
        positions = rows(
            connection,
            """
            SELECT position_id, match_id, direction, qty, status,
                   capital_at_risk, expected_payout, realized_pnl,
                   opened_at, closed_at
            FROM positions
            ORDER BY opened_at DESC
            LIMIT 250
            """,
        )
        risk = rows(
            connection,
            """
            SELECT created_at, opportunity_id, approved, reason, metrics_json
            FROM risk_decisions
            ORDER BY id DESC
            LIMIT 250
            """,
        )
        events = rows(
            connection,
            """
            SELECT created_at, level, component, message, details_json
            FROM system_events
            ORDER BY id DESC
            LIMIT 250
            """,
        )

        write_csv(REPORT_DIR / "scans.csv", scans)
        write_csv(REPORT_DIR / "opportunities.csv", opportunities)
        write_csv(REPORT_DIR / "trades.csv", trades)
        write_csv(REPORT_DIR / "positions.csv", positions)
        write_csv(REPORT_DIR / "risk_decisions.csv", risk)
        write_csv(REPORT_DIR / "system_events.csv", events)

        cash = scalar(
            connection,
            "SELECT value FROM system_kv WHERE key='cash_balance'",
            "0",
        )
        initial = scalar(
            connection,
            "SELECT value FROM system_kv WHERE key='initial_capital'",
            "0",
        )
        trade_count = scalar(connection, "SELECT COUNT(*) FROM trades", 0)
        open_positions = scalar(
            connection,
            """
            SELECT COUNT(*)
            FROM positions
            WHERE status IN ('open', 'unhedged', 'partially_hedged')
            """,
            0,
        )

        html_doc = f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>PolyKal Paper Session Report</title>
<style>
body {{
    background:#0b0f17;
    color:#e8ecf4;
    font-family:Inter,Arial,sans-serif;
    margin:0;
    padding:32px;
}}
.banner {{
    background:#401313;
    border:1px solid #ff6565;
    color:#fff;
    padding:14px 18px;
    border-radius:10px;
    font-weight:800;
    text-align:center;
    margin-bottom:22px;
}}
.card-grid {{
    display:grid;
    grid-template-columns:repeat(auto-fit,minmax(180px,1fr));
    gap:14px;
    margin:20px 0 28px;
}}
.card {{
    background:#121926;
    border:1px solid #263247;
    border-radius:12px;
    padding:16px;
}}
.card small {{
    color:#96a3b8;
}}
.card strong {{
    display:block;
    font-size:24px;
    margin-top:6px;
}}
table {{
    width:100%;
    border-collapse:collapse;
    margin:12px 0 28px;
    font-size:13px;
}}
th,td {{
    border:1px solid #263247;
    padding:8px;
    vertical-align:top;
}}
th {{
    background:#172033;
    text-align:left;
}}
tr:nth-child(even) {{
    background:#0f1624;
}}
h1,h2 {{
    color:#fff;
}}
p {{
    color:#bac5d8;
}}
</style>
</head>
<body>
<div class="banner">PAPER TRADING ONLY — NO REAL MONEY — NO LIVE ORDERS</div>
<h1>PolyKal Paper Session Report</h1>
<p>Generated at {html.escape(datetime.now(timezone.utc).isoformat())}. This report is static. It cannot place, cancel or modify orders.</p>
<div class="card-grid">
<div class="card"><small>Initial paper capital</small><strong>${html.escape(str(initial))}</strong></div>
<div class="card"><small>Current paper cash</small><strong>${html.escape(str(cash))}</strong></div>
<div class="card"><small>Paper trades</small><strong>{html.escape(str(trade_count))}</strong></div>
<div class="card"><small>Open positions</small><strong>{html.escape(str(open_positions))}</strong></div>
</div>
{table("Recent scans", scans)}
{table("Recent opportunities", opportunities)}
{table("Recent trades", trades)}
{table("Positions", positions)}
{table("Risk decisions", risk)}
{table("System events", events)}
</body>
</html>
"""
        (REPORT_DIR / "index.html").write_text(html_doc, encoding="utf-8")
        print(f"Report written to {REPORT_DIR / 'index.html'}")

    finally:
        connection.close()


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"Report export failed: {exc}", file=sys.stderr)
        sys.exit(1)