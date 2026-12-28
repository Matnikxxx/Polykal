"""Static, downloadable session report built from the SQLite state.

A GitHub runner is temporary, so the dashboard is a self-contained HTML file
(plus CSV/JSON) uploaded as an artifact, not a live web server.
"""
from __future__ import annotations

import csv
import html
import json
from contextlib import suppress
import sqlite3
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

import yaml

from .core.clock import parse_ts
from .portfolio.metrics import compute_metrics


def _rows(cx: sqlite3.Connection, sql: str) -> list[dict[str, Any]]:
    try:
        return [dict(r) for r in cx.execute(sql).fetchall()]
    except sqlite3.Error:
        return []


def _jsonable(value: Any) -> Any:
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, dict):
        return {k: _jsonable(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_jsonable(v) for v in value]
    return value


def _money(value: Any) -> str:
    if value is None:
        return "n/a"
    return f"${float(value):,.2f}"


def _pct(value: Any) -> str:
    return "n/a" if value is None else f"{float(value) * 100:.2f}%"


def write_csv(path: Path, data: list[dict[str, Any]]) -> None:
    if not data:
        path.write_text("", encoding="utf-8")
        return
    with path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=list(data[0].keys()))
        writer.writeheader()
        writer.writerows(data)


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
            v = "" if v is None else str(v)
            if len(v) > 160:
                v = v[:160] + "..."
            out.append(f"<td>{html.escape(v)}</td>")
        out.append("</tr>")
    out.append("</tbody></table></div>")
    return "".join(out)


def _sparkline(values: list[float]) -> str:
    if len(values) < 2:
        return '<p class="empty">Not enough equity snapshots for a chart yet.</p>'
    w, h = 900, 160
    lo, hi = min(values), max(values)
    span = (hi - lo) or 1.0
    pts = " ".join(
        f"{i * w / (len(values) - 1):.1f},{h - (v - lo) / span * (h - 20) - 10:.1f}"
        for i, v in enumerate(values)
    )
    return (
        f'<svg viewBox="0 0 {w} {h}" class="spark" role="img" '
        f'aria-label="Equity from {lo:.2f} to {hi:.2f}">'
        f'<polyline fill="none" stroke="#8ab4ff" stroke-width="2" points="{pts}"/>'
        f'<text x="4" y="14">{hi:,.2f}</text><text x="4" y="{h - 4}">{lo:,.2f}</text></svg>'
    )


