"""No network, credentials, raw provider captures, or dependency on the trial scripts."""

import asyncio
import json
from copy import deepcopy
from datetime import timedelta
from pathlib import Path
from uuid import UUID

import fakeredis.aioredis
import httpx
import pytest
from pydantic import ValidationError

from app.api.v2.competitor_models import CompetitorDiscoveryRequest
from app.competitors_v22.discovery_service import CompetitorDiscoveryService, competitor_discovery_input_digest
from app.competitors_v22.market_store import SharedMarketSnapshotStore
from app.competitors_v22.selection import RedisDiscoveryVerifier, analysis_discovery_input_digest
from app.competitors_v22.store import CompetitorDiscoveryStore
from app.core.config import Settings, settings
from app.integrations.serpapi_quota import prospect_search_requirement
from app.jobs_v22.checkpoints import JobCheckpoints
from app.jobs_v22.circuit_breaker import RedisCircuitBreaker
from app.jobs_v22.cost_ledger import CostLimitExceeded, JobCostLedger
from app.jobs_v22.cost_models import MAX_LEDGER_CLAIMS, OPERATION_LIMITS, PricingCatalog
from app.jobs_v22.digest import canonical_json_bytes
from app.local_rank_grid.config import CONFIG
from app.local_rank_grid.identity import google_ids, remember_profiles
from app.local_rank_grid.models import GridCenter, LocalRankGridSnapshot
from app.local_rank_grid.observation import distance_km, observe, positions, search_params
from app.local_rank_grid.provider import GridProvider
from app.local_rank_grid.stage import GridStage
from app.preflight_v22.gbp import _normalize_candidate
from test_v22_competitor_discovery_service import RecordingMarketStage, market_with_three_competitors
from test_v22_competitor_models import CASE_ID, JOB_ID, NOW, business, discovery_request
from test_v22_competitor_selection import analyze_request


# 0 is Patriot; positive indexes refer only to rounded, anonymous coordinates.
# P/H are the two 13z captures from #46. C is #45's 14z furnace control.
FIXTURE = json.loads((Path(__file__).parent / "fixtures/local_rank_grid/patriot.json").read_text())
CUSTOMER = FIXTURE["customer"]
CENTER = GridCenter(customer=google_ids(CUSTOMER), center_source="business", **CUSTOMER["gps_coordinates"])
POINTS = positions(CENTER)
LINES = [{"business_line_id": "plumbing", "query": "plumber"},
         {"business_line_id": "heating", "query": "furnace repair"}]
TEST_KEYS = ("slot-one-test-secret", "slot-two-test-secret", "slot-three-test-secret")


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture(autouse=True)
def enabled(monkeypatch):
    monkeypatch.setattr(settings, "V22_LOCAL_GRID_ENABLED", True)


def payload(group="P", direction="Center"):
    rows = []
    for index in FIXTURE["observations"][group][direction]:
        if index == 0:
            rows.append(deepcopy(CUSTOMER))
        else:
            lat, lon = FIXTURE["coordinates"][index - 1]
            rows.append({"title": f"Listing {index}", "gps_coordinates": {"latitude": lat, "longitude": lon}})
    return {"search_metadata": {"id": f"offline-{group}-{direction}", "status": "Success"}, "local_results": rows}


def grade(data, point=POINTS[4]):
    return observe(data, center=CENTER, point=point, attempts=1, queried_at=NOW)


@pytest.mark.parametrize("group,expected", [
    ("P", [8, None, 13, 10, 12, 3, 5, 4, 3]),
    ("H", [None, None, None, 20, None, 11, 9, 5, 7]),
])
def test_patriot_13z_matches_all_nine_observations(group, expected):
    points = [grade(payload(group, p.direction), p) for p in POINTS]
    assert all(p.qualified for p in points)
    assert [p.local_rank for p in points] == expected
    assert [p.status for p in points] == ["ranked" if rank else "not_in_top_20" for rank in expected]


def test_patriot_14z_control_does_not_count_distant_results_as_losses():
    points = [grade(payload("C", p.direction), p) for p in POINTS]
    assert {p.direction: p.remote_count for p in points if p.status == "insufficient_local"} == {
        "E": 13, "SW": 5, "S": 9, "SE": 9,
    }
    assert all(p.local_rank is None for p in points if not p.qualified)


