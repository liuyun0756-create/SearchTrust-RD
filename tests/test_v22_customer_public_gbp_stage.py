from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import hashlib
import json
import logging
from uuid import UUID

import fakeredis.aioredis
import httpx
import pytest

from app.jobs_v22.checkpoints import JobCheckpoints
from app.jobs_v22.cost_ledger import JobCostLedger
from app.jobs_v22.cost_models import PricingCatalog, empty_request_prices
from app.jobs_v22.errors import DeterministicJobError, TransientJobError
from test_v22_competitor_collection_stage import request


JOB_ID = UUID("55555555-5555-4555-8555-555555555555")
NOW = datetime(2026, 9, 14, 8, 0, tzinfo=timezone.utc)


@pytest.fixture
def anyio_backend():
    return "asyncio"


def payload(*, cid="123", website="https://example.test/"):
    return {
        "search_metadata": {"status": "Success", "id": "provider-search"},
        "place_results": {
            "title": "Example Plumbing",
            "website": website,
            "address": "123 Fixture Street, Austin, TX",
            "phone": "+1 512 555 0100",
            "data_id": f"0xabc:0x{int(cid):x}",
            "place_id": "ChIJfixture",
            "cid": cid,
            "service_area": ["Austin", "Round Rock"],
            "service_area_business": True,
        },
    }


def provider_response(value, *, raw=None):
    from app.jobs_v22.customer_public_gbp_stage import CustomerPublicGbpProviderResponse

    body = raw if raw is not None else json.dumps(value, separators=(",", ":")).encode()
    return CustomerPublicGbpProviderResponse(
        payload=value, response_checksum="sha256:" + hashlib.sha256(body).hexdigest())


def ledger(redis):
    prices = empty_request_prices()
    prices["serpapi"] = 100
    return JobCostLedger(redis, prefix="test:v22", job_id=JOB_ID, ttl_seconds=3600,
        pricing=PricingCatalog(request_usd_micros=prices), job_created_at=NOW,
        clock=lambda: NOW)


@pytest.mark.anyio
async def test_collection_rotates_three_keys_accounts_attempts_and_restarts_from_checkpoint(caplog):
    from app.jobs_v22.customer_public_gbp_stage import (
        CheckpointedCustomerPublicGbpStage, SerpApiCustomerPublicGbpProvider)

    calls = []
    success_body = json.dumps(payload(), indent=2).encode()
    def handler(call: httpx.Request):
        calls.append(call)
        key = call.url.params["api_key"]
        if key == "first-secret":
            return httpx.Response(429, json={"error": "rate limited"})
        return httpx.Response(200, content=success_body)
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    provider = SerpApiCustomerPublicGbpProvider(keys=["first-secret", "second-secret", "third-secret"],
        base_url="https://serpapi.example/search", connect_timeout=1, read_timeout=1,
        total_timeout=2, max_response_bytes=100_000, client_factory=lambda: client)
    redis = fakeredis.aioredis.FakeRedis(decode_responses=False)
    checkpoints = JobCheckpoints(redis, prefix="test:v22", ttl_seconds=604800)
    stage = CheckpointedCustomerPublicGbpStage(provider, clock=lambda: NOW)
    with caplog.at_level(logging.INFO):
        first = await stage.collect(job_id=JOB_ID, request=request(),
            submitted_at=NOW - timedelta(minutes=1), checkpoints=checkpoints,
            cost_ledger=ledger(redis))
    second = await CheckpointedCustomerPublicGbpStage(provider,
        clock=lambda: (_ for _ in ()).throw(AssertionError("checkpoint restart called clock"))).collect(
            job_id=JOB_ID, request=request(), submitted_at=NOW - timedelta(minutes=1),
            checkpoints=checkpoints, cost_ledger=ledger(redis))

    assert first == second
    assert first.snapshot.health_status == "healthy"
    assert first.snapshot.identity_match_status == "matched"
    assert first.snapshot.expires_at == NOW + timedelta(days=30)
    assert first.snapshot.response_checksum == "sha256:" + hashlib.sha256(success_body).hexdigest()
    assert first.snapshot.record.observed_public_gbp_url is None
    assert first.reference.entity_keys[0].kind == "cid"
    assert first.reference.entity_keys[0].value == "123"
    assert len(calls) == 2
    assert "first-secret" not in caplog.text and "second-secret" not in caplog.text
    state = await ledger(redis).state()
    assert [claim.operation for claim in state.claims] == [
        "serpapi_customer_public_gbp", "serpapi_customer_public_gbp"]
    assert [claim.outcome for claim in state.claims] == ["failure", "success"]
    await client.aclose()