def collect(cx: sqlite3.Connection) -> dict[str, Any]:
    cx.row_factory = sqlite3.Row
    metrics = compute_metrics(cx)
    data: dict[str, Any] = {"metrics": metrics}
    data["kv"] = {r["key"]: r["value"] for r in _rows(cx, "SELECT key, value FROM system_kv")}
    data["sessions"] = _rows(cx, """
        SELECT session_id, run_id, started_at, ended_at, status, end_reason,
               planned_minutes, scan_interval_seconds, scans, trades,
               start_equity, end_equity
        FROM sessions ORDER BY started_at DESC LIMIT 50""")
    data["scans"] = _rows(cx, """
        SELECT id, session_id, started_at, finished_at, status, complete,
               kalshi_count, polymarket_count, approved_matches, review_matches,
               opportunities, executed, rejected, error, discovery_json
        FROM scans ORDER BY id DESC LIMIT 100""")
    data["best_opportunities"] = _rows(cx, """
        SELECT created_at, label, status, qty, available_liquidity,
               capital_required, fees_total, slippage_cost, max_spread,
               net_profit, net_edge_pct, reasons_json
        FROM opportunities ORDER BY CAST(net_edge_pct AS REAL) DESC, created_at DESC
        LIMIT 50""")
    data["opportunities"] = _rows(cx, """
        SELECT created_at, opportunity_id, match_id, direction, label, status,
               qualified, qty, available_liquidity, capital_required, fees_total,
               slippage_cost, max_spread, net_profit, net_edge_pct, reasons_json
        FROM opportunities ORDER BY created_at DESC LIMIT 500""")
    data["matches"] = _rows(cx, """
        SELECT m.status, m.confidence, m.method, m.polarity,
               m.kalshi_market_id, k.title AS kalshi_title,
               m.polymarket_market_id, p.title AS polymarket_title,
               m.reasons_json, m.created_at
        FROM matches m
        LEFT JOIN markets k ON k.venue='kalshi' AND k.market_id = m.kalshi_market_id
        LEFT JOIN markets p ON p.venue='polymarket' AND p.market_id = m.polymarket_market_id
        WHERE m.status IN ('approved', 'review')
        ORDER BY m.status, CAST(m.confidence AS REAL) DESC LIMIT 500""")
    data["positions"] = _rows(cx, """
        SELECT position_id, direction, polarity, status, hedged_qty, unhedged_qty,
               cost_basis, market_value, fees, realized_pnl, recovery_status,
               recovery_deadline, opened_at, closed_at
        FROM positions ORDER BY opened_at DESC LIMIT 300""")
    data["legs"] = _rows(cx, """
        SELECT l.position_id, l.leg, l.venue, l.side, l.qty, l.cost, l.fees,
               l.mark_price, l.marked_at, l.close_time, l.title
        FROM position_legs l JOIN positions p ON p.position_id = l.position_id
        WHERE p.status != 'closed' ORDER BY l.position_id, l.leg""")
    data["unhedged"] = [
        p for p in data["positions"]
        if p.get("status") in ("unhedged", "partially_hedged")
    ]
    data["recovery"] = _rows(cx, """
        SELECT created_at, position_id, attempt, action, outcome, qty,
               filled_qty, realized_pnl, reason
        FROM recovery_actions ORDER BY id DESC LIMIT 300""")
    data["trades"] = _rows(cx, """
        SELECT created_at, trade_id, status, result, hedged_qty, unhedged_qty,
               cash_out, fees, slippage, realized_pnl, position_id
        FROM trades ORDER BY created_at DESC LIMIT 300""")
    data["orders"] = _rows(cx, """
        SELECT created_at, order_id, trade_id, venue, side, leg, action, purpose,
               intent_qty, filled_qty, limit_price, avg_price, fees, slippage,
               status, reason, latency_ms
        FROM orders ORDER BY created_at DESC LIMIT 500""")
    data["risk"] = _rows(cx, """
        SELECT created_at, opportunity_id, approved, reason
        FROM risk_decisions ORDER BY id DESC LIMIT 300""")
    data["events"] = _rows(cx, """
        SELECT created_at, level, component, message
        FROM system_events ORDER BY id DESC LIMIT 300""")
    data["fills"], data["fill_summary"] = _fill_report(cx)
    data["maker"], data["maker_summary"] = _maker_report(cx)
    data["equity"] = _rows(cx, """
        SELECT created_at, cash, invested, market_value, equity, realized_pnl,
               unrealized_pnl, drawdown
        FROM equity_snapshots ORDER BY id DESC LIMIT 2000""")
    return data


_LIMIT_NAMES = {
    "trade_capital": "$ cap per trade",
    "opportunity": "order book depth",
    "cash": "cash",
    "total_exposure": "total exposure limit",
    "platform_kalshi": "per-site limit",
    "platform_polymarket": "per-site limit",
    "max_position_contracts": "contract limit",
}