def test_north_up_spacing_and_exact_provider_params():
    assert CONFIG.schema_version == "local_rank_grid_config_v1"
    for i, point in enumerate(POINTS):
        assert (point.row, point.column) == (1 + i // 3, 1 + i % 3)
        assert search_params(point, "plumber", "fr", "ca") == dict(
            engine="google_maps", type="search", q="plumber", ll=FIXTURE["ll"][point.direction], hl="fr", gl="ca")
        if point.column != 3:
            assert distance_km(point, POINTS[i + 1]) == pytest.approx(8, abs=0.001)
    assert POINTS[0].latitude > POINTS[3].latitude > POINTS[6].latitude
    assert distance_km(POINTS[1], CENTER) == pytest.approx(8, abs=0.001)


def test_ads_missing_coordinates_and_remote_rank_are_distinct():
    data = payload()
    rows = data["local_results"]
    rows[0].update(gps_coordinates={"latitude": 44.0, "longitude": -96.6})
    rows[1].pop("gps_coordinates")
    rows[2].update(type="Plumber", rating=4.8, reviews=246,
                   website="https://example.test/site?ref=ignored#anchor")
    rows.insert(0, {**CUSTOMER, "sponsored": True})
    rows.insert(4, {"title": "Other", "type": "Ad"})
    point = grade(data)
    assert (point.local_rank, point.raw_rank, point.local_count, point.remote_count) == (11, 12, 18, 1)
    assert point.missing_coordinates_ahead and point.missing_coordinates_count == 1
    record = point.listings[2]
    assert (record.rank, record.category, record.rating, record.review_count, record.website) == (
        3, "Plumber", 4.8, 246, "https://example.test/site")
    assert record.distance_to_point_km == pytest.approx(distance_km(record.coordinates, POINTS[4]), abs=0.0001)
    assert point.listings[11].cid == CUSTOMER["data_cid"]


def test_only_first_twenty_organic_entries_and_no_name_matching():
    data = payload("P", "N")
    data["local_results"][0]["title"] = CUSTOMER["title"]
    data["local_results"].append(CUSTOMER)
    result = grade(data)
    assert result.status == "not_in_top_20" and len(result.listings) == 20 and result.raw_rank is None


@pytest.mark.parametrize("record,expected", [
    ({"data_id": CUSTOMER["data_id"]}, True),
    ({"place_id": CUSTOMER["place_id"]}, True),
    ({"cid": int(CUSTOMER["data_cid"])}, True),
    ({"place_id": CUSTOMER["data_cid"]}, True),
    ({"data_id": CUSTOMER["data_id"], "place_id": "ChIdifferent"}, False),
    ({"data_id": CUSTOMER["data_id"], "data_cid": "987"}, False),
    ({"data_id": "0xabc:0x10fcabd2c9d47bf1", "cid": CUSTOMER["data_cid"]}, False),
    ({"place_id": CUSTOMER["place_id"], "cid": "999"}, False),
    ({"cid": "234", "data_cid": CUSTOMER["data_cid"]}, False),
    ({"title": CUSTOMER["title"]}, False),
])
def test_strong_ids_only_and_any_contradiction_vetoes_match(record, expected):
    assert CENTER.customer.matches(google_ids(record)) is expected


@pytest.mark.parametrize("local,remote,expected", [
    (15, 2, "ranked"), (15, 3, "insufficient_local"), (14, 0, "insufficient_local"),
])
def test_exact_quality_boundaries(local, remote, expected):
    data = payload()
    rows = data["local_results"]
    for i in range(local, 20):
        rows[i].pop("gps_coordinates")
        if i < local + remote:
            rows[i]["gps_coordinates"] = {"latitude": 50, "longitude": -99}
    assert grade(data).status == expected


@pytest.mark.parametrize("lines", [
    [], LINES * 2, [LINES[0], dict(LINES[1], business_line_id="PLUMBING")],
    [LINES[0], dict(LINES[1], query="  PLUMBER ")], [dict(LINES[0], query="Heating AUSTIN, TX")],
    [dict(LINES[0], query="   ")], [dict(LINES[0], business_line_id="")],
    [dict(LINES[0], latitude=42.1)],
])
def test_reject_invalid_intents(lines):
    with pytest.raises(ValidationError):
        discovery_request(local_rank_grid=lines)


def request_for(lines=LINES):
    identity = dict(business(), public_gbp_url=f"https://www.google.com/maps?cid={CUSTOMER['data_cid']}")
    return discovery_request(business_identity=identity, local_rank_grid=lines)


class Harness:
    def __init__(self, behavior=None, *, lines=LINES, allowance=27, concurrency=3, breaker=False, detail=None):
        self.redis = fakeredis.aioredis.FakeRedis()
        self.market_store = SharedMarketSnapshotStore(self.redis, prefix="grid-test", ttl_seconds=86400)
        self.checkpoints = JobCheckpoints(self.redis, prefix="grid-test", ttl_seconds=604800)
        self.ledger = JobCostLedger(self.redis, prefix="grid-test", job_id=JOB_ID, ttl_seconds=604800,
                                    job_created_at=NOW, pricing=PricingCatalog(), clock=lambda: NOW)
        self.request = request_for(lines)
        self.balance_calls = self.active = self.peak = 0
        self.sent = []
        self.lookups = []
        self.detail = detail
        self.behavior = behavior
        self.allowance = allowance
        config = Settings(_env_file=None, V22_LOCAL_GRID_ENABLED=True, SERPAPI_KEY=TEST_KEYS[0],
                          SERPAPI_KEY_SECONDARY=TEST_KEYS[1], SERPAPI_KEY_TERTIARY=TEST_KEYS[2])
        provider = GridProvider(
            config, client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(self.respond)),
            breaker=RedisCircuitBreaker(self.redis, prefix="grid-test") if breaker else None,
        )
        self.stage = GridStage(config, self.market_store, provider=provider, balance=self.balance,
                               clock=lambda: NOW, concurrency=concurrency)
        self.market = RecordingMarketStage(market_with_three_competitors())
        self.service = CompetitorDiscoveryService(market_stage=self.market, market_store=self.market_store,
                                                   clock=lambda: NOW, grid_stage=self.stage)

    async def balance(self):
        self.balance_calls += 1
        if isinstance(self.allowance, Exception):
            raise self.allowance
        return prospect_search_requirement(self.stage.settings, len(self.request.queries)) + self.allowance

    async def respond(self, http_request):
        params = dict(http_request.url.params)
        if params.get("type") == "place":
            assert params.pop("api_key") in TEST_KEYS
            self.lookups.append(params)
            if self.detail is not None:
                return self.detail()
            return httpx.Response(200, json={"place_results": CUSTOMER})
        assert set(params) == {"q", "engine", "ll", "type", "hl", "gl", "api_key"}
        assert params["ll"].endswith(",13z")
        name = "P" if params["q"] == "plumber" else "H"
        direction = next((key for key, ll in FIXTURE["ll"].items() if ll == params["ll"]), "Center")
        self.sent.append((name, direction, TEST_KEYS.index(params["api_key"])))
        attempt = sum(row[:2] == (name, direction) for row in self.sent)
        self.active += 1
        self.peak = max(self.active, self.peak)
        try:
            await asyncio.sleep(0.002)
            if self.behavior:
                custom = self.behavior(name, direction, attempt)
                if custom is not None:
                    return custom
            return httpx.Response(200, json=payload(name, direction))
        finally:
            self.active -= 1

    async def run(self, *, profile=True):
        if profile:
            await remember_profiles(self.market_store, [_normalize_candidate(CUSTOMER)],
                                    site_url=str(self.request.business_identity.site_url), ttl_seconds=86400)
        self.result = await self.service.discover(discovery_job_id=self.ledger.job_id, request=self.request,
                                                  checkpoints=self.checkpoints, cost_ledger=self.ledger)
        ref = self.result.local_rank_grid_snapshot
        if ref is None:
            return None
        snapshot = await self.stage.store.get(ref.snapshot_id, case_id=CASE_ID, input_digest=self.result.input_digest)
        assert snapshot.reference() == ref
        return snapshot


