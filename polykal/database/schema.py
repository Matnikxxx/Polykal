from __future__ import annotations

SCHEMA = """
PRAGMA foreign_keys = ON;
PRAGMA journal_mode = WAL;
PRAGMA synchronous = FULL;

CREATE TABLE IF NOT EXISTS system_kv (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS scans (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    status TEXT NOT NULL,
    kalshi_count INTEGER NOT NULL DEFAULT 0,
    polymarket_count INTEGER NOT NULL DEFAULT 0,
    approved_matches INTEGER NOT NULL DEFAULT 0,
    opportunities INTEGER NOT NULL DEFAULT 0,
    error TEXT
);

CREATE TABLE IF NOT EXISTS markets (
    venue TEXT NOT NULL,
    market_id TEXT NOT NULL,
    event_id TEXT,
    title TEXT NOT NULL,
    status TEXT NOT NULL,
    category TEXT,
    close_time TEXT,
    resolution_source TEXT,
    fetched_at TEXT NOT NULL,
    raw_json TEXT NOT NULL,
    PRIMARY KEY (venue, market_id)
);

CREATE TABLE IF NOT EXISTS matches (
    match_id TEXT PRIMARY KEY,
    kalshi_market_id TEXT NOT NULL,
    polymarket_market_id TEXT NOT NULL,
    status TEXT NOT NULL,
    confidence TEXT NOT NULL,
    method TEXT NOT NULL,
    reasons_json TEXT NOT NULL,
    evidence_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS opportunities (
    opportunity_id TEXT PRIMARY KEY,
    scan_id INTEGER,
    match_id TEXT NOT NULL,
    direction TEXT NOT NULL,
    label TEXT NOT NULL,
    qty INTEGER NOT NULL,
    capital_required TEXT NOT NULL,
    net_profit TEXT NOT NULL,
    net_edge_pct TEXT NOT NULL,
    qualified INTEGER NOT NULL,
    status TEXT NOT NULL,
    reasons_json TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    FOREIGN KEY (scan_id) REFERENCES scans(id)
);

CREATE TABLE IF NOT EXISTS trades (
    trade_id TEXT PRIMARY KEY,
    opportunity_id TEXT NOT NULL,
    match_id TEXT NOT NULL,
    status TEXT NOT NULL,
    result TEXT NOT NULL,
    hedged_qty INTEGER NOT NULL,
    unhedged_qty INTEGER NOT NULL,
    cash_out TEXT NOT NULL,
    fees TEXT NOT NULL,
    slippage TEXT NOT NULL,
    realized_pnl TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS positions (
    position_id TEXT PRIMARY KEY,
    match_id TEXT NOT NULL,
    direction TEXT NOT NULL,
    qty INTEGER NOT NULL,
    status TEXT NOT NULL,
    capital_at_risk TEXT NOT NULL,
    expected_payout TEXT NOT NULL,
    realized_pnl TEXT NOT NULL DEFAULT '0',
    opened_at TEXT NOT NULL,
    closed_at TEXT,
    payload_json TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_positions_status
ON positions(status);

CREATE INDEX IF NOT EXISTS idx_opportunities_created
ON opportunities(created_at DESC);

CREATE INDEX IF NOT EXISTS idx_trades_created
ON trades(created_at DESC);

CREATE TABLE IF NOT EXISTS ledger (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    entry_type TEXT NOT NULL,
    reference_id TEXT,
    amount TEXT NOT NULL,
    balance_after TEXT NOT NULL,
    created_at TEXT NOT NULL,
    note TEXT
);

CREATE TABLE IF NOT EXISTS risk_decisions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    opportunity_id TEXT NOT NULL,
    approved INTEGER NOT NULL,
    reason TEXT NOT NULL,
    metrics_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS system_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    level TEXT NOT NULL,
    component TEXT NOT NULL,
    message TEXT NOT NULL,
    details_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);
"""
# Tables added after the first release. CREATE IF NOT EXISTS keeps restored
# databases from older sessions compatible.
SCHEMA_V2 = """
CREATE TABLE IF NOT EXISTS sessions (
    session_id TEXT PRIMARY KEY,
    run_id TEXT,
    started_at TEXT NOT NULL,
    ended_at TEXT,
    status TEXT NOT NULL,
    end_reason TEXT,
    planned_minutes REAL,
    scan_interval_seconds REAL,
    scans INTEGER NOT NULL DEFAULT 0,
    trades INTEGER NOT NULL DEFAULT 0,
    start_equity TEXT,
    end_equity TEXT,
    config_json TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS orders (
    order_id TEXT PRIMARY KEY,
    trade_id TEXT,
    position_id TEXT,
    venue TEXT NOT NULL,
    market_id TEXT NOT NULL,
    side TEXT NOT NULL,
    leg TEXT,
    action TEXT NOT NULL,
    purpose TEXT NOT NULL,
    intent_qty INTEGER NOT NULL,
    filled_qty INTEGER NOT NULL,
    limit_price TEXT,
    avg_price TEXT NOT NULL,
    fees TEXT NOT NULL,
    slippage TEXT NOT NULL,
    status TEXT NOT NULL,
    reason TEXT NOT NULL,
    latency_ms INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS fills (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id TEXT NOT NULL,
    venue TEXT NOT NULL,
    market_id TEXT NOT NULL,
    side TEXT NOT NULL,
    price TEXT NOT NULL,
    qty INTEGER NOT NULL,
    fee TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS position_legs (
    position_id TEXT NOT NULL,
    leg TEXT NOT NULL,
    venue TEXT NOT NULL,
    market_id TEXT NOT NULL,
    token TEXT,
    side TEXT NOT NULL,
    qty INTEGER NOT NULL,
    cost TEXT NOT NULL,
    fees TEXT NOT NULL,
    mark_price TEXT,
    marked_at TEXT,
    close_time TEXT,
    title TEXT,
    PRIMARY KEY (position_id, leg)
);

CREATE TABLE IF NOT EXISTS recovery_actions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    position_id TEXT NOT NULL,
    trade_id TEXT,
    attempt INTEGER NOT NULL,
    action TEXT NOT NULL,
    outcome TEXT NOT NULL,
    qty INTEGER NOT NULL,
    filled_qty INTEGER NOT NULL,
    realized_pnl TEXT NOT NULL,
    reason TEXT NOT NULL,
    details_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS equity_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,
    session_id TEXT,
    cash TEXT NOT NULL,
    invested TEXT NOT NULL,
    market_value TEXT NOT NULL,
    equity TEXT NOT NULL,
    realized_pnl TEXT NOT NULL,
    unrealized_pnl TEXT NOT NULL,
    drawdown TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_orders_trade ON orders(trade_id);
CREATE INDEX IF NOT EXISTS idx_fills_order ON fills(order_id);
CREATE INDEX IF NOT EXISTS idx_recovery_position ON recovery_actions(position_id);
"""

