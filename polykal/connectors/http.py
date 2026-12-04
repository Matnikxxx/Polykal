from __future__ import annotations

import asyncio
import logging
import random
import time
from collections.abc import Mapping
from typing import Any

import httpx

from ..core.errors import ConnectorError, RateLimitError
from ..core.guard import assert_readonly_request

log = logging.getLogger(__name__)


class AsyncRateLimiter:
    def __init__(self, requests_per_second: float) -> None:
        self.minimum_interval = (
            1.0 / requests_per_second if requests_per_second > 0 else 0.0
        )
        self._last_request = 0.0
        self._lock = asyncio.Lock()

    async def wait(self) -> None:
        async with self._lock:
            now = time.monotonic()
            delay = self.minimum_interval - (now - self._last_request)

            if delay > 0:
                await asyncio.sleep(delay)

            self._last_request = time.monotonic()


class ReadOnlyHttpClient:
    def __init__(
        self,
        venue: str,
        base_url: str,
        requests_per_second: float = 8,
        timeout_seconds: float = 12,
        max_retries: int = 4,
    ) -> None:
        self.venue = venue
        self.base_url = base_url.rstrip("/")
        self.timeout_seconds = timeout_seconds
        self.max_retries = max_retries
        self.rate_limiter = AsyncRateLimiter(requests_per_second)

        self.client = httpx.AsyncClient(
            base_url=self.base_url,
            timeout=httpx.Timeout(timeout_seconds),
            follow_redirects=True,
            headers={
                "Accept": "application/json",
                "User-Agent": "PolyKal-Paper-Scanner/1.0",
            },
        )

    async def request_json(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        json: Any = None,
    ) -> Any:
        method = method.upper()
        assert_readonly_request(method, path)

        last_error: Exception | None = None

        for attempt in range(self.max_retries + 1):
            await self.rate_limiter.wait()

            try:
                response = await self.client.request(
                    method,
                    path,
                    params=params,
                    json=json,
                )

                if response.status_code == 429:
                    retry_after = response.headers.get("Retry-After")
                    delay = (
                        float(retry_after)
                        if retry_after and retry_after.replace(".", "", 1).isdigit()
                        else min(30.0, (2**attempt) + random.random())
                    )

                    if attempt >= self.max_retries:
                        raise RateLimitError(
                            self.venue,
                            "Rate limit exceeded",
                            response.status_code,
                        )

                    await asyncio.sleep(delay)
                    continue

                if response.status_code >= 500:
                    if attempt >= self.max_retries:
                        raise ConnectorError(
                            self.venue,
                            f"Server error {response.status_code}",
                            response.status_code,
                        )

                    await asyncio.sleep(min(30.0, (2**attempt) + random.random()))
                    continue

                response.raise_for_status()
                return response.json()

            except (
                httpx.TimeoutException,
                httpx.NetworkError,
                httpx.RemoteProtocolError,
            ) as exc:
                last_error = exc

                if attempt >= self.max_retries:
                    break

                await asyncio.sleep(min(30.0, (2**attempt) + random.random()))

            except httpx.HTTPStatusError as exc:
                raise ConnectorError(
                    self.venue,
                    f"HTTP {exc.response.status_code}: {exc.response.text[:300]}",
                    exc.response.status_code,
                ) from exc

            except ValueError as exc:
                raise ConnectorError(
                    self.venue,
                    "The server returned invalid JSON",
                ) from exc

        raise ConnectorError(
            self.venue,
            f"Request failed after retries: {last_error}",
        )

    async def get_json(
        self,
        path: str,
        params: Mapping[str, Any] | None = None,
    ) -> Any:
        return await self.request_json("GET", path, params=params)

    async def readonly_post_json(
        self,
        path: str,
        payload: Any,
    ) -> Any:
        return await self.request_json("POST", path, json=payload)

    async def close(self) -> None:
        await self.client.aclose()