@pytest.mark.anyio
async def test_concurrency_one_and_three_have_identical_content_and_replay_is_free():
    serial, parallel = Harness(concurrency=1), Harness()
    first, second = await serial.run(), await parallel.run()
    assert first is not None and first == second
    assert serial.peak == 1 and parallel.peak == 3
    assert first.request_count == 18 and first.distance_check_eligible
    assert not serial.lookups and not parallel.lookups
    assert first.center.lookup_attempts == 0 and first.center.fallback_reason is None
    assert first.center == CENTER and [b.qualified_points for b in first.businesses] == [9, 9]
    assert first.businesses[0].points[0].local_rank == 8
    assert first.businesses[1].points[3].local_rank == 20
    assert await parallel.run() == second
    assert len(parallel.sent) == 18 and parallel.balance_calls == 1
    assert (await parallel.ledger.snapshot()).root["serpapi_attempts"] == 18
    assert not any(token in parallel.result.model_dump_json()
                   for token in ("latitude", "longitude", "gps_coordinates", "40.738", "raw_rank", "listings"))
    assert not any(token in first.model_dump_json() for token in ("device", "mobile", "api_key", *TEST_KEYS))


@pytest.mark.anyio
@pytest.mark.parametrize("lines,allowance", [(LINES[:1], 9), (LINES, 18)])
async def test_exact_first_pass_preserves_every_point_and_uses_city_without_lookup(lines, allowance):
    run = Harness(lines=lines, allowance=allowance)
    assert (await run.run(profile=False)).center.center_source == "city"
    snap = await run.run(profile=False)
    assert not snap.distance_check_eligible
    assert snap.center.latitude == run.market.market_snapshot.target_point.latitude
    assert not run.lookups and snap.center.lookup_attempts == 0
    assert snap.center.fallback_reason == "insufficient_quota"
    assert len(run.sent) == snap.request_count == allowance
    assert all(p.attempts == 1 for b in snap.businesses for p in b.points)


@pytest.mark.anyio
@pytest.mark.parametrize("count", [5, 6])
async def test_qualification_is_per_business_and_recognized_bad_points_never_retry(count):
    def reply(group, direction, attempt):
        if group == "P" and CONFIG.directions.index(direction) >= count:
            return httpx.Response(200, json={"local_results": []})
    run = Harness(reply)
    snapshot = await run.run()
    assert snapshot.request_count == 18
    assert snapshot.businesses[0].qualified_points == count
    assert snapshot.businesses[0].can_conclude is (count == 6)
    assert snapshot.businesses[1].can_conclude and run.result.ready_for_confirmation


@pytest.mark.anyio
@pytest.mark.parametrize("lines,allowance,reason", [
    (LINES, 17, "insufficient_quota"),
    (LINES[:1], 8, "insufficient_quota"), (LINES, RuntimeError("error"), "unavailable"),
])
async def test_optional_admission_never_blocks_core(lines, allowance, reason):
    run = Harness(lines=lines, allowance=allowance)
    assert await run.run(profile=False) is None
    assert run.result.local_rank_grid_skip_reason == reason and run.result.ready_for_confirmation
    assert not run.lookups and not run.sent and run.balance_calls == 1
    assert not (await run.ledger.state()).claims


