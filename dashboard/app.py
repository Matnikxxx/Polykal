from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

import pandas as pd
import streamlit as st
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from polykal.portfolio.metrics import compute_metrics  # noqa: E402

BANNER = "PAPER TRADING ONLY — NO REAL MONEY — NO LIVE ORDERS"

st.set_page_config(
    page_title="PolyKal Paper Arbitrage",
    page_icon="📊",
    layout="wide",
)

st.markdown(
    """
    <style>
    .stApp {
        background: #0b0f17;
        color: #e8ecf4;
    }
    .paper-banner {
        background: #401313;
        border: 1px solid #ff6565;
        color: #fff;
        font-size: 18px;
        font-weight: 800;
        letter-spacing: .4px;
        padding: 14px 18px;
        border-radius: 8px;
        text-align: center;
        margin-bottom: 18px;
    }
    div[data-testid="stMetric"] {
        background: #121926;
        border: 1px solid #263247;
        padding: 14px;
        border-radius: 10px;
    }
    </style>
    """,
    unsafe_allow_html=True,
)

st.markdown(
    f'<div class="paper-banner">{BANNER}</div>',
    unsafe_allow_html=True,
)

st.title("PolyKal")
st.caption("Polymarket × Kalshi paper arbitrage system")

CONFIG_PATH = Path("config/default.yaml")

if CONFIG_PATH.exists():
    config = yaml.safe_load(
        CONFIG_PATH.read_text(encoding="utf-8")
    ) or {}
else:
    config = {}

DB_PATH = Path(
    config.get(
        "database",
        {},
    ).get(
        "path",
        "data/polykal.db",
    )
)


def connect() -> sqlite3.Connection:
    connection = sqlite3.connect(
        DB_PATH,
        timeout=10,
    )
    connection.row_factory = sqlite3.Row
    return connection


def table_exists(table: str) -> bool:
    if not DB_PATH.exists():
        return False

    with connect() as connection:
        row = connection.execute(
            """
            SELECT 1
            FROM sqlite_master
            WHERE type = 'table' AND name = ?
            """,
            (table,),
        ).fetchone()

    return row is not None


def query(
    sql: str,
    parameters: tuple = (),
) -> pd.DataFrame:
    if not DB_PATH.exists():
        return pd.DataFrame()

    with connect() as connection:
        return pd.read_sql_query(
            sql,
            connection,
            params=parameters,
        )


def kv(key: str, default: str = "0") -> str:
    if not table_exists("system_kv"):
        return default

    data = query(
        "SELECT value FROM system_kv WHERE key = ?",
        (key,),
    )

    if data.empty:
        return default

    return str(data.iloc[0]["value"])


def show_table(
    data: pd.DataFrame,
    empty_message: str,
) -> None:
    if data.empty:
        st.info(empty_message)
    else:
        st.dataframe(
            data,
            use_container_width=True,
            hide_index=True,
        )


if not DB_PATH.exists():
    st.error(
        f"Database not found at {DB_PATH}. "
        "Run: python scripts\\init_db.py"
    )
    st.stop()

tabs = st.tabs(
    [
        "Overview",
        "Opportunities",
        "Positions",
        "Trade history",
        "Risk management",
        "Market discovery",
        "System health",
        "Unhedged & recovery",
        "Orders & fills",
        "Sessions & performance",
    ]
)

with connect() as _cx:
    METRICS = compute_metrics(_cx)

with tabs[0]:
    cash = float(kv("cash_balance", "0"))
    initial = float(kv("initial_capital", "0"))

    positions = query(
        """
        SELECT *
        FROM positions
        WHERE status IN (
            'open',
            'hedged',
            'unhedged',
            'partially_hedged'
        )
        """
    )

    exposure = METRICS["invested"]

    recent_scan = query(
        """
        SELECT *
        FROM scans
        ORDER BY id DESC
        LIMIT 1
        """
    )

    trade_count = query(
        "SELECT COUNT(*) AS total FROM trades"
    )
    total_trades = (
        int(trade_count.iloc[0]["total"])
        if not trade_count.empty
        else 0
    )

    first, second, third, fourth = st.columns(4)
    first.metric("Paper cash", f"${cash:,.2f}")
    second.metric(
        "Active exposure",
        f"${float(exposure):,.2f}",
    )
    third.metric(
        "Active positions",
        len(positions),
    )
    fourth.metric(
        "Paper trades",
        total_trades,
    )

    a, b, c, d = st.columns(4)
    a.metric("Equity", f"${float(METRICS['equity']):,.2f}")
    b.metric("Realized PnL", f"${float(METRICS['realized_pnl']):,.2f}")
    c.metric("Unrealized PnL", f"${float(METRICS['unrealized_pnl']):,.2f}")
    d.metric("Unhedged exposure", f"${float(METRICS['unhedged_exposure']):,.2f}")
    e, f, g, h = st.columns(4)
    e.metric("Bot status", kv("bot_status", "unknown"))
    f.metric("Last successful scan", kv("last_successful_scan", "never")[:19])
    g.metric("Fees", f"${float(METRICS['fees']):,.2f}")
    h.metric("Slippage", f"${float(METRICS['slippage']):,.2f}")

    st.subheader("Latest scan")
    show_table(
        recent_scan,
        "No scans have run yet.",
    )

    st.subheader("Capital status")
    capital_data = pd.DataFrame(
        [
            {
                "Initial paper capital": initial,
                "Current paper cash": cash,
                "Active exposure": float(exposure),
                "Paper equity estimate": cash
                + float(exposure),
            }
        ]
    )
    show_table(
        capital_data,
        "No capital data.",
    )

