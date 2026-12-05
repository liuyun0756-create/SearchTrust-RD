from decimal import Decimal

import httpx
import pytest

from app.core.config import Settings
from app.integrations.serpapi_quota import (
    ACCOUNT_URL, SerpApiQuotaUnavailable, prospect_search_requirement, remaining_searches,
)


@pytest.fixture
def anyio_backend():
    return "asyncio"


def settings(**overrides):
    return Settings(
        _env_file=None, SERPAPI_KEY="mock-primary", SERPAPI_KEY_SECONDARY="mock-secondary",
        SERPAPI_KEY_TERTIARY="mock-tertiary", **overrides,
    )


@pytest.mark.anyio
async def test_all_three_account_reads_count_and_shared_account_is_not_double_counted():
    responses = {
        "mock-primary": {"account_id": "first", "total_searches_left": 0},
        "mock-secondary": {"account_id": "second", "total_searches_left": 17},
        "mock-tertiary": {"account_id": "third", "total_searches_left": 33},
    }
    calls = []

    def handler(request):
        assert request.method == "GET"
        assert str(request.url.copy_with(query=None)) == ACCOUNT_URL
        key = request.url.params["api_key"]
        calls.append(key)
        return httpx.Response(200, json=responses[key])

    config = settings(V22_CUSTOMER_GBP_REVIEWS_ENABLED=True)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        assert await remaining_searches(config, client) == prospect_search_requirement(config, 3) == 50
        assert len(calls) == 3 and set(calls) == set(responses)
        responses["mock-tertiary"]["account_id"] = "second"
        assert await remaining_searches(config, client) == 17


@pytest.mark.anyio
async def test_auth_rejections_contribute_zero_and_unknown_allowance_fails_closed():
    async def handler(request):
        key = request.url.params["api_key"]
        if key == "mock-secondary":
            return httpx.Response(401)
        if key == "mock-tertiary":
            return httpx.Response(503, text="mock-tertiary")
        return httpx.Response(200, json={"account_id": "first", "total_searches_left": 70})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(SerpApiQuotaUnavailable, match="allowance could not be checked") as failure:
            await remaining_searches(settings(), client)
    assert "mock" not in str(failure.value)


def test_prospect_threshold_is_configurable_and_rounds_up():
    assert prospect_search_requirement(
        settings(V22_CUSTOMER_GBP_REVIEWS_ENABLED=True, V22_SERPAPI_QUOTA_BUFFER_MULTIPLIER=Decimal("1.6")), 5,
    ) == 60
