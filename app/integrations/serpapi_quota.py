"""Read-only admission check for the shared SerpAPI search allowance."""

from __future__ import annotations

import asyncio
from decimal import Decimal
from math import ceil
from typing import Literal

import httpx

from app.collectors.serp_market_models import SERP_CALLS_PER_QUERY
from app.core.config import Settings
from app.integrations.serpapi import configured_serpapi_keys, install_serpapi_log_safety
from app.jobs_v22.cost_models import OPERATION_LIMITS
from app.local_rank_grid.config import CONFIG as GRID_CONFIG


ACCOUNT_URL = "https://serpapi.com/account.json"
ACCOUNT_TOTAL_TIMEOUT_SECONDS = 5


class SerpApiQuotaUnavailable(RuntimeError):
    pass


def prospect_search_requirement(settings: Settings, query_count: int, grid_business_count: int = 0) -> int:
    # Reserve three preflight lookups, one request per Maps/Search keyword
    # pair, and the established caps for public-profile and review lookups.
    planned = (
        3 + SERP_CALLS_PER_QUERY * query_count
        + OPERATION_LIMITS["serpapi_location"]
        + OPERATION_LIMITS["serpapi_public_profile"]
        + OPERATION_LIMITS["serpapi_customer_public_gbp"]
    )
    if settings.V22_CUSTOMER_GBP_REVIEWS_ENABLED:
        planned += OPERATION_LIMITS["serpapi_customer_gbp_reviews"]
        planned += OPERATION_LIMITS["serpapi_customer_gbp_review_lookup"]
    core = ceil(Decimal(planned) * settings.V22_SERPAPI_QUOTA_BUFFER_MULTIPLIER)
    return core + (GRID_CONFIG.planned_requests(grid_business_count) if settings.V22_LOCAL_GRID_ENABLED else 0)


def grid_admission(available: int, *, first_pass: int) -> Literal["insufficient_quota", "points_only", "with_lookup"]:
    """The optional place lookup must never displace a first attempt at a grid point."""
    if available < first_pass:
        return "insufficient_quota"
    return "with_lookup" if available >= first_pass + 1 else "points_only"


async def remaining_searches(settings: Settings, client: httpx.AsyncClient) -> int:
    keys = configured_serpapi_keys(settings.SERPAPI_KEY, settings.SERPAPI_KEY_SECONDARY, settings.SERPAPI_KEY_TERTIARY)
    if not keys:
        return 0
    install_serpapi_log_safety()

    async def balance(key: str) -> tuple[str, int] | None:
        try:
            response = await client.get(ACCOUNT_URL, params={"api_key": key}, follow_redirects=False)
            if response.status_code in {401, 403}:
                return None
            if response.status_code != 200:
                raise ValueError
            data = response.json()
            account = data["account_id"]
            remaining = data["total_searches_left"]
            if not isinstance(account, str) or not account or type(remaining) is not int or remaining < 0:
                raise ValueError
            return account, remaining
        except (httpx.HTTPError, KeyError, TypeError, ValueError):
            raise SerpApiQuotaUnavailable("SerpAPI search allowance could not be checked.") from None

    try:
        async with asyncio.timeout(ACCOUNT_TOTAL_TIMEOUT_SECONDS):
            results = await asyncio.gather(*(balance(key) for key in keys), return_exceptions=True)
    except TimeoutError:
        raise SerpApiQuotaUnavailable("SerpAPI search allowance could not be checked.") from None

    # Multiple keys can refer to one account. Use one conservative balance
    # per account if snapshots differ due to concurrent use.
    accounts: dict[str, int] = {}
    for result in results:
        if isinstance(result, BaseException):
            raise SerpApiQuotaUnavailable("SerpAPI search allowance could not be checked.") from None
        if result is not None:
            account, balance_left = result
            accounts[account] = min(accounts.get(account, balance_left), balance_left)
    return sum(accounts.values())