@pytest.mark.anyio
@pytest.mark.parametrize("mode", ["oversized", "timeout", "compressed"])
async def test_transport_is_byte_and_total_timeout_bounded(mode):
    from app.jobs_v22.customer_public_gbp_stage import (
        CheckpointedCustomerPublicGbpStage, SerpApiCustomerPublicGbpProvider)

    async def handler(call: httpx.Request):
        if mode == "timeout":
            await asyncio.sleep(.05)
        return httpx.Response(200, content=b"{" + b"x" * 1000 + b"}",
            headers={"content-encoding": "gzip"} if mode == "compressed" else None)
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    provider = SerpApiCustomerPublicGbpProvider(keys=["fixture-key"],
        base_url="https://serpapi.example/search", connect_timeout=1, read_timeout=1,
        total_timeout=.01 if mode == "timeout" else 2,
        max_response_bytes=10_000 if mode == "compressed" else 100,
        client_factory=lambda: client)
    stage = CheckpointedCustomerPublicGbpStage(provider, clock=lambda: NOW)
    redis = fakeredis.aioredis.FakeRedis()
    with pytest.raises(TransientJobError) as raised:
        await stage.collect(job_id=JOB_ID, request=request(), submitted_at=NOW,
            checkpoints=JobCheckpoints(redis, prefix="test:v22", ttl_seconds=3600),
            cost_ledger=ledger(redis))
    assert raised.value.error_code == "V22_CUSTOMER_PUBLIC_GBP_UNAVAILABLE"
    assert [claim.outcome for claim in (await ledger(redis).state()).claims] == ["failure"]
    await client.aclose()


@pytest.mark.anyio
@pytest.mark.parametrize("response", [
    {"place_results": "bad"}, payload(cid="999"), payload(website="https://wrong.test/")])
async def test_malformed_or_identity_mismatched_result_fails_closed(response):
    from app.jobs_v22.customer_public_gbp_stage import CheckpointedCustomerPublicGbpStage
    class Provider:
        async def request(self, params, *, before_attempt, after_attempt):
            await before_attempt(1, "fingerprint")
            await after_attempt(1, "fingerprint", None)
            return provider_response(response)
    with pytest.raises(DeterministicJobError) as raised:
        await CheckpointedCustomerPublicGbpStage(Provider(), clock=lambda: NOW).collect(
            job_id=JOB_ID, request=request(), submitted_at=NOW,
            checkpoints=JobCheckpoints(fakeredis.aioredis.FakeRedis(), prefix="test:v22", ttl_seconds=3600))
    assert raised.value.error_code == "V22_CUSTOMER_PUBLIC_GBP_IDENTITY_INVALID"


@pytest.mark.anyio
@pytest.mark.parametrize("key", ["place_id", "data_id", "cid"])
@pytest.mark.parametrize("padding", [" ", "\t"])
async def test_provider_strong_ids_with_padding_are_rejected_without_normalization(key, padding):
    from app.jobs_v22.customer_public_gbp_stage import CheckpointedCustomerPublicGbpStage

    response = payload()
    response["place_results"][key] = padding + response["place_results"][key]

    class Provider:
        async def request(self, params, *, before_attempt, after_attempt):
            return provider_response(response)

    with pytest.raises(DeterministicJobError) as raised:
        await CheckpointedCustomerPublicGbpStage(Provider(), clock=lambda: NOW).collect(
            job_id=JOB_ID, request=request(), submitted_at=NOW,
            checkpoints=JobCheckpoints(fakeredis.aioredis.FakeRedis(),
                prefix="test:v22", ttl_seconds=3600))
    assert raised.value.error_code == "V22_CUSTOMER_PUBLIC_GBP_IDENTITY_INVALID"


@pytest.mark.anyio
async def test_provider_strong_id_comparison_is_exact_not_numeric_equivalence():
    from app.jobs_v22.customer_public_gbp_stage import CheckpointedCustomerPublicGbpStage

    response = payload(cid="0123")

    class Provider:
        async def request(self, params, *, before_attempt, after_attempt):
            return provider_response(response)

    with pytest.raises(DeterministicJobError) as raised:
        await CheckpointedCustomerPublicGbpStage(Provider(), clock=lambda: NOW).collect(
            job_id=JOB_ID, request=request(), submitted_at=NOW,
            checkpoints=JobCheckpoints(fakeredis.aioredis.FakeRedis(),
                prefix="test:v22", ttl_seconds=3600))
    assert raised.value.error_code == "V22_CUSTOMER_PUBLIC_GBP_IDENTITY_INVALID"


@pytest.mark.anyio
async def test_provider_observation_text_and_real_google_url_are_preserved_exactly():
    from app.jobs_v22.customer_public_gbp_stage import CheckpointedCustomerPublicGbpStage

    response = payload()
    response["place_results"]["address"] = " 123 Fixture Street, Austin, TX "
    response["place_results"]["place_url"] = "https://www.google.com/maps?cid=123"

    class Provider:
        async def request(self, params, *, before_attempt, after_attempt):
            return provider_response(response)

    result = await CheckpointedCustomerPublicGbpStage(Provider(), clock=lambda: NOW).collect(
        job_id=JOB_ID, request=request(), submitted_at=NOW,
        checkpoints=JobCheckpoints(fakeredis.aioredis.FakeRedis(),
            prefix="test:v22", ttl_seconds=3600))
    assert result.snapshot.record.fields.address.value == " 123 Fixture Street, Austin, TX "
    assert str(result.snapshot.record.observed_public_gbp_url) == "https://www.google.com/maps?cid=123"


