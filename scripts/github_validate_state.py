from __future__ import annotations

import os
import sqlite3
import sys
from pathlib import Path

DB_PATH = Path(os.getenv("POLYKAL_DB_PATH", "data/polykal.db"))


def main() -> None:
    if not DB_PATH.exists():
        raise RuntimeError(f"Database does not exist: {DB_PATH}")

    connection = sqlite3.connect(DB_PATH)
    try:
        result = connection.execute("PRAGMA integrity_check").fetchone()[0]
        if result != "ok":
            raise RuntimeError(f"SQLite integrity check failed: {result}")

        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("PRAGMA synchronous=FULL")

        mode = connection.execute(
            "SELECT value FROM system_kv WHERE key='paper_stop'"
        ).fetchone()
        if mode is None:
            connection.execute(
                """
                INSERT INTO system_kv(key, value, updated_at)
                VALUES('paper_stop', '0', datetime('now'))
                """
            )
            connection.commit()

        print(f"SQLite state validated: {DB_PATH}")
    finally:
        connection.close()


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"State validation failed: {exc}", file=sys.stderr)
        sys.exit(1)