from __future__ import annotations

import csv
import html
import os
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

DB_PATH = Path(os.getenv("POLYKAL_DB_PATH", "data/polykal.db"))
REPORT_DIR = Path("reports")
RUN_ID = os.getenv("POLYKAL_RUN_ID", "local")
RUN_NUMBER = os.getenv("POLYKAL_RUN_NUMBER", "0")
REPO = os.getenv("POLYKAL_REPO", "")


def rows(cx: sqlite3.Connection, sql: str) -> list[dict[str, Any]]:
    cx.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in cx.execute(sql).fetchall()]
    except sqlite3.Error:
        return []


def scalar(cx: sqlite3.Connection, sql: str, default: Any = 0) -> Any:
    try:
        row = cx.execute(sql).fetchone()
        return row[0] if row and row[0] is not None else default
    except sqlite3.Error:
        return default


def write_csv(path: Path, data: list[dict[str, Any]]) -> None:
    if not data:
        path.write_text("", encoding="utf-8")
        return
    with path.open("w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=list(data[0].keys()))
        w.writeheader()
        w.writerows(data)


def table(data: list[dict[str, Any]], empty: str) -> str:
    if not data:
        return f'<p class="empty">{html.escape(empty)}</p>'
    headers = list(data[0].keys())
    out = ['<div class="scroll"><table><thead><tr>']
    out += [f"<th>{html.escape(str(h))}</th>" for h in headers]
    out.append("</tr></thead><tbody>")
    for row in data:
        out.append("<tr>")
        for h in headers:
            v = row.get(h, "")
            if isinstance(v, str) and len(v) > 160:
                v = v[:160] + "..."
            out.append(f"<td>{html.escape(str(v))}</td>")
        out.append("</tr>")
    out.append("</tbody></table></div>")
    return "".join(out)


def main() -> None:
    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    generated = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")

    if not DB_PATH.exists():
        (REPORT_DIR / "index.html").write_text(
            "<h1>PolyKal</h1><p>No database found for this session.</p>",
            encoding="utf-8",
        )
        print("No database found; placeholder dashboard written.")
        return

    cx = sqlite3.connect(DB_PATH)
    try:
        scans = rows(cx, """
            SELECT id, started_at, finished_at, status, kalshi_count,
                   polymarket_count, approved_matches, opportunities, error
            FROM scans ORDER BY id DESC LIMIT 50""")
        opps = rows(cx, """
            SELECT created_at, direction, label, qty, capital_required,
                   net_profit, net_edge_pct, qualified, status
            FROM opportunities ORDER BY created_at DESC LIMIT 200""")
        trades = rows(cx, """
            SELECT created_at, trade_id, status, result, hedged_qty,
                   unhedged_qty, cash_out, fees, slippage, realized_pnl
            FROM trades ORDER BY created_at DESC LIMIT 200""")
        positions = rows(cx, """
            SELECT position_id, direction, qty, status, capital_at_risk,
                   expected_payout, realized_pnl, opened_at, closed_at
            FROM positions ORDER BY opened_at DESC LIMIT 200""")
        risk = rows(cx, """
            SELECT created_at, opportunity_id, approved, reason
            FROM risk_decisions ORDER BY id DESC LIMIT 200""")
        events = rows(cx, """
            SELECT created_at, level, component, message
            FROM system_events ORDER BY id DESC LIMIT 200""")

        for name, data in (
            ("scans", scans), ("opportunities", opps), ("trades", trades),
            ("positions", positions), ("risk_decisions", risk),
            ("system_events", events),
        ):
            write_csv(REPORT_DIR / f"{name}.csv", data)

        cash = scalar(cx, "SELECT value FROM system_kv WHERE key='cash_balance'", "0")
        initial = scalar(cx, "SELECT value FROM system_kv WHERE key='initial_capital'", "0")
        realized = scalar(cx, "SELECT COALESCE(SUM(realized_pnl),0) FROM positions", 0)
        fees = scalar(cx, "SELECT COALESCE(SUM(fees),0) FROM trades", 0)
        open_pos = scalar(cx, """
            SELECT COUNT(*) FROM positions
            WHERE status IN ('open','unhedged','partially_hedged')""", 0)
        closed_pos = scalar(cx, "SELECT COUNT(*) FROM positions WHERE status='closed'", 0)
        wins = scalar(cx, "SELECT COUNT(*) FROM positions WHERE realized_pnl > 0", 0)
        exposure = scalar(cx, """
            SELECT COALESCE(SUM(capital_at_risk),0) FROM positions
            WHERE status IN ('open','unhedged','partially_hedged')""", 0)

        last = scans[0] if scans else {}
        win_rate = f"{(wins / closed_pos * 100):.0f}%" if closed_pos else "n/a"
        equity = f"{float(cash) + float(exposure):.2f}"
        run_link = (
            f'<a href="https://github.com/{REPO}/actions/runs/{RUN_ID}">'
            f"run #{html.escape(RUN_NUMBER)}</a>" if REPO else f"run {html.escape(RUN_ID)}"
        )

        cards = [
            ("Paper cash", f"${html.escape(str(cash))}"),
            ("Total equity", f"${html.escape(equity)}"),
            ("Realized PnL", f"${float(realized):.2f}"),
            ("Open exposure", f"${float(exposure):.2f}"),
            ("Open positions", str(open_pos)),
            ("Closed positions", str(closed_pos)),
            ("Win rate", win_rate),
            ("Fees paid", f"${float(fees):.2f}"),
        ]
        card_html = "".join(
            f'<div class="card"><small>{html.escape(t)}</small>'
            f"<strong>{v}</strong></div>" for t, v in cards
        )

        health = [
            ("Last scan status", str(last.get("status", "none"))),
            ("Last scan finished", str(last.get("finished_at", "never"))),
            ("Kalshi markets", str(last.get("kalshi_count", 0))),
            ("Polymarket markets", str(last.get("polymarket_count", 0))),
            ("Approved matches", str(last.get("approved_matches", 0))),
            ("Scan error", str(last.get("error") or "none")),
        ]
        health_html = "".join(
            f'<div class="card"><small>{html.escape(t)}</small>'
            f'<strong class="sm">{html.escape(v)}</strong></div>' for t, v in health
        )

        doc = f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>PolyKal Paper Dashboard</title>
<link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;600;800&display=swap" rel="stylesheet">
<style>
*{{box-sizing:border-box}}
body{{background:#0b0f17;color:#e8ecf4;font-family:Inter,Arial,sans-serif;margin:0;padding:24px;line-height:1.5}}
.wrap{{max-width:1200px;margin:0 auto}}
.banner{{background:#3d1212;border:1px solid #ff6565;padding:12px;border-radius:10px;
font-weight:800;text-align:center;letter-spacing:.04em;margin-bottom:20px;font-size:14px}}
h1{{margin:0 0 4px;font-size:26px}}
.meta{{color:#8e9db5;font-size:13px;margin-bottom:22px}}
.meta a{{color:#8ab4ff}}
.grid{{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:12px;margin-bottom:26px}}
.card{{background:#121926;border:1px solid #243049;border-radius:12px;padding:14px}}
.card small{{color:#8e9db5;font-size:12px}}
.card strong{{display:block;font-size:22px;margin-top:6px;font-weight:800}}
.card strong.sm{{font-size:14px;font-weight:600;word-break:break-word}}
.tabs{{display:flex;flex-wrap:wrap;gap:6px;border-bottom:1px solid #243049;margin-bottom:18px}}
.tab{{background:none;border:0;color:#8e9db5;padding:10px 14px;font:600 14px Inter,Arial;
cursor:pointer;border-bottom:2px solid transparent}}
.tab:hover{{color:#e8ecf4}}
.tab.on{{color:#fff;border-bottom-color:#6B3FE7}}
.panel{{display:none}} .panel.on{{display:block}}
.scroll{{overflow-x:auto;border:1px solid #243049;border-radius:10px}}
table{{width:100%;border-collapse:collapse;font-size:12.5px}}
th,td{{padding:8px 10px;text-align:left;border-bottom:1px solid #1d2942;white-space:nowrap}}
th{{background:#172033;color:#b9c6dd;font-weight:600;position:sticky;top:0}}
tr:nth-child(even) td{{background:#0f1624}}
.empty{{color:#8e9db5;padding:18px;border:1px dashed #243049;border-radius:10px}}
.dl{{margin-top:26px;font-size:13px;color:#8e9db5}}
.dl a{{color:#8ab4ff;margin-right:12px}}
@media(max-width:600px){{body{{padding:14px}}.card strong{{font-size:18px}}}}
</style></head><body><div class="wrap">
<div class="banner">PAPER TRADING ONLY &mdash; NO REAL MONEY &mdash; NO LIVE ORDERS</div>
<h1>PolyKal Paper Dashboard</h1>
<div class="meta">Updated {html.escape(generated)} after {run_link}.
This page is static and updates when a session finishes. It cannot place, cancel or modify orders.</div>
<div class="grid">{card_html}</div>
<div class="tabs">
<button class="tab on" data-p="overview">Overview</button>
<button class="tab" data-p="opps">Opportunities</button>
<button class="tab" data-p="positions">Positions</button>
<button class="tab" data-p="trades">Trade history</button>
<button class="tab" data-p="risk">Risk</button>
<button class="tab" data-p="health">System health</button>
</div>
<div class="panel on" id="overview"><h2>Recent scans</h2>{table(scans, "No scans recorded.")}</div>
<div class="panel" id="opps"><h2>Opportunities</h2>{table(opps, "No opportunities found. With no approved market mappings this is the expected result.")}</div>
<div class="panel" id="positions"><h2>Positions</h2>{table(positions, "No positions opened.")}</div>
<div class="panel" id="trades"><h2>Trade history</h2>{table(trades, "No paper trades executed.")}</div>
<div class="panel" id="risk"><h2>Risk decisions</h2>{table(risk, "No risk decisions recorded.")}</div>
<div class="panel" id="health"><h2>System health</h2><div class="grid">{health_html}</div>
{table(events, "No system events.")}</div>
<div class="dl">Raw data:
<a href="scans.csv">scans</a><a href="opportunities.csv">opportunities</a>
<a href="trades.csv">trades</a><a href="positions.csv">positions</a>
<a href="risk_decisions.csv">risk</a><a href="system_events.csv">events</a></div>
</div>
<script>
document.querySelectorAll('.tab').forEach(function(b){{
  b.addEventListener('click',function(){{
    document.querySelectorAll('.tab').forEach(function(x){{x.classList.remove('on')}});
    document.querySelectorAll('.panel').forEach(function(x){{x.classList.remove('on')}});
    b.classList.add('on');
    document.getElementById(b.dataset.p).classList.add('on');
  }});
}});
</script></body></html>
"""
        (REPORT_DIR / "index.html").write_text(doc, encoding="utf-8")
        (REPORT_DIR / ".nojekyll").write_text("", encoding="utf-8")
        print(f"Dashboard written to {REPORT_DIR / 'index.html'}")
    finally:
        cx.close()


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"Dashboard export failed: {exc}", file=sys.stderr)
        sys.exit(1)