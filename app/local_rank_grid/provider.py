"""One HTTP attempt per call; the grid scheduler, not key rotation, owns retries."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone

import httpx

from app.core.config import Settings
from app.integrations.serpapi import (
    SerpApiHttpError, SerpApiInvalidResponse, SerpApiKeysUnavailable, SerpApiKeyState,
    SerpApiTransportError, configured_serpapi_keys, execute_serpapi_get,
)
from app.jobs_v22.circuit_breaker import RedisCircuitBreaker
from app.jobs_v22.errors import ProviderCircuitOpen
from app.jobs_v22.serp_market_stage import _BoundedHttpClient
from app.local_rank_grid.config import CONFIG
from app.local_rank_grid.models import RETRYABLE, Failure


class _GridHttpClient(_BoundedHttpClient):
    """Preserve HTTP status even for a non-JSON upstream gateway error."""

    async def get(self, url, **kwargs):
        response = await super().get(url, **kwargs)
        if 500 <= response.status_code < 600:
            return httpx.Response(response.status_code, json={})
        return response


class GridProvider:
    def __init__(self, settings: Settings, *, breaker: RedisCircuitBreaker | None = None, client_factory=None):
        self.keys = configured_serpapi_keys(settings.SERPAPI_KEY, settings.SERPAPI_KEY_SECONDARY,
                                            settings.SERPAPI_KEY_TERTIARY)
        self.state = SerpApiKeyState()
        self.url = settings.SERPAPI_BASE_URL
        self.limit = settings.V22_SERP_MARKET_MAX_RESPONSE_BYTES
        self.timeout = settings.V22_SERP_MARKET_TOTAL_TIMEOUT_SECONDS
        self.breaker = breaker
        self.client_factory = client_factory or (lambda: httpx.AsyncClient(
            timeout=httpx.Timeout(settings.V22_SERP_MARKET_READ_TIMEOUT_SECONDS,
                                  connect=settings.V22_SERP_MARKET_CONNECT_TIMEOUT_SECONDS),
            trust_env=False, follow_redirects=False,
        ))

    async def search(
        self, params: dict[str, str], before: Callable[[], Awaitable[None]],
    ) -> tuple[dict | None, Failure | None]:
        if self.breaker is None:
            return await self._one_attempt(params, before)
        try:
            permit = await self.breaker.before_call("serpapi", f"search:{CONFIG.engine}",
                                                   now=datetime.now(timezone.utc))
        except ProviderCircuitOpen:
            return None, "circuit_open"
        payload, error = await self._one_attempt(params, before)
        if error is None:
            await self.breaker.record_success(permit)
        else:
            # Key-level failures use the slot circuit, not a global credential ban.
            await self.breaker.record_failure(permit, now=datetime.now(timezone.utc),
                                              eligible=error in RETRYABLE and error != "rate_limited")
        return payload, error

    async def _one_attempt(
        self, params: dict[str, str], before: Callable[[], Awaitable[None]],
    ) -> tuple[dict | None, Failure | None]:
        permit = None
        kind = None

        async def available(fingerprint):
            nonlocal permit
            if self.breaker is None:
                return True
            if permit is not None:
                return False  # Don't consume unused half-open probes.
            try:
                permit = await self.breaker.before_call(
                    f"serpapi-key:{fingerprint}", f"search:{CONFIG.engine}", now=datetime.now(timezone.utc))
                return True
            except ProviderCircuitOpen:
                return False

        async def attempted(slot, fingerprint, failure):
            nonlocal kind
            kind = failure
            if self.breaker is None or permit is None:
                return
            if not failure:
                await self.breaker.record_success(permit)
            else:
                immediate = failure in {"invalid_or_forbidden", "monthly_quota_exhausted", "rate_limited"}
                await self.breaker.record_failure(
                    permit, now=datetime.now(timezone.utc), immediate=immediate, failure_threshold=3,
                    eligible=immediate or failure == "transport" or failure.startswith("http_5"),
                )

        try:
            async with self.client_factory() as client, asyncio.timeout(self.timeout):
                response = await execute_serpapi_get(
                    _GridHttpClient(client, max_response_bytes=self.limit), params, keys=self.keys,
                    base_url=self.url, state=self.state, max_attempts=1, key_available=available,
                    before_attempt=lambda *_: before(), after_attempt=attempted,
                )
            return response.payload, None
        except SerpApiKeysUnavailable:
            if kind == "rate_limited":
                return None, "rate_limited"
            if kind == "monthly_quota_exhausted":
                return None, "quota_exhausted"
            return None, "rejected" if kind else "circuit_open"
        except SerpApiHttpError as exc:
            return None, "server_error" if 500 <= exc.status_code < 600 else "rejected"
        except SerpApiInvalidResponse:
            return None, "invalid_response"
        except SerpApiTransportError as exc:
            if isinstance(exc.__cause__, (httpx.TimeoutException, TimeoutError)):
                return None, "timeout"
            if isinstance(exc.__cause__, (httpx.NetworkError, ConnectionError)):
                return None, "connection"
            return None, "invalid_response"
        except TimeoutError:
            await attempted(None, None, "transport")
            return None, "timeout"
