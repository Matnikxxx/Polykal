from __future__ import annotations

from .errors import LiveTradingForbidden

PAPER_BANNER = "PAPER TRADING ONLY - NO REAL MONEY - NO LIVE ORDERS"

_ALLOWED_WRITE_PATHS = {"/books"}  # Polymarket read-only batch book lookup


def assert_paper_only(mode: str) -> None:
    if mode != "paper":
        raise LiveTradingForbidden(
            f"mode={mode!r} is not supported. This build has no live trading code."
        )


def assert_readonly_request(method: str, path: str) -> None:
    method = method.upper()
    if method == "GET":
        return
    if method == "POST" and path in _ALLOWED_WRITE_PATHS:
        return
    raise LiveTradingForbidden(f"Blocked non-read-only request: {method} {path}")