"""The center lookup is a single, budgeted observation, never a tenth grid point."""

import asyncio
import json
from datetime import timedelta
from uuid import uuid4

import httpx
import pytest

from app.core.config import settings
from app.jobs_v22.cost_ledger import JobCostLedger
from app.jobs_v22.cost_models import PricingCatalog
from app.jobs_v22.digest import canonical_json_bytes, request_digest
from app.local_rank_grid.center import lookup_claim_id
from app.local_rank_grid.identity import confirmed_profile, remember_profiles
from app.local_rank_grid.models import LocalRankGridSnapshot
from app.local_rank_grid.stage import PLAN_KEY
from app.preflight_v22.gbp import _normalize_candidate
from test_v22_competitor_models import JOB_ID, NOW, business, discovery_request
from test_v22_local_rank_grid import CENTER, CUSTOMER, Harness, LINES, TEST_KEYS


pytestmark = [pytest.mark.anyio, pytest.mark.parametrize("anyio_backend", ["asyncio"])]
CID, PLACE = CUSTOMER["data_cid"], CUSTOMER["place_id"]


@pytest.fixture(autouse=True)
def enable_grid(monkeypatch):
    monkeypatch.setattr(settings, "V22_LOCAL_GRID_ENABLED", True)


@pytest.mark.parametrize("suffix,selector", [
    (f"?cid={CID}", {"data_cid": CID}),
    (f"/search/?api=1&query_place_id={PLACE}", {"place_id": PLACE}),
    (f"?cid={CID}&place_id={PLACE}", {"place_id": PLACE}),
    (f"/place/Patriot/data=!4m2!3m1!1s{CUSTOMER['data_id']}", {"data_cid": CID}),
])
async def test_expired_profile_uses_one_direct_lookup_then_a_new_job_hits_the_cache(suffix, selector):
    run = Harness(allowance=19)
    identity = dict(business(), public_gbp_url="https://www.google.com/maps" + suffix)
    run.request = discovery_request(local_rank_grid=LINES, business_identity=identity)
    await remember_profiles(run.market_store, [_normalize_candidate(CUSTOMER)],
                            site_url=identity["site_url"], ttl_seconds=86400)
    keys = await run.redis.keys("*:gbp:*")
    assert keys
    for key in keys:
        await run.redis.expire(key, 0)
    assert not (await confirmed_profile(run.market_store, run.request.business_identity)).coordinates

    snap = await run.run(profile=False)
    assert run.lookups == [{"engine": "google_maps", "type": "place", "hl": "en", **selector}]
    assert snap.center.customer == CENTER.customer and snap.center.latitude == CENTER.latitude
    assert snap.center.longitude == CENTER.longitude and snap.distance_check_eligible
    assert snap.center.lookup_attempts == 1 and snap.center.fallback_reason is None
    assert snap.request_count == 19 and sum(p.attempts for b in snap.businesses for p in b.points) == 18
    claims = (await run.ledger.state()).claims
    assert len(claims) == 19 and all(c.operation == "serpapi_rank_grid" for c in claims)
    assert claims[0].claim_id == lookup_claim_id(JOB_ID, snap.input_digest) and claims[0].outcome == "success"
    assert await run.run(profile=False) == snap and len(run.sent) == 18
    for key in keys:
        assert 0 < await run.redis.ttl(key) <= run.market_store.ttl_seconds

    run.ledger = JobCostLedger(run.redis, prefix="grid-test", job_id=uuid4(), ttl_seconds=604800,
                               job_created_at=NOW, pricing=PricingCatalog(), clock=lambda: NOW)
    run.allowance = 18
    second = await run.run(profile=False)
    assert second.snapshot_id != snap.snapshot_id and second.center == CENTER
    assert second.request_count == 18 and len(run.lookups) == 1
    assert len((await run.ledger.state()).claims) == 18