def _maker_report(cx: sqlite3.Connection) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Waiting (maker) orders vs instant (taker) trades, all time."""
    orders: dict[str, int] = {}
    last_by_session: dict[str, dict] = {}
    for session_id, raw in cx.execute(
        "SELECT session_id, discovery_json FROM scans WHERE discovery_json LIKE '%\"maker\"%' ORDER BY id"
    ):
        with suppress(Exception):
            last_by_session[session_id] = json.loads(raw)["maker"]
    for stats in last_by_session.values():  # counts are running totals per session
        for key in ("posted", "repriced", "cancelled", "filled"):
            orders[key] = orders.get(key, 0) + int(stats.get(key, 0))
    rows = []
    summary: dict[str, Any] = {"orders": orders}
    for kind, where in (("Waiting orders (maker)", "o.label LIKE 'MAKER %'"),
                        ("Instant buys (taker)", "o.label NOT LIKE 'MAKER %'")):
        r = cx.execute(f"""
            SELECT COUNT(*), COALESCE(SUM(t.hedged_qty), 0),
                   COALESCE(SUM(CAST(t.cash_out AS REAL)), 0), COALESCE(SUM(CAST(t.fees AS REAL)), 0),
                   COALESCE(SUM(CASE WHEN p.closed_at IS NOT NULL THEN 1 ELSE 0 END), 0),
                   COALESCE(SUM(CASE WHEN p.closed_at IS NOT NULL THEN CAST(p.realized_pnl AS REAL) END), 0)
            FROM trades t JOIN opportunities o USING (opportunity_id)
            LEFT JOIN positions p ON p.position_id = t.position_id
            WHERE {where}""").fetchone()
        rows.append({"kind": kind, "trades": r[0], "hedged contracts": r[1],
                     "cost": _money(r[2]), "fees": _money(r[3]),
                     "settled": r[4], "settled profit/loss": _money(r[5])})
        key = "maker" if kind.startswith("Waiting") else "taker"
        summary[f"{key}_trades"] = r[0]
        summary[f"{key}_settled_pnl"] = round(r[5], 2)
    summary["filled_trades"] = summary["maker_trades"]
    return rows, summary


def _fill_report(cx: sqlite3.Connection) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Per trade: what capped its size and whether it filled in full."""
    rows = _rows(cx, """
        SELECT t.created_at, t.trade_id, t.status, t.hedged_qty, t.cash_out,
               (SELECT metrics_json FROM risk_decisions r
                 WHERE r.opportunity_id = t.opportunity_id AND r.approved = 1
                 ORDER BY r.id DESC LIMIT 1) AS metrics_json
        FROM trades t ORDER BY t.created_at DESC LIMIT 1000""")
    fills = []
    for r in rows:
        try:
            m = json.loads(r.pop("metrics_json") or "{}")
        except ValueError:
            m = {}
        limits = m.get("quantity_limits") or {}
        approved = int(m.get("approved_qty") or 0)
        limit = min(limits, key=lambda k: limits[k]) if limits else None
        hedged = int(float(r.get("hedged_qty") or 0))
        fills.append({
            **r,
            "approved_qty": approved,
            "depth_qty": limits.get("opportunity"),
            "size_limited_by": _LIMIT_NAMES.get(limit, limit or "unknown"),
            "filled_in_full": "yes" if approved and hedged >= approved else "no",
        })
    if not fills:
        return fills, []
    n = len(fills)
    by_limit: dict[str, int] = {}
    for f in fills:
        by_limit[f["size_limited_by"]] = by_limit.get(f["size_limited_by"], 0) + 1
    cash = [float(f["cash_out"] or 0) for f in fills if f["status"] == "hedged"]
    summary = [
        {"measure": "Trades", "value": n},
        {"measure": "Filled in full", "value": f"{sum(f['filled_in_full'] == 'yes' for f in fills) / n:.0%}"},
        {"measure": "Average cost per hedged trade", "value": _money(sum(cash) / len(cash)) if cash else "n/a"},
    ] + [
        {"measure": f"Size limited by {name}", "value": f"{count / n:.0%} ({count})"}
        for name, count in sorted(by_limit.items(), key=lambda kv: -kv[1])
    ]
    return fills, summary


