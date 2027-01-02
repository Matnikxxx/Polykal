"""One bounded paper session: scan until the timer, a stop file or a signal."""
from __future__ import annotations

import asyncio
import logging
import signal
import uuid
from contextlib import suppress
from dataclasses import dataclass
from typing import Any

from .config.settings import Settings
from .core.logging_setup import log_event
from .portfolio.metrics import compute_metrics
from .scanner import Scanner

log = logging.getLogger(__name__)

MAX_SESSION_MINUTES = 330  # GitHub-hosted job limit is 360 minutes
MIN_SCAN_INTERVAL_SECONDS = 2


@dataclass
class SessionOutcome:
    session_id: str
    status: str  # completed | cancelled | failed
    reason: str
    scans: int
    summary: dict[str, Any]


def validate_session_inputs(minutes: float, interval: float) -> None:
    if not 1 <= minutes <= MAX_SESSION_MINUTES:
        raise ValueError(f"Session minutes must be 1..{MAX_SESSION_MINUTES}; got {minutes}")
    if interval < MIN_SCAN_INTERVAL_SECONDS:
        raise ValueError(
            f"Scan interval must be >= {MIN_SCAN_INTERVAL_SECONDS}s; got {interval}"
        )


def apply_high_water_reset(settings: Settings, repo, equity) -> bool:
    """Restart the drawdown peak from `equity`, once per risk.high_water_reset value."""
    reset = settings.risk.high_water_reset
    if not reset or repo.get_kv("high_water_reset") == reset:
        return False
    repo.set_kv("high_water_mark", str(equity))
    repo.set_kv("high_water_reset", reset)
    log.warning("Drawdown peak reset to %s (high_water_reset=%s)", equity, reset)
    return True


async def run_session(
    settings: Settings,
    minutes: float,
    interval: float,
    run_id: str | None = None,
    session_id: str | None = None,
    scanner: Scanner | None = None,
    install_signals: bool = True,
) -> SessionOutcome:
    validate_session_inputs(minutes, interval)
    settings.runtime.scan_interval_seconds = int(interval)
    session_id = session_id or f"session-{run_id or uuid.uuid4().hex[:12]}"
    scanner = scanner or Scanner(settings, session_id=session_id)
    scanner.session_id = session_id
    repo = scanner.repository

    start_equity = scanner.portfolio.valuation()["equity"]
    apply_high_water_reset(settings, repo, start_equity)
    stale = repo.start_session(
        session_id, run_id, minutes, interval, start_equity,
        {
            "min_net_edge_pct": str(settings.arbitrage.min_net_edge_pct),
            "recovery_policy": settings.recovery.policy,
            "max_capital_per_opportunity": str(settings.risk.max_capital_per_opportunity),
        },
    )
    if stale:
        log.warning("Marked %d previous session(s) as interrupted", stale)

    cancelled = {"signal": None}

    def _on_signal(sig_name: str) -> None:
        if cancelled["signal"] is None:
            log.warning("%s received: finishing the current step and saving state", sig_name)
        cancelled["signal"] = sig_name
        scanner.request_stop()

    if install_signals:
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            with suppress(NotImplementedError, RuntimeError):
                loop.add_signal_handler(sig, _on_signal, sig.name)

    async def _timer() -> None:
        await asyncio.sleep(minutes * 60)
        log.info("Session timer reached %s minutes; stopping", minutes)
        scanner.request_stop()

    log_event(
        log, logging.INFO,
        f"Paper session {session_id} started: {minutes}m, scan every {interval}s",
        component="session", session_id=session_id, run_id=run_id,
    )

    timer = asyncio.create_task(_timer())
    status, reason = "completed", "timer"
    try:
        loop_reason = await scanner.run(once=False)
        if cancelled["signal"]:
            status, reason = "cancelled", f"Cancelled by {cancelled['signal']}"
        elif loop_reason == "stop_file":
            reason = "Safe-stop file"
        elif timer.done():
            reason = f"Session duration of {minutes} minutes reached"
        else:
            reason = loop_reason
    except asyncio.CancelledError:
        status, reason = "cancelled", "Task cancelled"
        raise
    except Exception as exc:
        status, reason = "failed", f"{type(exc).__name__}: {exc}"
        log.exception("Session failed")
        raise
    finally:
        timer.cancel()
        with suppress(asyncio.CancelledError):
            await timer
        value = scanner.portfolio.snapshot(session_id)
        repo.finish_session(session_id, status, reason, value["equity"])
        cx = repo.db.connect()
        try:
            summary = compute_metrics(cx)
            scans = cx.execute(
                "SELECT COUNT(*) FROM scans WHERE session_id = ?", (session_id,)
            ).fetchone()[0]
        finally:
            cx.close()
        log_event(
            log, logging.INFO,
            f"Session {session_id} {status} ({reason}): scans={scans} "
            f"equity={summary['equity']:.2f} realized={summary['realized_pnl']:.2f} "
            f"unrealized={summary['unrealized_pnl']:.2f} trades={summary['executed_trades']}",
            component="session",
            session_id=session_id,
            status=status,
            **{k: str(v) for k, v in summary.items() if k != "platforms"},
        )

    return SessionOutcome(session_id, status, reason, scans, summary)