@pytest.mark.parametrize("observed,reason", [
    (dict(CUSTOMER, data_id=None, data_cid="987"), "id_mismatch"),
    (dict(CUSTOMER, cid="987"), "id_mismatch"),
    ({"gps_coordinates": CUSTOMER["gps_coordinates"], "title": CUSTOMER["title"]}, "id_mismatch"),
    (dict(CUSTOMER, gps_coordinates=None), "missing_coordinates"),
    (dict(CUSTOMER, gps_coordinates={"latitude": 91, "longitude": 1}), "missing_coordinates"),
    (dict(CUSTOMER, place_id=TEST_KEYS[1]), "invalid_response"),
])
async def test_unproven_coordinates_are_never_cached_or_used(observed, reason, caplog):
    run = Harness(lines=LINES[:1], detail=lambda: httpx.Response(200, json={"place_results": observed}))
    snap = await run.run(profile=False)
    assert snap.center.center_source == "city" and snap.center.fallback_reason == reason
    assert snap.center.latitude == run.market.market_snapshot.target_point.latitude
    assert snap.center.customer.cid == CID and not snap.distance_check_eligible
    assert len(run.lookups) == snap.center.lookup_attempts == 1
    assert len(run.sent) == 9 and snap.request_count == 10
    assert not await run.redis.keys("*:gbp:*") and run.result.ready_for_confirmation
    assert (await run.ledger.state()).claims[0].outcome == "failure"
    assert not any(key in caplog.text + snap.model_dump_json() for key in TEST_KEYS)


async def test_matching_cid_does_not_override_a_conflicting_confirmed_place_id():
    wrong = dict(CUSTOMER, place_id="ChIJwrongplace")
    run = Harness(detail=lambda: httpx.Response(200, json={"place_results": wrong}))
    run.request = discovery_request(local_rank_grid=LINES, business_identity=dict(
        business(), public_gbp_url=f"https://www.google.com/maps?cid={CID}&query_place_id={PLACE}"))
    snap = await run.run(profile=False)
    assert snap.center.fallback_reason == "id_mismatch" and not snap.distance_check_eligible
    assert snap.center.customer.place_id == PLACE and not await run.redis.keys("*:gbp:*")


@pytest.mark.parametrize("error,reason", [
    (httpx.ConnectError(TEST_KEYS[0]), "connection"),
    (httpx.ReadTimeout(TEST_KEYS[1]), "timeout"),
    (httpx.Response(429, text=TEST_KEYS[2]), "rate_limited"),
    (httpx.Response(503, text=TEST_KEYS[0]), "server_error"),
    (httpx.Response(200, json={"local_results": [CUSTOMER]}), "invalid_response"),
    (httpx.Response(200, json={"place_results": CUSTOMER, "error": TEST_KEYS[2]}), "invalid_response"),
])
async def test_detail_failure_is_not_retried_and_never_stops_the_grid(error, reason, caplog):
    def detail():
        if isinstance(error, Exception):
            raise error
        return error

    caplog.set_level("INFO")
    run = Harness(detail=detail, breaker=True)
    snap = await run.run(profile=False)
    assert snap.center.fallback_reason == reason and snap.center.center_source == "city"
    assert not snap.distance_check_eligible and run.result.ready_for_confirmation
    assert len(run.lookups) == 1 and len(run.sent) == 18 and snap.request_count == 19
    assert len((await run.ledger.state()).claims) == 19
    assert not await run.redis.keys("*:gbp:*")
    assert not any(key in caplog.text + snap.model_dump_json() for key in TEST_KEYS)


@pytest.mark.parametrize("lines,allowance,point_calls", [
    (LINES[:1], 10, 9), (LINES, 19, 18), (LINES[:1], 27, 18), (LINES, 50, 26),
])
async def test_lookup_consumes_a_retry_slot_not_a_first_pass_slot(lines, allowance, point_calls):
    run = Harness(lambda *_: httpx.Response(502, json={}), lines=lines, allowance=allowance)
    snap = await run.run(profile=False)
    assert len(run.lookups) == snap.center.lookup_attempts == 1
    assert len(run.sent) == point_calls and snap.request_count == point_calls + 1
    assert all(p.attempts in (1, 2) for b in snap.businesses for p in b.points)
    assert len((await run.ledger.state()).claims) == snap.request_count