def review_queue(matches: list[dict[str, Any]]) -> dict[str, Any]:
    """Review candidates in config/mappings.yaml format (approved: false)."""
    return {
        "mappings": [
            {
                "kalshi_market_id": m["kalshi_market_id"],
                "polymarket_market_id": m["polymarket_market_id"],
                "approved": False,
                "inverted": m.get("polarity") == "inverted",
                "note": f"{m.get('kalshi_title')} ~ {m.get('polymarket_title')}",
                "review_reasons": json.loads(m.get("reasons_json") or "[]"),
            }
            for m in matches
            if m.get("status") == "review"
        ]
    }


def _health(scans: list[dict[str, Any]]) -> list[dict[str, Any]]:
    for scan in scans:
        try:
            info = json.loads(scan.get("discovery_json") or "{}")
        except json.JSONDecodeError:
            continue
        rows = []
        for venue in ("kalshi", "polymarket"):
            stats = info.get(venue)
            if stats:
                rows.append({
                    "provider": f"{venue} discovery",
                    "complete": stats.get("complete"),
                    "retrieved": stats.get("retrieved"),
                    "eligible": stats.get("eligible"),
                    "filtered": stats.get("filtered"),
                    "pages": stats.get("pages"),
                    "seconds": stats.get("seconds"),
                    "error": stats.get("error") or "",
                })
        for item in info.get("health", []):
            rows.append({
                "provider": item.get("component"),
                "complete": item.get("healthy"),
                "retrieved": "",
                "eligible": "",
                "filtered": "",
                "pages": "",
                "seconds": "",
                "error": "" if item.get("healthy") else item.get("message"),
            })
        if rows:
            return rows
    return []