# (table, column, SQL type/default) added to pre-existing tables.
COLUMN_MIGRATIONS = [
    ("scans", "session_id", "TEXT"),
    ("scans", "discovery_json", "TEXT NOT NULL DEFAULT '{}'"),
    ("scans", "review_matches", "INTEGER NOT NULL DEFAULT 0"),
    ("scans", "executed", "INTEGER NOT NULL DEFAULT 0"),
    ("scans", "rejected", "INTEGER NOT NULL DEFAULT 0"),
    ("scans", "complete", "INTEGER NOT NULL DEFAULT 0"),
    ("matches", "polarity", "TEXT NOT NULL DEFAULT 'same'"),
    ("opportunities", "fees_total", "TEXT NOT NULL DEFAULT '0'"),
    ("opportunities", "slippage_cost", "TEXT NOT NULL DEFAULT '0'"),
    ("opportunities", "available_liquidity", "INTEGER NOT NULL DEFAULT 0"),
    ("opportunities", "max_spread", "TEXT"),
    ("trades", "idempotency_key", "TEXT"),
    ("trades", "position_id", "TEXT"),
    ("trades", "session_id", "TEXT"),
    ("positions", "trade_id", "TEXT"),
    ("positions", "polarity", "TEXT NOT NULL DEFAULT 'same'"),
    ("positions", "hedged_qty", "INTEGER NOT NULL DEFAULT 0"),
    ("positions", "unhedged_qty", "INTEGER NOT NULL DEFAULT 0"),
    ("positions", "cost_basis", "TEXT NOT NULL DEFAULT '0'"),
    ("positions", "market_value", "TEXT NOT NULL DEFAULT '0'"),
    ("positions", "fees", "TEXT NOT NULL DEFAULT '0'"),
    ("positions", "recovery_status", "TEXT"),
    ("positions", "recovery_deadline", "TEXT"),
    ("positions", "updated_at", "TEXT"),
]

POST_MIGRATION_SQL = [
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_trades_idem ON trades(idempotency_key)",
    "CREATE INDEX IF NOT EXISTS idx_trades_opp ON trades(opportunity_id)",
]