@pytest.mark.anyio
async def test_enabled_without_grid_preserves_legacy_wire_and_logs_only(monkeypatch, caplog):
    from unittest.mock import AsyncMock
    from app.api.v2 import competitors
    from test_v22_competitor_selection import setup_verifier

    caplog.set_level("INFO", logger="app.competitors_v22.discovery_service")
    balance = AsyncMock(return_value=prospect_search_requirement(settings, 3))
    monkeypatch.setattr(competitors, "remaining_searches", balance)

    async def capture(enabled):
        monkeypatch.setattr(settings, "V22_LOCAL_GRID_ENABLED", enabled)
        verifier, request, result = await setup_verifier()
        assert "local_rank_grid" not in request.model_fields_set
        analyzed = analyze_request(request, result.candidates)
        link = await verifier.verify(discovery_id=JOB_ID, request=analyzed, now=NOW)
        status = competitors.discovery_state_to_public(await verifier.store.require_state(JOB_ID))
        allowance = await competitors.check_prospect_search_allowance(request, None, None)
        assert allowance.status_code == 204 and "X-Local-Rank-Grid" not in allowance.headers
        assert "local_rank_grid" not in status.model_dump_json() + link.model_dump_json()
        assert analysis_discovery_input_digest(analyzed) == result.input_digest
        return (request.model_dump_json().encode(), competitor_discovery_input_digest(request).encode(),
                result.model_dump_json().encode(), status.model_dump_json().encode(), link.model_dump_json().encode(),
                allowance.status_code, allowance.raw_headers, allowance.body)

    baseline = await capture(False)
    assert "no_business" not in caplog.text
    assert await capture(True) == baseline
    assert "no_business" in caplog.text
    run = Harness(lines=None)
    assert await run.run(profile=False) is None
    assert not run.lookups and not run.sent and run.balance_calls == 0 and not (await run.ledger.state()).claims
    assert "local_rank_grid" not in run.result.model_dump_json()


@pytest.mark.anyio
@pytest.mark.parametrize("url", [None, "https://example.test/maps?cid=123",
                                 "https://www.google.com/maps?cid=42&cid=123"])
async def test_missing_or_ambiguous_customer_id_uses_no_search_or_balance(url):
    run = Harness()
    run.request = discovery_request(local_rank_grid=LINES, business_identity=dict(business(), public_gbp_url=url))
    assert await run.run(profile=False) is None
    assert run.result.local_rank_grid_skip_reason == "missing_customer_id" and run.result.ready_for_confirmation
    assert not run.lookups and not run.sent and not run.balance_calls


@pytest.mark.anyio
async def test_partial_failure_retry_policy_rotates_three_keys_and_never_persists_secrets(caplog):
    def reply(group, direction, attempt):
        if attempt == 1:
            if direction in {"NW", "N"}:
                return httpx.Response(429, text="provider " + TEST_KEYS[0])
            if direction == "NE":
                raise httpx.ReadTimeout(TEST_KEYS[0])
            if direction == "W":
                raise httpx.ConnectError(TEST_KEYS[0])
            if direction == "Center":
                return httpx.Response(503, text="gateway error")
            if direction == "E":
                return httpx.Response(400, json={"error": TEST_KEYS[1]})
            if direction == "SW":
                return httpx.Response(200, json={"unexpected": TEST_KEYS[2]})
            if direction == "S":
                return httpx.Response(200, json={"local_results": [{"title": TEST_KEYS[2]}]})
            if direction == "SE":
                return httpx.Response(200, text="not JSON " + TEST_KEYS[0])
    caplog.set_level("INFO")
    run = Harness(reply, lines=LINES[:1], concurrency=1)
    snapshot = await run.run()
    assert [s[2] for s in run.sent[:3]] == [0, 1, 2]
    assert snapshot.request_count == len(run.sent) == 14
    points = snapshot.businesses[0].points
    assert all(p.qualified and p.attempts == 2 for p in points[:5])
    assert all(p.status == "failed" and not p.qualified and p.attempts == 1 for p in points[5:])
    assert run.result.ready_for_confirmation
    contents = [caplog.text, snapshot.model_dump_json(), run.result.model_dump_json()]
    for key in await run.redis.keys("*"):
        if await run.redis.type(key) == b"string":
            contents.extend([key.decode(), (await run.redis.get(key)).decode()])
    for key in TEST_KEYS:
        assert all(key not in content for content in contents)


@pytest.mark.anyio
@pytest.mark.parametrize("status,error", [(401, "invalid"), (403, "forbidden"), (429, "run out of searches")])
async def test_key_rejection_or_exhausted_account_is_not_a_point_retry(status, error):
    def reply(group, direction, attempt):
        if direction == "NW":
            return httpx.Response(status, json={"error": error})
    run = Harness(reply, lines=LINES[:1], concurrency=1)
    snapshot = await run.run()
    assert snapshot.request_count == 9 and run.sent[1][2] == 1
    assert snapshot.businesses[0].points[0].status == "failed"
    assert snapshot.businesses[0].points[0].attempts == 1


@pytest.mark.anyio
@pytest.mark.parametrize("businesses,balance,expected", [(1, 9, 9), (2, 18, 18), (1, 27, 18), (2, 27, 27)])
async def test_exhausted_balance_stops_exactly_at_the_boundary(businesses, balance, expected):
    def timeout(*_):
        raise httpx.ConnectTimeout("timed out")
    run = Harness(timeout, lines=LINES[:businesses], allowance=balance)
    snapshot = await run.run()
    assert len(run.sent) == snapshot.request_count == expected
    assert len((await run.ledger.state()).claims) == expected
    assert all(p.status == "failed" and p.attempts <= 2 for b in snapshot.businesses for p in b.points)
    assert run.result.ready_for_confirmation and not any(b.can_conclude for b in snapshot.businesses)


