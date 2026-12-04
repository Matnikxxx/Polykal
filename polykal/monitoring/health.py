from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from ..core.clock import Clock, SystemClock


@dataclass
class ComponentHealth:
    component: str
    healthy: bool
    last_success: datetime | None = None
    last_failure: datetime | None = None
    message: str = ""
    details: dict[str, Any] = field(default_factory=dict)


class HealthMonitor:
    def __init__(self, clock: Clock | None = None) -> None:
        self.clock = clock or SystemClock()
        self.components: dict[str, ComponentHealth] = {}

    def success(
        self,
        component: str,
        message: str = "OK",
        **details: Any,
    ) -> None:
        current = self.components.get(
            component,
            ComponentHealth(component=component, healthy=True),
        )
        current.healthy = True
        current.last_success = self.clock.now()
        current.message = message
        current.details = details
        self.components[component] = current

    def failure(
        self,
        component: str,
        message: str,
        **details: Any,
    ) -> None:
        current = self.components.get(
            component,
            ComponentHealth(component=component, healthy=False),
        )
        current.healthy = False
        current.last_failure = self.clock.now()
        current.message = message
        current.details = details
        self.components[component] = current

    def snapshot(self) -> list[dict[str, Any]]:
        return [
            {
                "component": item.component,
                "healthy": item.healthy,
                "last_success": (
                    item.last_success.isoformat()
                    if item.last_success
                    else None
                ),
                "last_failure": (
                    item.last_failure.isoformat()
                    if item.last_failure
                    else None
                ),
                "message": item.message,
                "details": item.details,
            }
            for item in self.components.values()
        ]