@pytest.mark.anyio
async def test_provider_non_google_observed_url_fails_closed():
    from app.jobs_v22.customer_public_gbp_stage import CheckpointedCustomerPublicGbpStage

    response = payload()
    response["place_results"]["link"] = "https://attacker.example/maps?cid=123"

    class Provider:
        async def request(self, params, *, before_attempt, after_attempt):
            return provider_response(response)

    with pytest.raises(DeterministicJobError):
        await CheckpointedCustomerPublicGbpStage(Provider(), clock=lambda: NOW).collect(
            job_id=JOB_ID, request=request(), submitted_at=NOW,
            checkpoints=JobCheckpoints(fakeredis.aioredis.FakeRedis(),
                prefix="test:v22", ttl_seconds=3600))


@pytest.mark.anyio
async def test_collection_checkpoint_envelope_rejects_nested_forgery():
    from app.jobs_v22.customer_public_gbp_stage import CheckpointedCustomerPublicGbpStage

    response = payload()

    class Provider:
        async def request(self, params, *, before_attempt, after_attempt):
            return provider_response(response)

    redis = fakeredis.aioredis.FakeRedis()
    checkpoints = JobCheckpoints(redis, prefix="test:v22:checkpoint", ttl_seconds=3600)
    await CheckpointedCustomerPublicGbpStage(Provider(), clock=lambda: NOW).collect(
        job_id=JOB_ID, request=request(), submitted_at=NOW, checkpoints=checkpoints)
    keys = [key async for key in redis.scan_iter()]
    assert len(keys) == 1
    envelope = json.loads(await redis.get(keys[0]))
    assert set(envelope) == {"schema_version", "stage_version", "job_id", "input_digest",
        "result_checksum", "result"}
    envelope["result"]["snapshot"]["record"]["fields"]["business_name"]["value"] = "Forged"
    await redis.set(keys[0], json.dumps(envelope))

    class ForbiddenProvider:
        async def request(self, *args, **kwargs):
            raise AssertionError("forged checkpoint must fail before provider")

    with pytest.raises(DeterministicJobError) as raised:
        await CheckpointedCustomerPublicGbpStage(ForbiddenProvider(), clock=lambda: NOW).collect(
            job_id=JOB_ID, request=request(), submitted_at=NOW, checkpoints=checkpoints)
    assert raised.value.error_code == "V22_CUSTOMER_PUBLIC_GBP_CHECKPOINT_INVALID"


@pytest.mark.anyio
async def test_missing_confirmed_strong_id_fails_before_provider_and_logs_no_secret(caplog):
    from app.jobs_v22.customer_public_gbp_stage import CheckpointedCustomerPublicGbpStage
    analyze = request()
    analyze.business_identity.public_gbp_url = "https://www.google.com/maps/place/Example"
    class Provider:
        async def request(self, *args, **kwargs):
            raise AssertionError("provider must not be called")
    with caplog.at_level(logging.DEBUG), pytest.raises(DeterministicJobError) as raised:
        await CheckpointedCustomerPublicGbpStage(Provider(), clock=lambda: NOW).collect(
            job_id=JOB_ID, request=analyze, submitted_at=NOW,
            checkpoints=JobCheckpoints(fakeredis.aioredis.FakeRedis(), prefix="test:v22", ttl_seconds=3600))
    assert raised.value.error_code == "V22_CUSTOMER_PUBLIC_GBP_IDENTITY_INVALID"
    assert "api_key" not in caplog.text and "fixture-key" not in caplog.text


@pytest.mark.anyio
async def test_same_cid_different_website_logs_only_the_closed_reason_and_job_suffix(caplog):
    from app.jobs_v22.customer_public_gbp_stage import CheckpointedCustomerPublicGbpStage

    class Provider:
        async def request(self, params, *, before_attempt, after_attempt):
            await before_attempt(1, "fingerprint")
            await after_attempt(1, "fingerprint", None)
            return provider_response(payload(website="https://different.example.test/"))

    with pytest.raises(DeterministicJobError) as failure:
        await CheckpointedCustomerPublicGbpStage(Provider(), clock=lambda: NOW).collect(
            job_id=JOB_ID, request=request(), submitted_at=NOW,
            checkpoints=JobCheckpoints(fakeredis.aioredis.FakeRedis(), prefix="test:v22", ttl_seconds=3600))
    assert failure.value.error_code == "V22_CUSTOMER_PUBLIC_GBP_IDENTITY_INVALID"
    assert [r.getMessage() for r in caplog.records if r.getMessage().startswith("public_gbp_validation_failed")] == [
        f"public_gbp_validation_failed job_id_suffix={str(JOB_ID)[-8:]} status=mismatch reasons=website_domain_conflict"]
    assert "different.example.test" not in caplog.text