@pytest.mark.anyio
@pytest.mark.parametrize("cached", [False, True])
async def test_grid_and_largest_discovery_fit_the_real_ledger(cached):
    from app.collectors.serp_market_models import INDUSTRY_QUERY_MAX, SERP_CALLS_PER_QUERY, SERP_PROVIDER_ATTEMPT_LIMIT_PER_CALL

    run = Harness(lambda *_: httpx.Response(502, json={}))
    await run.ledger.claim("serpapi_location")
    for _ in range(INDUSTRY_QUERY_MAX * SERP_CALLS_PER_QUERY * SERP_PROVIDER_ATTEMPT_LIMIT_PER_CALL):
        await run.ledger.claim("serpapi_market_search", market_terms=INDUSTRY_QUERY_MAX)
    with pytest.raises(CostLimitExceeded):
        await run.ledger.claim("serpapi_market_search", market_terms=INDUSTRY_QUERY_MAX)
    snapshot = await run.run(profile=cached)
    assert snapshot.request_count == OPERATION_LIMITS["serpapi_rank_grid"] == 27
    assert len(run.lookups) == snapshot.center.lookup_attempts == int(not cached)
    assert len(run.sent) + len(run.lookups) == 27
    assert all(p.attempts >= 1 for b in snapshot.businesses for p in b.points)
    with pytest.raises(CostLimitExceeded):
        await run.ledger.claim("serpapi_rank_grid")
    state = await run.ledger.state()
    assert len(state.claims) == 88 < MAX_LEDGER_CLAIMS == 100
    assert sum(c.operation != "serpapi_location" for c in state.claims) == 87
    assert len((await run.ledger.snapshot()).root) == 91
    # Even an unrelated operation cannot push a different ledger past the total limit.
    for _ in range(12):
        await run.ledger.claim("serpapi_public_profile")
    with pytest.raises(CostLimitExceeded):
        await run.ledger.claim("serpapi_public_profile")
    assert len((await run.ledger.state()).claims) == 100