with tabs[1]:
    opportunities = query(
        """
        SELECT
            opportunity_id,
            created_at,
            direction,
            label,
            qty,
            capital_required,
            net_profit,
            net_edge_pct,
            qualified,
            status,
            reasons_json,
            fees_total,
            slippage_cost,
            available_liquidity,
            max_spread
        FROM opportunities
        ORDER BY created_at DESC
        LIMIT 500
        """
    )

    if not opportunities.empty:
        opportunities["net_edge_percent"] = (
            pd.to_numeric(
                opportunities["net_edge_pct"],
                errors="coerce",
            )
            * 100
        )

    show_table(
        opportunities,
        "No opportunities have been recorded.",
    )

with tabs[2]:
    positions = query(
        """
        SELECT
            position_id,
            match_id,
            direction,
            qty,
            status,
            capital_at_risk,
            expected_payout,
            realized_pnl,
            opened_at,
            closed_at
        FROM positions
        ORDER BY opened_at DESC
        """
    )
    show_table(
        positions,
        "No paper positions exist.",
    )

with tabs[3]:
    trades = query(
        """
        SELECT
            trade_id,
            opportunity_id,
            status,
            result,
            hedged_qty,
            unhedged_qty,
            cash_out,
            fees,
            slippage,
            realized_pnl,
            created_at
        FROM trades
        ORDER BY created_at DESC
        LIMIT 500
        """
    )
    show_table(
        trades,
        "No paper trades have been simulated.",
    )

with tabs[4]:
    capital = float(
        config.get(
            "capital",
            {},
        ).get(
            "starting_capital",
            1000,
        )
    )
    risk_config = config.get("risk", {})

    risk_summary = pd.DataFrame(
        [
            {
                "Rule": "Max capital per trade",
                "Limit": (
                    capital
                    * float(
                        risk_config.get(
                            "max_risk_per_trade_pct",
                            0.01,
                        )
                    )
                ),
            },
            {
                "Rule": "Max simultaneous positions",
                "Limit": risk_config.get(
                    "max_concurrent_positions",
                    2,
                ),
            },
            {
                "Rule": "Max total exposure",
                "Limit": (
                    capital
                    * float(
                        risk_config.get(
                            "max_total_exposure_pct",
                            0.40,
                        )
                    )
                ),
            },
            {
                "Rule": "Max unhedged exposure",
                "Limit": (
                    capital
                    * float(
                        risk_config.get(
                            "max_unhedged_exposure_pct",
                            0.02,
                        )
                    )
                ),
            },
            {
                "Rule": "Maximum daily loss",
                "Limit": (
                    capital
                    * float(
                        risk_config.get(
                            "max_daily_loss_pct",
                            0.05,
                        )
                    )
                ),
            },
            {
                "Rule": "Maximum drawdown",
                "Limit": (
                    float(
                        risk_config.get(
                            "max_drawdown_pct",
                            0.15,
                        )
                    )
                    * 100
                ),
            },
        ]
    )

    stop_enabled = kv(
        "paper_stop",
        "0",
    ) == "1"

    st.metric(
        "Emergency paper stop",
        "ON" if stop_enabled else "OFF",
    )
    st.caption(
        "Use scripts\\emergency_stop.py on|off "
        "to change this backend-enforced state."
    )

    show_table(
        risk_summary,
        "Risk configuration is unavailable.",
    )

    st.subheader("Recent risk decisions")
    risk_decisions = query(
        """
        SELECT
            opportunity_id,
            approved,
            reason,
            metrics_json,
            created_at
        FROM risk_decisions
        ORDER BY id DESC
        LIMIT 250
        """
    )
    show_table(
        risk_decisions,
        "No risk decisions have been recorded.",
    )

