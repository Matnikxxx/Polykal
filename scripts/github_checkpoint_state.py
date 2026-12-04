from __future__ import annotations

import os
import sqlite3
import sys
import zipfile
from datetime import datetime, timezone
from pathlib import Path

DB_PATH = Path(os.getenv("POLYKAL_DB_PATH", "data/polykal.db"))
ARTIFACT_DIR = Path("artifacts")
STATE_ZIP = ARTIFACT_DIR / "polykal-state.zip"


def main() -> None:
    ARTIFACT_DIR.mkdir(parents=True, exist_ok=True)

    if not DB_PATH.exists():
        raise RuntimeError(f"Database does not exist: {DB_PATH}")

    connection = sqlite3.connect(DB_PATH)
    try:
        result = connection.execute("PRAGMA integrity_check").fetchone()[0]
        if result != "ok":
            raise RuntimeError(f"SQLite integrity_check failed: {result}")

        connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        connection.commit()
    finally:
        connection.close()

    with zipfile.ZipFile(
        STATE_ZIP,
        mode="w",
        compression=zipfile.ZIP_DEFLATED,
        compresslevel=6,
    ) as archive:
        archive.write(DB_PATH, "polykal.db")

        meta = (
            f"created_at={datetime.now(timezone.utc).isoformat()}\n"
            "paper_only=true\n"
            "contains=sqlite_state\n"
        )
        archive.writestr("metadata.txt", meta)

    print(f"State checkpoint written: {STATE_ZIP}")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"State checkpoint failed: {exc}", file=sys.stderr)
        sys.exit(1)