@pytest.mark.anyio
async def test_process_loss_with_one_ambiguous_charge_preserves_completed_points_and_plan():
    run = Harness(lines=LINES[:1], concurrency=1)
    sent = asyncio.Event()

    async def interrupted(request):
        if len(run.sent) == 3:
            sent.set()
            await asyncio.Future()
        return await run.respond(request)

    run.stage.provider.client_factory = lambda: httpx.AsyncClient(transport=httpx.MockTransport(interrupted))
    task = asyncio.create_task(run.run())
    await asyncio.wait_for(sent.wait(), 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    before = await run.ledger.state()
    assert len(before.claims) == 4 and not before.claims[-1].completed
    for key in await run.redis.keys("*:gbp:*"):
        await run.redis.delete(key)
    run.stage.provider.client_factory = lambda: httpx.AsyncClient(transport=httpx.MockTransport(run.respond))
    snapshot = await run.run(profile=False)
    assert snapshot.center == CENTER and snapshot.request_count == 9
    assert [v[1] for v in run.sent] == [d for d in CONFIG.directions if d != "W"]
    failed = snapshot.businesses[0].points[3]
    assert failed.status == "failed" and failed.reason == "outcome_unknown" and failed.attempts == 1
    counters = (await run.ledger.snapshot()).root
    assert counters["provider_attempts_total"] == 9 and counters["provider_outcome_unknown_total"] == 1
    assert counters["checkpoint_hits_total"] >= 3


@pytest.mark.anyio
async def test_ledger_single_use_claim_prevents_concurrent_double_send():
    from app.jobs_v22.cost_ledger import CostClaimConflict
    run = Harness()

    async def reserve():
        return await run.ledger.claim("serpapi_rank_grid", claim_id=JOB_ID, require_new=True)

    outcomes = await asyncio.gather(reserve(), reserve(), return_exceptions=True)
    assert sum(isinstance(x, CostClaimConflict) for x in outcomes) == 1
    assert len((await run.ledger.state()).claims) == 1


@pytest.mark.anyio
async def test_one_and_three_allocate_scarce_retries_in_the_same_order():
    def reply(group, direction, attempt):
        if attempt == 1:
            return httpx.Response(503, json={})
    first, second = Harness(reply, concurrency=1), Harness(reply)
    a, b = await first.run(), await second.run()
    assert a == b and a.request_count == 27
    assert a.businesses[0].qualified_points == 9 and a.businesses[1].qualified_points == 0


@pytest.mark.anyio
async def test_digest_and_selection_bind_the_same_businesses_and_config():
    run = Harness()
    snapshot = await run.run()
    result = run.result
    assert competitor_discovery_input_digest(run.request) != competitor_discovery_input_digest(request_for(LINES[:1]))
    request = analyze_request(run.request, result.candidates)
    request.local_rank_grid = run.request.local_rank_grid
    assert analysis_discovery_input_digest(request) == result.input_digest == snapshot.input_digest
    store = CompetitorDiscoveryStore(run.redis, prefix="grid-test", state_ttl_seconds=604800)
    await store.register_job(discovery_job_id=JOB_ID, case_id=CASE_ID, idempotency_key="grid-digest-1",
                             request_payload=run.request.model_dump(mode="json"), now=NOW)
    await store.transition(JOB_ID, status="running", stage="collecting_market", progress=1, message="Collecting.",
                           now=NOW, attempt_count=1)
    await store.transition(JOB_ID, status="succeeded", stage="completed", progress=100, message="Done.",
                           now=NOW, result=result)
    verifier = RedisDiscoveryVerifier(store=store, market_store=run.market_store)
    link = await verifier.verify(discovery_id=JOB_ID, request=request, now=NOW + timedelta(seconds=5))
    assert link.local_rank_grid_snapshot == snapshot.reference()
    assert set(link.model_dump()["local_rank_grid_snapshot"]) == {"snapshot_id", "snapshot_checksum"}
    tampered = snapshot.model_dump(mode="json")
    tampered["businesses"][0]["points"][0]["local_rank"] = 12
    with pytest.raises(ValueError, match="invalid local grid snapshot"):
        LocalRankGridSnapshot.model_validate_json(canonical_json_bytes(tampered))
    with pytest.raises(ValueError, match="binding"):
        await run.stage.store.get(snapshot.snapshot_id, case_id=UUID(int=2), input_digest=snapshot.input_digest)


@pytest.mark.anyio
async def test_disabled_ignores_even_invalid_field_and_spends_nothing(monkeypatch):
    monkeypatch.setattr(settings, "V22_LOCAL_GRID_ENABLED", False)
    base = discovery_request()
    invalid = {**base.model_dump(mode="json"), "local_rank_grid": {"invalid": "ignored"}}
    ignored = CompetitorDiscoveryRequest.model_validate_json(canonical_json_bytes(invalid))
    assert ignored.model_dump_json() == base.model_dump_json()
    assert competitor_discovery_input_digest(ignored) == competitor_discovery_input_digest(base)
    run = Harness()
    run.request = ignored
    assert await run.run(profile=False) is None
    assert "local_rank_grid" not in run.result.model_dump_json()
    assert not run.sent and run.balance_calls == 0
    assert prospect_search_requirement(settings, 3, 2) == prospect_search_requirement(settings, 3)


def test_only_planned_first_pass_is_added_to_buffered_requirement():
    base = prospect_search_requirement(settings, 3)
    assert [prospect_search_requirement(settings, 3, n) - base for n in (0, 1, 2)] == [0, 9, 18]


@pytest.mark.anyio
async def test_disabled_main_wire_bytes(monkeypatch):
    """Raw UTF-8 hashes from clean fcfcf86 (no reformatting or parsed comparisons)."""
    import hashlib
    import test_v22_capability_acquisition_preparation as prep
    from app.api.v2.models import AnalyzeRequest
    from app.jobs_v22.capability_acquisition_input import build_acquisition_input
    from app.report_v22.capability_public import build_public_capability_report

    monkeypatch.setattr(settings, "V22_LOCAL_GRID_ENABLED", False)
    fixture_ids = iter(range(501, 504))
    monkeypatch.setattr(prep, "uuid4", lambda: UUID(int=next(fixture_ids)))
    args, envelope, _ = prep.inputs()
    args["request"] = AnalyzeRequest.model_validate_json(canonical_json_bytes({
        **args["request"].model_dump(mode="json"), "local_rank_grid": "invalid but disabled",
    }))
    run = Harness()
    run.request = discovery_request(local_rank_grid=["ignored"])
    await run.run(profile=False)
    manifest, generation = build_acquisition_input(**args)
    report = build_public_capability_report(manifest, generation)
    observed = [run.request.model_dump_json(), competitor_discovery_input_digest(run.request),
                run.result.model_dump_json(), envelope.competitor_discovery.model_dump_json(),
                manifest.model_dump_json(), report.model_dump_json()]
    assert [hashlib.sha256(wire.encode()).hexdigest() for wire in observed] == [
        "738f317448f83a2f1f45a00609a54d5e99f946deb92886016da96d4064df85a8",
        "12c26abbf706da48cff1454662e4a658f1042e51d8d0caa832c40b8bc376b7bf",
        "3d0a158874033433c33163918b01e502bf804d8d9bcde4b954d796cab0c34b22",
        "2d306534e57ddad1bf82e0ca49dc152ab0c240f8d159037302e4eedbacf5996b",
        "b7ab3559062068b374031db3a2773033f63caa711824d6658613af4836682738",
        "c019599810f7d3fa00560a02cb1fd268b0abef50464f02d1a46216a9aff0c401",
    ]


@pytest.mark.anyio
async def test_circuit_open_does_not_reserve_a_paid_attempt_or_fail_discovery():
    run = Harness(lambda *_: httpx.Response(429, json={"error": "rate limited"}), lines=LINES[:1],
                  concurrency=1, breaker=True)
    snapshot = await run.run()
    assert [s[2] for s in run.sent] == [0, 1, 2]
    assert len((await run.ledger.state()).claims) == snapshot.request_count == 3
    assert all(p.attempts == 0 and p.reason == "circuit_open" for p in snapshot.businesses[0].points[3:])
    assert run.result.ready_for_confirmation


@pytest.mark.anyio
async def test_quota_endpoint_distinguishes_optional_from_core_shortage(monkeypatch):
    from fastapi import HTTPException
    from unittest.mock import AsyncMock
    from app.api.v2 import competitors

    base = prospect_search_requirement(settings, 3)
    balance = AsyncMock(side_effect=[base - 1, base + 17, base + 18, base + 9])
    monkeypatch.setattr(competitors, "remaining_searches", balance)
    check = competitors.check_prospect_search_allowance
    with pytest.raises(HTTPException) as error:
        await check(request_for(), None, None)
    assert error.value.status_code == 409
    for lines, status in [(LINES, "insufficient_quota"), (LINES, "available"), (LINES[:1], "available")]:
        response = await check(request_for(lines), None, None)
        assert response.status_code == 204 and response.headers["X-Local-Rank-Grid"] == status


@pytest.mark.anyio
async def test_short_discovery_deadline_leaves_core_intact():
    run = Harness()
    result = await run.service.discover(discovery_job_id=JOB_ID, request=run.request,
        checkpoints=run.checkpoints, cost_ledger=run.ledger, grid_deadline=NOW + timedelta(seconds=3))
    assert result.ready_for_confirmation and result.local_rank_grid_skip_reason == "unavailable"
    assert not run.balance_calls and not run.sent


@pytest.mark.anyio
async def test_profile_without_address_is_proven_but_a_different_domain_or_id_is_not():
    from app.local_rank_grid.identity import confirmed_profile

    run = Harness()
    applicant = run.request.business_identity
    candidate = _normalize_candidate(CUSTOMER)
    assert candidate.market is None  # Service-area profile without public street address.
    await remember_profiles(run.market_store, [candidate], site_url=str(applicant.site_url), ttl_seconds=86400)
    assert (await confirmed_profile(run.market_store, applicant)).coordinates == candidate.provider_profile.coordinates
    for overrides in [
        {"public_gbp_url": "https://www.google.com/maps?cid=123"},
        {"site_url": "https://unrelated.example"},
        {"public_gbp_url": f"https://www.google.com/maps?cid={CUSTOMER['data_cid']}&place_id=ChIJwrong"},
    ]:
        assert (await confirmed_profile(run.market_store, applicant.model_copy(update=overrides))).coordinates is None


@pytest.mark.anyio
async def test_private_v16_is_bound_to_legacy_report_and_snapshot_and_archive_failure_is_optional(caplog):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from app.jobs_v22.capability_acquisition_input import build_acquisition_input
    from app.jobs_v22.digest import verified_request_digest
    from app.local_rank_grid.manifest import AnalysisInputManifestV16, archive_grid
    from test_v22_capability_acquisition_preparation import inputs

    args, _, _ = inputs()
    public, _ = build_acquisition_input(**args)
    original = public.model_dump_json()
    run = Harness()
    snapshot = await run.run()
    private = AnalysisInputManifestV16.bind(public, run.result)
    assert private.schema_version == "v22_analysis_input_v16"
    assert private.local_rank_grid_snapshot == snapshot.reference()
    assert private.report_manifest.model_dump_json() == original and "local_rank_grid" not in original
    assert private.input_checksum == verified_request_digest(private.model_dump(mode="json", exclude={"input_checksum"}))
    invalid = private.model_dump(mode="json")
    invalid["local_rank_grid_snapshot"]["snapshot_id"] = str(UUID(int=7))
    with pytest.raises(ValueError, match="checksum mismatch"):
        AnalysisInputManifestV16.model_validate_json(canonical_json_bytes(invalid))
    rpc = AsyncMock()
    rpc.post.side_effect = RuntimeError(TEST_KEYS[0])
    await archive_grid(repository=SimpleNamespace(rpc=rpc), verifier=SimpleNamespace(market_store=run.market_store),
                       collected=SimpleNamespace(discovery=run.result), manifest=public,
                       deadline=NOW + timedelta(minutes=2), now=NOW)
    rpc.post.assert_awaited_once()
    assert TEST_KEYS[0] not in caplog.text and "archive unavailable" in caplog.text
    assert public.model_dump_json() == original


@pytest.mark.anyio
async def test_fr_ca_grid_and_analysis_reuse_pinned_context_without_a_grid_device():
    run = Harness(lines=LINES[:1])
    run.request.search_language = "fr"
    run.request.search_device = "desktop"
    run.request.target_market.country_code = "CA"
    run.market.market_snapshot.language = "fr"
    run.market.market_snapshot.device = "desktop"
    run.market.market_snapshot.country_code = "CA"
    run.market.market_snapshot.target_point.country_code = "CA"
    for query_run in run.market.market_snapshot.query_runs:
        for item in [query_run.maps_call, query_run.google_call, *query_run.results]:
            item.language = "fr"
            item.device = "desktop"
            item.country_code = "CA"
    snapshot = await run.run(profile=False)
    assert snapshot.gl == "ca" and snapshot.hl == "fr" and "device" not in snapshot.model_dump_json()
    assert run.lookups == [dict(engine="google_maps", type="place", hl="fr", data_cid=CUSTOMER["data_cid"])]
    confirmed = analyze_request(run.request, run.result.candidates)
    confirmed.local_rank_grid = run.request.local_rank_grid
    assert analysis_discovery_input_digest(confirmed, market=run.market.market_snapshot) == snapshot.input_digest


@pytest.mark.anyio
@pytest.mark.parametrize("cached", [True, False])
async def test_existing_provider_circuit_stops_all_grid_calls_before_claiming(cached):
    run = Harness(breaker=True)
    circuit = run.stage.provider.breaker
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc)
    permit = await circuit.before_call("serpapi", "search:google_maps", now=now)
    await circuit.record_failure(permit, now=now, immediate=True)
    snapshot = await run.run(profile=cached)
    assert snapshot.request_count == 0 and not run.sent and not run.lookups
    assert snapshot.center.lookup_attempts == 0
    assert snapshot.center.fallback_reason == (None if cached else "circuit_open")
    assert all(p.reason == "circuit_open" for b in snapshot.businesses for p in b.points)
    assert not (await run.ledger.state()).claims and run.result.ready_for_confirmation