with tabs[5]:
    scans = query(
        """
        SELECT
            id,
            started_at,
            finished_at,
            status,
            kalshi_count,
            polymarket_count,
            approved_matches,
            opportunities,
            error
        FROM scans
        ORDER BY id DESC
        LIMIT 100
        """
    )
    show_table(
        scans,
        "No market-discovery scans have run.",
    )

    st.subheader("Recent matching decisions")
    matches = query(
        """
        SELECT
            match_id,
            kalshi_market_id,
            polymarket_market_id,
            status,
            confidence,
            method,
            reasons_json,
            created_at
        FROM matches
        ORDER BY created_at DESC
        LIMIT 500
        """
    )
    show_table(
        matches,
        "No matching decisions are available.",
    )

    st.subheader("Recently discovered markets")
    markets = query(
        """
        SELECT
            venue,
            market_id,
            title,
            category,
            status,
            close_time,
            resolution_source,
            fetched_at
        FROM markets
        ORDER BY fetched_at DESC
        LIMIT 500
        """
    )
    show_table(
        markets,
        "No markets have been discovered.",
    )

with tabs[6]:
    events = query(
        """
        SELECT
            level,
            component,
            message,
            details_json,
            created_at
        FROM system_events
        ORDER BY id DESC
        LIMIT 500
        """
    )

    last_scan = query(
        """
        SELECT
            id,
            status,
            finished_at,
            error
        FROM scans
        ORDER BY id DESC
        LIMIT 1
        """
    )

    database_size = (
        DB_PATH.stat().st_size
        if DB_PATH.exists()
        else 0
    )

    left, middle, right = st.columns(3)
    left.metric(
        "Database",
        "Available",
    )
    middle.metric(
        "Database size",
        f"{database_size / 1024:,.1f} KB",
    )
    right.metric(
        "Paper-only backend",
        "ENFORCED",
    )

    st.subheader("Latest scan status")
    show_table(
        last_scan,
        "No scan status is available.",
    )

    st.subheader("System events")
    show_table(
        events,
        "No system events have been recorded.",
    )

with tabs[7]:
    show_table(
        query(
            """
            SELECT position_id, status, hedged_qty, unhedged_qty, cost_basis,
                   market_value, recovery_status, recovery_deadline, opened_at
            FROM positions
            WHERE status IN ('unhedged', 'partially_hedged')
            ORDER BY opened_at DESC
            """
        ),
        "No unhedged or partially hedged positions.",
    )
    st.subheader("Recovery actions")
    show_table(
        query("SELECT * FROM recovery_actions ORDER BY id DESC LIMIT 500"),
        "No recovery actions recorded.",
    )

with tabs[8]:
    show_table(
        query(
            """
            SELECT created_at, order_id, trade_id, venue, side, leg, action,
                   purpose, intent_qty, filled_qty, limit_price, avg_price,
                   fees, slippage, status, reason
            FROM orders ORDER BY created_at DESC LIMIT 500
            """
        ),
        "No paper orders recorded.",
    )
    st.subheader("Fills")
    show_table(
        query("SELECT * FROM fills ORDER BY id DESC LIMIT 500"),
        "No fills recorded.",
    )

with tabs[9]:
    perf = {
        k: (str(v) if v is not None else "n/a")
        for k, v in METRICS.items()
        if k != "platforms"
    }
    show_table(
        pd.DataFrame([{"metric": k, "value": v} for k, v in perf.items()]),
        "No metrics.",
    )
    st.subheader("Platform performance")
    show_table(
        pd.DataFrame(
            [{"platform": k, **{kk: str(vv) for kk, vv in v.items()}}
             for k, v in METRICS["platforms"].items()]
        ),
        "No platform activity.",
    )
    equity = query("SELECT created_at, equity FROM equity_snapshots ORDER BY id")
    if not equity.empty:
        equity["equity"] = pd.to_numeric(equity["equity"], errors="coerce")
        st.line_chart(equity, x="created_at", y="equity")
    st.subheader("Sessions")
    show_table(
        query("SELECT * FROM sessions ORDER BY started_at DESC LIMIT 100"),
        "No sessions recorded.",
    )

st.caption(
    f"Database: {DB_PATH} | "
    "This dashboard cannot place or cancel orders."
)