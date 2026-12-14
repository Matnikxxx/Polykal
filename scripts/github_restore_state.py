from __future__ import annotations

import io
import json
import os
import sqlite3
import sys
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

DB_PATH = Path(os.getenv("POLYKAL_DB_PATH", "data/polykal.db"))
STATE_ZIP_NAME = "polykal-state.zip"
STATE_ARTIFACT = "polykal-state"


def api_get(url: str, token: str) -> dict:
    request = urllib.request.Request(
        url,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "polykal-paper-session",
        },
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.loads(response.read().decode("utf-8"))


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None  # surface the 302 so we can follow it without the token


def download(url: str, token: str) -> bytes:
    """GitHub answers with a 302 to a pre-signed storage URL. urllib would
    forward the Authorization header there, which storage rejects (401)."""
    request = urllib.request.Request(
        url,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "polykal-paper-session",
        },
    )
    opener = urllib.request.build_opener(_NoRedirect)
    try:
        with opener.open(request, timeout=60) as response:
            return response.read()
    except urllib.error.HTTPError as exc:
        location = exc.headers.get("Location")
        if exc.code not in (301, 302, 303, 307, 308) or not location:
            raise
    signed = urllib.request.Request(
        location, headers={"User-Agent": "polykal-paper-session"}
    )
    with urllib.request.urlopen(signed, timeout=60) as response:
        return response.read()


def validate_sqlite(path: Path) -> None:
    connection = sqlite3.connect(path)
    try:
        row = connection.execute("PRAGMA integrity_check").fetchone()
        result = row[0] if row else "missing"
        if result != "ok":
            raise RuntimeError(f"SQLite integrity_check failed: {result}")

        required_tables = {
            "system_kv",
            "scans",
            "markets",
            "matches",
            "opportunities",
            "trades",
            "positions",
            "ledger",
            "risk_decisions",
            "system_events",
        }
        rows = connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()
        present = {row[0] for row in rows}
        missing = sorted(required_tables - present)
        if missing:
            raise RuntimeError(f"Restored DB is missing tables: {missing}")
    finally:
        connection.close()


def restore_artifact(artifact: dict, token: str) -> None:
    zip_bytes = download(artifact["archive_download_url"], token)

    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as outer:
        names = outer.namelist()
        if STATE_ZIP_NAME not in names:
            raise RuntimeError(
                f"Artifact did not contain {STATE_ZIP_NAME}; files={names}"
            )
        inner_bytes = outer.read(STATE_ZIP_NAME)

    with zipfile.ZipFile(io.BytesIO(inner_bytes)) as inner:
        members = inner.namelist()
        if "polykal.db" not in members:
            raise RuntimeError(f"State zip missing polykal.db; files={members}")
        DB_PATH.parent.mkdir(parents=True, exist_ok=True)
        temp = DB_PATH.with_suffix(".restored.tmp")
        temp.write_bytes(inner.read("polykal.db"))
        try:
            validate_sqlite(temp)
        except Exception:
            temp.unlink(missing_ok=True)
            raise
        temp.replace(DB_PATH)  # atomic rename


def main() -> None:
    token = os.getenv("GITHUB_TOKEN")
    repository = os.getenv("GITHUB_REPOSITORY")
    current_run_id = os.getenv("GITHUB_RUN_ID")

    if not token or not repository:
        print("No GitHub token or repository context. Skipping restore.")
        return

    artifacts_url = (
        f"https://api.github.com/repos/{repository}/actions/artifacts"
        f"?name={STATE_ARTIFACT}&per_page=100"
    )
    payload = api_get(artifacts_url, token)
    artifacts = payload.get("artifacts", [])

    candidates = [
        item
        for item in artifacts
        if item.get("name") == STATE_ARTIFACT
        and not item.get("expired", False)
        and str((item.get("workflow_run") or {}).get("id", "")) != str(current_run_id)  # null once the run is deleted
    ]

    if not candidates:
        print("No previous polykal-state artifact found. Starting fresh.")
        return

    candidates.sort(key=lambda item: item.get("created_at", ""), reverse=True)
    errors: list[str] = []

    # Newest first; fall back to an older checkpoint if one is corrupt.
    for artifact in candidates[:5]:
        print(
            "Restoring state artifact "
            f"id={artifact.get('id')} created_at={artifact.get('created_at')}"
        )
        try:
            restore_artifact(artifact, token)
            break
        except Exception as exc:
            errors.append(f"{artifact.get('id')}: {exc}")
            print(f"  rejected: {exc}", file=sys.stderr)
    else:
        raise RuntimeError(f"No valid state artifact could be restored: {errors}")

    print(f"Restored SQLite state to {DB_PATH}")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"State restore failed: {exc}", file=sys.stderr)
        sys.exit(1)