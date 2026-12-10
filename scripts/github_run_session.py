from __future__ import annotations

import asyncio
import logging
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from polykal.config.settings import load_settings  # noqa: E402
from polykal.core.guard import PAPER_BANNER  # noqa: E402
from polykal.core.logging_setup import setup_logging  # noqa: E402
from polykal.session import run_session  # noqa: E402


def _number_env(name: str, default: float) -> float:
    raw = os.getenv(name) or str(default)
    try:
        return float(raw)
    except ValueError:
        raise ValueError(f"{name} must be a number, got {raw!r}") from None


async def main() -> int:
    settings = load_settings()
    setup_logging(settings.runtime.log_level, settings.runtime.log_dir)
    session_log = logging.FileHandler(
        Path(settings.runtime.log_dir) / "session.log", encoding="utf-8"
    )
    session_log.setFormatter(
        logging.Formatter("%(asctime)s %(levelname)-7s %(name)s %(message)s")
    )
    logging.getLogger().addHandler(session_log)

    minutes = _number_env("SESSION_MINUTES", 30)
    interval = _number_env("SCAN_INTERVAL_SECONDS", 60)
    run_id = os.getenv("POLYKAL_RUN_ID") or None
    attempt = os.getenv("GITHUB_RUN_ATTEMPT", "1")

    print(PAPER_BANNER)
    print(
        f"Session: duration={minutes}m scan_interval={interval}s "
        f"min_net_edge={settings.arbitrage.min_net_edge_pct} "
        f"recovery={settings.recovery.policy}"
    )

    outcome = await run_session(
        settings,
        minutes,
        interval,
        run_id=run_id,
        session_id=f"gh-{run_id}-{attempt}" if run_id else None,
    )
    print(f"Paper session {outcome.status}: {outcome.reason} ({outcome.scans} scans)")
    return 0 if outcome.status != "failed" else 1


if __name__ == "__main__":
    try:
        sys.exit(asyncio.run(main()))
    except Exception as exc:
        print(f"Paper session failed: {exc}", file=sys.stderr)
        sys.exit(1)