def build_report(
    db_path: Path,
    out_dir: Path,
    *,
    run_id: str = "local",
    run_number: str = "0",
    repo: str = "",
    risk_limits: dict[str, Any] | None = None,
) -> dict[str, Any]:
    out_dir.mkdir(parents=True, exist_ok=True)
    generated = datetime.now(timezone.utc)

    if not db_path.exists():
        (out_dir / "index.html").write_text(
            "<h1>PolyKal</h1><p>No database found for this session.</p>",
            encoding="utf-8",
        )
        return {"error": "no database"}

    cx = sqlite3.connect(db_path)
    try:
        data = collect(cx)
    finally:
        cx.close()

    m = data["metrics"]
    kv = data["kv"]
    last_scan = data["scans"][0] if data["scans"] else {}
    session = data["sessions"][0] if data["sessions"] else {}
    started = parse_ts(session.get("started_at"))
    ended = parse_ts(session.get("ended_at")) or generated
    duration = f"{(ended - started).total_seconds() / 60:.1f} min" if started else "n/a"

    for name in (
        "sessions", "scans", "opportunities", "matches", "positions", "legs",
        "recovery", "trades", "orders", "risk", "events", "equity", "fills",
    ):
        write_csv(out_dir / f"{name}.csv", data[name])
    (out_dir / "review_queue.yaml").write_text(
        yaml.safe_dump(review_queue(data["matches"]), sort_keys=False, allow_unicode=True),
        encoding="utf-8",
    )
    summary = {
        "generated_at": generated.isoformat(),
        "run_id": run_id,
        "bot_status": kv.get("bot_status", "unknown"),
        "session": session,
        "last_scan": {k: v for k, v in last_scan.items() if k != "discovery_json"},
        "last_successful_scan": kv.get("last_successful_scan"),
        "metrics": _jsonable(m),
        "trade_size": data["fill_summary"],
        "maker": data["maker_summary"],
        "paper_only": True,
    }
    (out_dir / "summary.json").write_text(json.dumps(summary, indent=2, default=str), encoding="utf-8")

    platform_rows = [
        {
            "platform": venue,
            "orders": s.get("orders", 0),
            "contracts": s.get("contracts", 0),
            "volume": _money(s.get("volume")),
            "fees": _money(s.get("fees")),
            "slippage": _money(s.get("slippage")),
            "open_exposure": _money(s.get("exposure", 0)),
        }
        for venue, s in m["platforms"].items()
    ]
    limits = [
        {"limit": k, "value": str(v)} for k, v in (risk_limits or {}).items()
    ]
    exposure = [
        {"measure": "Invested capital", "value": _money(m["invested"])},
        {"measure": "Unhedged exposure", "value": _money(m["unhedged_exposure"])},
        {"measure": "Open positions", "value": m["open_positions"]},
        {"measure": "Max drawdown", "value": _pct(m["max_drawdown"])},
        {"measure": "Emergency stop", "value": "ON" if kv.get("paper_stop") == "1" else "OFF"},
    ]

    cards = [
        ("Bot status", kv.get("bot_status", "unknown")),
        ("Session duration", duration),
        ("Last successful scan", kv.get("last_successful_scan", "never")),
        ("Kalshi markets", last_scan.get("kalshi_count", 0)),
        ("Polymarket markets", last_scan.get("polymarket_count", 0)),
        ("Matched (approved / review)", f"{last_scan.get('approved_matches', 0)} / {last_scan.get('review_matches', 0)}"),
        ("Opportunities (all time)", f"{m['opportunities']} ({m['executable_opportunities']} executable)"),
        ("Discovery complete", "yes" if last_scan.get("complete") else "NO - partial"),
        ("Paper cash", _money(m["cash"])),
        ("Equity", _money(m["equity"])),
        ("Realized PnL", _money(m["realized_pnl"])),
        ("Unrealized PnL", _money(m["unrealized_pnl"])),
        ("Return on capital", _pct(m["return_on_capital"])),
        ("Fees / slippage", f"{_money(m['fees'])} / {_money(m['slippage'])}"),
        ("Trades: complete / partial / failed", f"{m['completed_arbitrages']} / {m['partial_trades'] + m['unhedged_trades']} / {m['failed_executions']}"),
        ("Unhedged positions", m["unhedged_positions"]),
        ("Win rate", _pct(m["win_rate"])),
        ("Avg profit / closed trade", _money(m["avg_profit_per_trade"])),
        ("Max drawdown", _pct(m["max_drawdown"])),
        ("Ledger consistent", "yes" if m["ledger_consistent"] else "NO"),
    ]
    card_html = "".join(
        f'<div class="card"><small>{html.escape(str(t))}</small>'
        f'<strong class="sm">{html.escape(str(v))}</strong></div>'
        for t, v in cards
    )
    equity_values = [float(r["equity"]) for r in reversed(data["equity"])]
    run_link = (
        f'<a href="https://github.com/{html.escape(repo)}/actions/runs/{html.escape(run_id)}">'
        f"run #{html.escape(run_number)}</a>" if repo else f"run {html.escape(run_id)}"
    )
    strip = lambda rows, *drop: [{k: v for k, v in r.items() if k not in drop} for r in rows]  # noqa: E731

    panels = [
        ("overview", "Overview",
         f"<h2>Equity</h2>{_sparkline(equity_values)}"
         f"<h2>Sessions</h2>{table(data['sessions'], 'No sessions recorded.')}"
         f"<h2>Recent scans</h2>{table(strip(data['scans'], 'discovery_json'), 'No scans recorded.')}"),
        ("opps", "Opportunities",
         f"<h2>Best opportunities</h2>{table(data['best_opportunities'], 'No opportunities found.')}"
         f"<h2>Latest</h2>{table(data['opportunities'], 'No opportunities found.')}"),
        ("matches", "Matches",
         f"<p>Review candidates are exported to <a href='review_queue.yaml'>review_queue.yaml</a> "
         f"in config/mappings.yaml format.</p>{table(data['matches'], 'No approved or review matches.')}"),
        ("positions", "Positions",
         f"<h2>Positions</h2>{table(data['positions'], 'No positions opened.')}"
         f"<h2>Open legs</h2>{table(data['legs'], 'No open legs.')}"),
        ("recovery", "Unhedged &amp; recovery",
         f"<h2>Unhedged / partially hedged</h2>{table(data['unhedged'], 'No unhedged exposure.')}"
         f"<h2>Recovery actions</h2>{table(data['recovery'], 'No recovery actions.')}"),
        ("trades", "Trades &amp; orders",
         f"<h2>Trade size</h2><p>What capped each trade's size, and whether it filled in full.</p>"
         f"{table(data['fill_summary'], 'No paper trades executed.')}"
         f"{table(data['fills'][:300], '')}"
         f"<h2>Waiting orders</h2><p>Paper test: Polymarket bids resting 1 tick under the ask "
         f"(no fee), counted filled only when a later book shows sellers at or below the bid; "
         f"the Kalshi side is then bought live. Orders: "
         f"{', '.join(f'{k} {v}' for k, v in data['maker_summary']['orders'].items()) or 'none yet'}.</p>"
         f"{table(data['maker'], '')}"
         f"<h2>Trade history</h2>{table(data['trades'], 'No paper trades executed.')}"
         f"<h2>Orders</h2>{table(data['orders'], 'No paper orders.')}"),
        ("risk", "Risk",
         f"<h2>Exposure</h2>{table(exposure, '')}"
         f"<h2>Platforms</h2>{table(platform_rows, 'No platform activity.')}"
         f"<h2>Limits</h2>{table(limits, 'Risk limits unavailable.')}"
         f"<h2>Risk decisions</h2>{table(data['risk'], 'No risk decisions recorded.')}"),
        ("health", "Provider health",
         f"<h2>Last scan providers</h2>{table(_health(data['scans']), 'No provider data.')}"
         f"<h2>System events</h2>{table(data['events'], 'No system events.')}"),
    ]
    tabs = "".join(
        f'<button class="tab{" on" if i == 0 else ""}" data-p="{pid}">{label}</button>'
        for i, (pid, label, _) in enumerate(panels)
    )
    bodies = "".join(
        f'<div class="panel{" on" if i == 0 else ""}" id="{pid}">{body}</div>'
        for i, (pid, _, body) in enumerate(panels)
    )
    downloads = " ".join(
        f'<a href="{n}.csv">{n}</a>'
        for n in ("sessions", "scans", "opportunities", "matches", "positions",
                  "legs", "recovery", "trades", "orders", "risk", "events", "equity")
    )

    doc = f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>PolyKal Paper Dashboard</title>