async def test_interrupted_place_request_is_billed_once_and_recovered_as_unknown():
    run = Harness(lines=LINES[:1], allowance=10)
    started = asyncio.Event()

    async def interrupt(request):
        assert request.url.params["type"] == "place"
        started.set()
        await asyncio.Future()

    run.stage.provider.client_factory = lambda: httpx.AsyncClient(transport=httpx.MockTransport(interrupt))
    task = asyncio.create_task(run.run(profile=False))
    await asyncio.wait_for(started.wait(), timeout=5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    claim, = (await run.ledger.state()).claims
    assert not claim.completed and not await run.checkpoints.get(JOB_ID, PLAN_KEY)
    run.stage.provider.client_factory = lambda: httpx.AsyncClient(transport=httpx.MockTransport(run.respond))
    run.allowance = 9
    snap = await run.run(profile=False)
    assert snap.center.fallback_reason == "outcome_unknown" and not snap.distance_check_eligible
    assert snap.center.lookup_attempts == 1 and not run.lookups and len(run.sent) == 9
    assert snap.request_count == len((await run.ledger.state()).claims) == 10
    assert (await run.ledger.snapshot()).root["provider_outcome_unknown_total"] == 1
    assert await run.run(profile=False) == snap and not run.lookups


async def test_discovery_deadline_preserves_inflight_lookup_without_sending_late_points():
    run = Harness(lines=LINES[:1])
    calls = []

    async def slow(request):
        calls.append(request.url.params["type"])
        await asyncio.Future()

    run.stage.provider.client_factory = lambda: httpx.AsyncClient(transport=httpx.MockTransport(slow))
    result = await run.service.discover(discovery_job_id=JOB_ID, request=run.request,
        checkpoints=run.checkpoints, cost_ledger=run.ledger, grid_deadline=NOW + timedelta(seconds=13.5))
    assert result.ready_for_confirmation and calls == ["place"]
    snap = await run.stage.store.get(result.local_rank_grid_snapshot.snapshot_id, case_id=result.case_id,
                                     input_digest=result.input_digest)
    assert snap.center.fallback_reason == "outcome_unknown" and not snap.distance_check_eligible
    assert snap.request_count == snap.center.lookup_attempts == 1
    assert all(p.status == "failed" and not p.attempts for p in snap.businesses[0].points)
    assert (await run.ledger.snapshot()).root["provider_outcome_unknown_total"] == 1


async def test_restart_uses_pinned_lookup_after_cache_loss_and_preserves_total_limit(monkeypatch):
    from app.local_rank_grid.collector import GridCollector

    run = Harness(lambda *_: httpx.Response(503, json={}))
    with monkeypatch.context() as patch:
        async def stop_before_points(*args, **kwargs):
            raise asyncio.CancelledError
        patch.setattr(GridCollector, "collect", stop_before_points)
        with pytest.raises(asyncio.CancelledError):
            await run.run(profile=False)
    assert len(run.lookups) == 1 and not run.sent
    await run.redis.delete(*await run.redis.keys("*:gbp:*"))
    snap = await run.run(profile=False)
    assert snap.center.center_source == "business" and snap.center.lookup_attempts == 1
    assert len(run.lookups) == 1 and len(run.sent) == 26
    assert snap.request_count == len((await run.ledger.state()).claims) == 27


async def test_lookup_and_point_attempts_are_validated_independently_of_checksum():
    run = Harness(lines=LINES[:1])
    snap = await run.run(profile=False)
    for field, value in [("request_count", 9), ("lookup_attempts", 0), ("lookup_attempts", 2),
                         ("fallback_reason", "id_mismatch")]:
        body = json.loads(snap.model_dump_json(exclude={"snapshot_checksum"}))
        target = body if field == "request_count" else body["center"]
        target[field] = value
        body["snapshot_checksum"] = request_digest(body)
        with pytest.raises(ValueError):
            LocalRankGridSnapshot.model_validate_json(canonical_json_bytes(body))
