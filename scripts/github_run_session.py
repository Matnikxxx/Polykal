from __future__ import annotations

import asyncio
import os
import signal
import sys
from pathlib import Path

from polykal.config.settings import load_settings
from polykal.scanner import Scanner, install_signal_handlers

import logging

os.makedirs("logs", exist_ok=True)
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)-7s %(name)s %(message)s",
    handlers=[
        logging.StreamHandler(),
        logging.FileHandler("logs/session.log", encoding="utf-8"),
    ],
)
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

PAPER_BANNER = "PAPER TRADING ONLY - NO REAL MONEY - NO LIVE ORDERS"
MAX_SESSION_MINUTES = 60
MIN_SCAN_INTERVAL_SECONDS = 30


def _int_env(name: str, default: int) -> int:
    raw = os.getenv(name, str(default))
    try:
        return int(raw)
    except ValueError:
        raise ValueError(f"{name} must be an integer, got {raw!r}")


async def main() -> None:
    session_minutes = _int_env("SESSION_MINUTES", 30)
    scan_interval = _int_env("SCAN_INTERVAL_SECONDS", 60)

    if session_minutes < 1:
        raise ValueError("SESSION_MINUTES must be at least 1")
    if session_minutes > MAX_SESSION_MINUTES:
        raise ValueError(
            f"SESSION_MINUTES must be <= {MAX_SESSION_MINUTES}; got {session_minutes}"
        )
    if scan_interval < MIN_SCAN_INTERVAL_SECONDS:
        raise ValueError(
            f"SCAN_INTERVAL_SECONDS must be >= {MIN_SCAN_INTERVAL_SECONDS}; got {scan_interval}"
        )

    settings = load_settings()

    # Override runtime scan interval without editing the repository config.
    settings.runtime.scan_interval_seconds = scan_interval

    stop_file = Path(settings.runtime.stop_file)
    stop_file.parent.mkdir(parents=True, exist_ok=True)
    if stop_file.exists():
        stop_file.unlink()

    scanner = Scanner(settings)
    install_signal_handlers(scanner)

    loop = asyncio.get_running_loop()

    def request_stop() -> None:
        print("Stop requested. Scanner will finish the current scan and exit safely.")
        scanner.request_stop()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, request_stop)
        except NotImplementedError:
            pass

    async def timer() -> None:
        await asyncio.sleep(session_minutes * 60)
        print(f"Session timer reached {session_minutes} minutes. Stopping safely.")
        scanner.request_stop()

    print("=" * len(PAPER_BANNER))
    print(PAPER_BANNER)
    print("=" * len(PAPER_BANNER))
    print(
        f"GitHub Actions paper session started: "
        f"duration={session_minutes}m scan_interval={scan_interval}s"
    )

    timer_task = asyncio.create_task(timer())
    try:
        await scanner.run(once=False)
    finally:
        timer_task.cancel()
        try:
            await timer_task
        except asyncio.CancelledError:
            pass
        print("GitHub Actions paper session ended safely.")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except Exception as exc:
        print(f"Paper session failed: {exc}", file=sys.stderr)
        sys.exit(1)