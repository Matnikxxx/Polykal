from __future__ import annotations


class PolyKalError(Exception):
    """Base error."""


class ConfigError(PolyKalError):
    pass


class ConnectorError(PolyKalError):
    def __init__(self, venue: str, message: str, status: int | None = None) -> None:
        super().__init__(f"[{venue}] {message}")
        self.venue = venue
        self.status = status


class RateLimitError(ConnectorError):
    pass


class ValidationError(PolyKalError):
    pass


class RiskRejected(PolyKalError):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class LiveTradingForbidden(PolyKalError):
    """Raised if anything ever attempts a real order path."""