@pytest.mark.anyio
async def test_corrupt_checkpoint_never_reopens_the_provider_budget():
    run = Harness(lines=LINES[:1])
    snapshot = await run.run()
    await run.redis.delete(run.stage.store.key(snapshot.snapshot_id))
    for key in await run.redis.keys("*:checkpoint:*"):
        value = json.loads(await run.redis.get(key))
        if value.get("direction") == "NW":
            await run.redis.set(key, b'{"direction":"corrupt"}')
    assert await run.run() is None
    assert run.result.local_rank_grid_skip_reason == "unavailable"
    assert len(run.sent) == 9 and run.result.ready_for_confirmation


@pytest.mark.parametrize("data,expected", [
    ({"search_information": {"local_results_state": "Fully empty"}}, "insufficient_local"),
    ({"error": "Google Maps hasn't returned any results for this query."}, "insufficient_local"),
    ({"error": "Other error"}, "failed"),
    ({"local_results": [{"unexpected": True}]}, "failed"),
    ({"search_metadata": {"status": "Error"}, "local_results": []}, "failed"),
])
def test_explicit_empty_page_and_unrecognizable_response_are_not_losses(data, expected):
    point = grade(data)
    assert point.status == expected and point.local_rank is None and not point.qualified


@pytest.mark.anyio
@pytest.mark.parametrize("cached", [False, True])
async def test_overlapping_dispatches_share_one_run_not_six_concurrent_points(cached):
    run = Harness()
    first, second = await asyncio.gather(run.run(profile=cached), run.run(profile=cached))
    assert first is not None and first == second
    assert run.peak == 3 and run.balance_calls == 1 and len(run.sent) == 18
    assert len(run.lookups) == int(not cached)
    assert len((await run.ledger.state()).claims) == first.request_count == 18 + int(not cached)