<style>
*{{box-sizing:border-box}}
body{{background:#0b0f17;color:#e8ecf4;font-family:Inter,system-ui,Arial,sans-serif;margin:0;padding:24px;line-height:1.5}}
.wrap{{max-width:1280px;margin:0 auto}}
.banner{{background:#3d1212;border:1px solid #ff6565;padding:12px;border-radius:10px;font-weight:800;text-align:center;letter-spacing:.04em;margin-bottom:20px;font-size:14px}}
h1{{margin:0 0 4px;font-size:26px}} h2{{font-size:16px;margin:22px 0 10px}}
.meta{{color:#8e9db5;font-size:13px;margin-bottom:22px}} a{{color:#8ab4ff}}
.grid{{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:12px;margin-bottom:26px}}
.card{{background:#121926;border:1px solid #243049;border-radius:12px;padding:14px}}
.card small{{color:#8e9db5;font-size:12px}}
.card strong.sm{{display:block;font-size:16px;margin-top:6px;font-weight:700;word-break:break-word}}
.tabs{{display:flex;flex-wrap:wrap;gap:6px;border-bottom:1px solid #243049;margin-bottom:18px}}
.tab{{background:none;border:0;color:#8e9db5;padding:10px 14px;font:600 14px system-ui,Arial;cursor:pointer;border-bottom:2px solid transparent}}
.tab:hover,.tab:focus-visible{{color:#e8ecf4}} .tab.on{{color:#fff;border-bottom-color:#8ab4ff}}
.panel{{display:none}} .panel.on{{display:block}}
.scroll{{overflow-x:auto;border:1px solid #243049;border-radius:10px;max-height:560px}}
table{{width:100%;border-collapse:collapse;font-size:12.5px}}
th,td{{padding:8px 10px;text-align:left;border-bottom:1px solid #1d2942;white-space:nowrap}}
th{{background:#172033;color:#b9c6dd;font-weight:600;position:sticky;top:0}}
tr:nth-child(even) td{{background:#0f1624}}
.empty{{color:#8e9db5;padding:18px;border:1px dashed #243049;border-radius:10px}}
.spark{{width:100%;height:160px;background:#121926;border:1px solid #243049;border-radius:10px}}
.spark text{{fill:#8e9db5;font-size:11px}}
.dl{{margin-top:26px;font-size:13px;color:#8e9db5}} .dl a{{margin-right:10px}}
</style></head><body><div class="wrap">
<div class="banner">PAPER TRADING ONLY &mdash; NO REAL MONEY &mdash; NO LIVE ORDERS</div>
<h1>PolyKal Paper Dashboard</h1>
<div class="meta">Generated {html.escape(generated.strftime('%Y-%m-%d %H:%M UTC'))} after {run_link}.
Static snapshot of the session; it refreshes when the next session finishes and cannot place orders.</div>
<div class="grid">{card_html}</div>
<div class="tabs" role="tablist">{tabs}</div>
{bodies}
<div class="dl">Raw data: {downloads} <a href="summary.json">summary.json</a></div>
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
    (out_dir / "index.html").write_text(doc, encoding="utf-8")
    return summary


def step_summary_markdown(summary: dict[str, Any]) -> str:
    m = summary.get("metrics", {})
    scan = summary.get("last_scan", {})
    session = summary.get("session", {})
    lines = [
        "## PolyKal paper session (paper only, no real money)",
        "",
        f"- Session: `{session.get('session_id', 'n/a')}` {session.get('status', '')} "
        f"- {session.get('end_reason', '')}",
        f"- Scans this session: {session.get('scans', 0)}; last successful scan: "
        f"{summary.get('last_successful_scan') or 'never'}",
        f"- Markets (last scan): Kalshi {scan.get('kalshi_count', 0)}, Polymarket "
        f"{scan.get('polymarket_count', 0)}; discovery complete: "
        f"{'yes' if scan.get('complete') else 'no'}",
        f"- Matches approved/review: {scan.get('approved_matches', 0)}/{scan.get('review_matches', 0)}",
        "",
        "| Metric | Value |",
        "|---|---|",
    ]
    for key in (
        "cash", "equity", "realized_pnl", "unrealized_pnl", "fees", "slippage",
        "executed_trades", "completed_arbitrages", "partial_trades",
        "failed_executions", "unhedged_positions", "max_drawdown",
    ):
        lines.append(f"| {key} | {m.get(key)} |")
    if summary.get("trade_size"):
        lines += ["", "**Trade size** (what capped each trade, all time)", "",
                  "| Measure | Value |", "|---|---|"]
        lines += [f"| {r['measure']} | {r['value']} |" for r in summary["trade_size"]]
    mk = summary.get("maker") or {}
    if mk.get("orders") or mk.get("maker_trades"):
        o = mk.get("orders", {})
        lines += ["", "**Waiting orders** (paper maker test, all time)", "",
                  "| Measure | Value |", "|---|---|",
                  f"| Orders placed / moved / cancelled / filled | {o.get('posted', 0)} / "
                  f"{o.get('repriced', 0)} / {o.get('cancelled', 0)} / {o.get('filled', 0)} |",
                  f"| Waiting-order trades (settled P&L) | {mk.get('maker_trades', 0)} "
                  f"({mk.get('maker_settled_pnl', 0)}) |",
                  f"| Instant trades (settled P&L) | {mk.get('taker_trades', 0)} "
                  f"({mk.get('taker_settled_pnl', 0)}) |"]
    lines.append("")
    lines.append("Download the `polykal-report-<run id>` artifact and open `index.html` for the dashboard.")
    return "\n".join(lines) + "\n"
