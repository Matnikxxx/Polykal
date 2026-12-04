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