@pytest.mark.anyio
async def test_grid_deadline_retains_partial_results_and_counts_an_inflight_claim():
    from unittest.mock import AsyncMock
    from app.local_rank_grid.collector import GridCollector, GridPlan

    run = Harness(lines=LINES[:1], concurrency=1)

    async def slow(request):
        if len(run.sent) == 1:
            await asyncio.Future()
        return await run.respond(request)

    run.stage.provider.client_factory = lambda: httpx.AsyncClient(transport=httpx.MockTransport(slow))
    plan = GridPlan(case_id=CASE_ID, input_digest=competitor_discovery_input_digest(run.request),
                    started_at=NOW, center=CENTER, hl="en", gl="us", businesses=run.request.local_rank_grid)
    collector = GridCollector(plan=plan, ledger=run.ledger, checkpoints=run.checkpoints,
                              provider=run.stage.provider, clock=lambda: NOW, concurrency=1, renew=AsyncMock())
    snapshot = await collector.collect(remaining=9, stop_at=asyncio.get_running_loop().time() + 0.5)
    assert snapshot.request_count == 2 and len((await run.ledger.state()).claims) == 2
    points = snapshot.businesses[0].points
    assert points[0].local_rank == 8 and points[1].reason == "outcome_unknown"
    assert all(p.status == "failed" and p.attempts == 0 for p in points[2:])


@pytest.mark.anyio
async def test_preflight_passes_gbp_without_address_only_through_private_cache():
    from app.local_rank_grid.identity import confirmed_profile
    from app.preflight_v22.cache import PreflightCache
    from app.preflight_v22.gbp import GbpLookupResult
    from app.preflight_v22.service import PreflightService
    from test_v22_preflight_service import FakeFetcher, FakeGbpLookup, request_payload, snapshot

    run = Harness()
    candidate = _normalize_candidate(dict(CUSTOMER, website="https://example.com/", service_area_business=True))
    lookup = FakeGbpLookup(GbpLookupResult("found", "GBP_FOUND", "Profile found.", (candidate,)))
    service = PreflightService(fetcher=FakeFetcher(snapshot()), gbp_lookup=lookup,
        cache=PreflightCache(run.redis, prefix=run.market_store.prefix, ttl_seconds=900),
        serpapi_configured=True, pagespeed_configured=False)
    result = await service.run(request_payload())
    assert "40.7383911" not in result.model_dump_json() and "provider_profile" not in result.model_dump_json()
    confirmed = next(x.business for x in result.identity_candidates if x.business.public_gbp_url)
    actual = await confirmed_profile(run.market_store, confirmed)
    assert actual.coordinates.latitude == CENTER.latitude and actual.ids == CENTER.customer
    await service.run(request_payload())
    assert lookup.calls == 1
