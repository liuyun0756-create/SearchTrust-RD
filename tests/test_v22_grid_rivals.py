"""Offline regression set: #46 13z (P/H) and #45 14z (A/D), no external lookups."""

import json
import random
from copy import deepcopy
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from pydantic import ValidationError

from app.api.v2.competitor_models import CompetitorDiscoveryResult
from app.competitors_v22.collection_stage import CheckpointedCompetitorCollectionStage
from app.competitors_v22.public_profile_stage import CheckpointedPublicProfileStage, SharedProviderAttemptBudget
from app.competitors_v22.selection import DiscoverySelectionError, RedisDiscoveryVerifier
from app.competitors_v22.store import CompetitorDiscoveryStore
from app.core.config import settings
from app.jobs_v22.digest import canonical_json_bytes
from app.local_rank_grid.models import GridBusinessResult
from app.local_rank_grid.observation import observe
from app.local_rank_grid.rivals import select_rivals
from test_v22_competitor_candidates import business_records, snapshot
from test_v22_competitor_collection_stage import UnavailableSiteStage
from test_v22_competitor_discovery_service import market_with_three_competitors
from test_v22_competitor_models import CASE_ID, JOB_ID, NOW
from test_v22_competitor_selection import analyze_request
from test_v22_local_rank_grid import CENTER, CONFIG, CUSTOMER, Harness, POINTS, request_for


# Positions are indexes into a stripped catalogue. Alias numbers preserve CID order;
# unrelated names/hosts, raw Google IDs, provider metadata and exact locations are omitted.
DATA = json.loads((Path(__file__).parent / "fixtures/local_rank_grid/patriot-rivals.json").read_text())
LINES = [dict(business_line_id="plumbing", query="plumber"), dict(business_line_id="hvac", query="furnace repair")]


@pytest.fixture(autouse=True)
def enabled(monkeypatch):
    monkeypatch.setattr(settings, "V22_LOCAL_GRID_ENABLED", True)


@pytest.fixture
def anyio_backend():
    return "asyncio"


def rows(group, index):
    result = []
    for number in DATA["points"][group][index]:
        cid, name, category, count, host, locality = DATA["listings"][number]
        row = dict(title=name or f"Branch {cid}", type=category, reviews=count,
                   website=f"https://{host}/" if host else None, cid=str(100000 + cid),
                   gps_coordinates=dict(CUSTOMER["gps_coordinates"]))
        if name == CUSTOMER["title"]:
            row.update(cid=CUSTOMER["data_cid"], place_id=CUSTOMER["place_id"], data_id=CUSTOMER["data_id"])
        if locality == "remote":
            row["gps_coordinates"]["latitude"] += 4
        result.append(row)
    return result


def replay(group, direction, _attempt):
    return httpx.Response(200, json={"local_results": rows(group, CONFIG.directions.index(direction))})


def grid_line(group="P", transform=None):
    points = []
    for i, point in enumerate(POINTS):
        data = rows(group, i)
        if transform:
            transform(data, i)
        points.append(observe({"local_results": data}, center=CENTER, point=point, attempts=1,
                              queried_at=NOW + timedelta(seconds=i)))
    count = sum(p.qualified for p in points)
    return GridBusinessResult(**LINES[int(group == "H")], points=points, qualified_points=count,
                              can_conclude=count >= CONFIG.min_qualified)


def project(*lines, market=None):
    grid = SimpleNamespace(businesses=lines, center=CENTER, started_at=NOW)
    return select_rivals(grid, market or market_with_three_competitors(), request_for(LINES))


def names(ranking):
    return [c.business_name.split()[0] for c in ranking.candidates]


def test_patriot_two_services_panel_and_alternates():
    ranking, rivals = project(grid_line("H"), grid_line())
    plumbing, heat = rivals.businesses
    assert (plumbing.main_rival.name, plumbing.main_rival.ahead_points, plumbing.main_rival.first_place_points) == (
        "Deal's Plumbing", 5, 1)
    assert (plumbing.closer_target.name, plumbing.closer_target.ahead_points) == ("Spring Plumbing", 5)
    assert (heat.main_rival.name, heat.main_rival.ahead_points) == ("National Furnace & Air Conditioning", 9)
    assert (heat.closer_target.name, heat.closer_target.ahead_points, heat.closer_target.review_count) == (
        "Green's Furnace & Plumbing Co.", 7, 98)
    assert [(b.qualified_points, b.top_3_points, b.top_10_points, b.top_20_points) for b in rivals.businesses] == [
        (9, 2, 6, 8), (9, 0, 3, 5)]
    assert names(ranking)[:4] == ["Deal's", "National", "Green's", "Spring"]
    assert [str(c.website_url) for c in ranking.candidates[:3]] == [
        "https://dealsplumbing.com/", "https://nationalfurnace.net/", "https://callgreens.com/"]
    assert [e.competitor_id for e in rivals.recommended] == [
        plumbing.main_rival.competitor_id, heat.main_rival.competitor_id, heat.closer_target.competitor_id]
    assert plumbing.closer_target.competitor_id is None
    assert [c.source for c in rivals.alternates] == ["grid", "panel_order", "panel_order"]
    assert len(ranking.candidates) == 6 and "not the grid" in ranking.candidates[-1].relevance_reason
    assert ranking.candidates[1].relevance_reason == 'Ahead of Example Plumbing at 9 of 9 checked points for "furnace repair"'
    # John Henry's leads three times (more firsts than Deal's), but only at three points.
    lead = [r for p in grid_line().points for r in p.listings
            if r.name.startswith("John Henry") and r.rank < (p.local_rank or 21)]
    assert [r.rank for r in lead] == [1, 1, 1] and "John" not in names(ranking)


@pytest.mark.parametrize("group", ["A", "D"])
def test_patriot_two_14z_days_keep_action(group):
    _, result = project(grid_line(group))
    rival = result.businesses[0].main_rival
    assert rival.name.startswith("Action Plumbing") and rival.ahead_points == 6


def test_point_listing_and_service_order_do_not_change_the_panel():
    lines = [grid_line(), grid_line("H")]
    expected, summary = project(*lines)
    for seed in range(10):
        rng = random.Random(seed)
        rng.shuffle(lines)
        for line in lines:
            rng.shuffle(line.points)
            for point in line.points:
                rng.shuffle(point.listings)
        ranking, rivals = project(*lines)
        assert ranking.candidates == expected.candidates and rivals == summary


def artificial(first, second, *, mutate=None, own=100, review_a=90, review_b=80, group="P", absent=False):
    def replace(data, i):
        data[:] = [dict(title=f"Unknown {n}", gps_coordinates=CUSTOMER["gps_coordinates"]) for n in range(20)]
        if not absent:
            data[-1] = dict(CUSTOMER, reviews=own)
        for placements, name, count, cid in [(first, "Red", review_a, "120"), (second, "Blue", review_b, "101")]:
            if len(placements) > i and placements[i]:
                data[placements[i] - 1] = dict(title=name, reviews=count, cid=cid,
                    website=f"https://{name.lower()}.example/", type="Plumber" if group == "P" else "Heating contractor",
                    gps_coordinates=CUSTOMER["gps_coordinates"])
        if mutate:
            mutate(data, i)
    return grid_line(group, replace)


@pytest.mark.parametrize("first,second,a,b,winner", [
    ([7, 7, 7, 7], [1, 1, 1], 500, 100, "Red"),  # points first
    ([1, 9, 9], [2, 2, 2], 500, 100, "Red"),  # first places
    ([3, 3, 9], [2, 4, 4], 500, 100, "Red"),  # top three
    ([5, 5, 5], [6, 6, 4], 500, 100, "Red"),  # mean
    ([5, 5, 5], [6, 6, 3], 90, 100, "Blue"),  # top three beats equal mean
    ([5, 5, 5], [4, 4, 7], 90, 115, "Red"),  # review gap
    ([5, 5, 5], [4, 4, 7], 90, None, "Red"),  # missing last
    ([5, 5, 5], [4, 4, 7], 90, 110, "Blue"),  # CID
])
def test_comparison_levels(first, second, a, b, winner):
    _, summary = project(artificial(first, second, review_a=a, review_b=b))
    assert summary.businesses[0].main_rival.name == winner


def test_customer_missing_local_ranks_unknowns_and_duplicate_votes():
    def change(data, i):
        data[0]["gps_coordinates"] = dict(latitude=45, longitude=-96)
        data[1].pop("gps_coordinates")
        data[4] = deepcopy(data[3])
    _, summary = project(artificial([4] * 3, [3] * 2, mutate=change, absent=True))
    row = summary.businesses[0]
    assert row.top_20_points == 0 and row.main_rival.ahead_points == 3
    assert row.main_rival.first_place_points == 0 and row.closer_target is None
    assert row.no_closer_reason == "customer_reviews_unavailable"


@pytest.mark.parametrize("count", [5, 6])
def test_no_inference_from_insufficient_or_failed_points(count):
    def change(data, i):
        if i >= count:
            data[:] = [] if i % 2 else [{"unexpected": "failure"}]
    _, summary = project(artificial([1] * 9, [3] * 9, mutate=change))
    row = summary.businesses[0]
    assert row.qualified_points == row.top_20_points == count
    if count == 5:
        assert row.main_rival is row.closer_target is None
        assert row.no_main_reason == "insufficient_qualified_points"
    else:
        assert row.main_rival.ahead_points == row.closer_target.ahead_points == 6


def test_no_one_ahead_three_times_and_same_rival_wins_twice():
    ranking, summary = project(artificial([1, 1], [2, 2]))
    assert summary.businesses[0].no_main_reason == "no_rival_ahead_at_three_points"
    assert len(ranking.candidates) == 3 and all(p.source == "panel_order" for p in summary.recommended)
    ranking, summary = project(artificial([1]*4, []), artificial([2]*3, [], group="H"))
    assert names(ranking).count("Red") == 1
    assert summary.businesses[0].main_rival.competitor_id == summary.businesses[1].main_rival.competitor_id
    assert ranking.candidates[0].query_appearance_count == 2


@pytest.mark.parametrize("site", [None, "https://biz.yelp.com/123", "https://www.facebook.com/a"])
def test_unusable_site_stays_a_rival_but_never_a_website(site):
    def change(data, _i):
        data[0]["website"] = site
    ranking, summary = project(artificial([1]*9, [2]*4, mutate=change))
    assert summary.businesses[0].main_rival.name == "Red"
    assert summary.businesses[0].main_rival.competitor_id is None
    assert "Red" not in names(ranking) and len(summary.recommended) == 3
    assert summary.recommended[1].source == "panel_order"


@pytest.mark.parametrize("kind", ["other_line", "no_cid", "self_domain", "self_id", "conflict", "two_places",
                                  "two_cids", "missing_location", "remote"])
def test_exclusions(kind):
    def change(data, i):
        red = data[0]
        if kind == "other_line":
            red["type"] = "HVAC contractor"
        if kind == "no_cid":
            red.pop("cid")
        if kind == "self_domain":
            red["website"] = "https://www.example.test/contact"
        if kind == "self_id":
            red["place_id"] = CUSTOMER["place_id"]
        if kind == "conflict":
            red["data_cid"] = "12345"
        if kind == "two_places":
            red["place_id"] = "PlaceOne" if i else "PlaceTwo"
        if kind == "two_cids":
            red["place_id"] = "PlaceOne"
            data[10].update(cid="222", place_id="PlaceOne")
        if kind == "missing_location":
            red.pop("gps_coordinates")
        if kind == "remote":
            red["gps_coordinates"] = dict(latitude=50, longitude=-90)
    ranking, summary = project(artificial([1]*9, [3]*4, mutate=change))
    assert summary.businesses[0].main_rival.name == "Blue" and "Red" not in names(ranking)


def test_same_website_keeps_stronger_branch_without_adding_its_reviews():
    def shared(data, _i):
        data[1]["website"] = "http://www.red.example/second"
    ranking, summary = project(artificial([1]*9, [2]*9, review_a=300, review_b=40, mutate=shared))
    assert names(ranking).count("Red") == 1 and "Blue" not in names(ranking)
    assert summary.businesses[0].main_rival.review_count == 300 and summary.businesses[0].closer_target is None


@pytest.mark.parametrize("own,other,selected", [(100, 150, True), (100, 151, False), (None, 120, False),
                                              (100, None, False), (0, 0, True), (0, 1, False)])
def test_closer_boundary(own, other, selected):
    _, summary = project(artificial([1]*9, [2]*3, own=own, review_b=other))
    assert bool(summary.businesses[0].closer_target) == selected


def test_review_priority_latest_qualified_then_same_id_market_never_same_name():
    market_rows = business_records(CUSTOMER["title"], "others.example", 715)
    for r in market_rows:
        r.review_count = 500
    line = artificial([1]*9, [2]*9, review_b=150, absent=True)
    assert not project(line, market=snapshot(market_rows))[1].businesses[0].closer_target
    for r in market_rows:
        r.provider_place_id = CUSTOMER["place_id"]
        r.provider_cid = CUSTOMER["data_cid"]
        r.provider_data_id = CUSTOMER["data_id"]
    assert project(line, market=snapshot(market_rows))[1].businesses[0].closer_target.name == "Blue"

    def change(data, i):
        data[-1]["reviews"] = 99 if i == 7 else None if i == 8 else 120
    line = artificial([1]*9, [2]*9, review_b=150, mutate=change)
    assert not project(line, market=snapshot(market_rows))[1].businesses[0].closer_target


async def discover(run, now=NOW):
    store = CompetitorDiscoveryStore(run.redis, prefix="grid-test", state_ttl_seconds=604800)
    await store.register_job(discovery_job_id=JOB_ID, case_id=CASE_ID, idempotency_key="grid-digest-1",
                             request_payload=run.request.model_dump(mode="json"), now=now)
    await store.transition(JOB_ID, status="running", stage="collecting_market", progress=1, message="Collecting.",
                           now=now, attempt_count=1)
    await run.run()
    await store.transition(JOB_ID, status="succeeded", stage="completed", progress=100, message="Done.",
                           now=now, result=run.result)
    return RedisDiscoveryVerifier(store=store, market_store=run.market_store)


@pytest.mark.anyio
async def test_persisted_panel_rejects_tampered_rivals_and_supports_replacement():
    run = Harness(replay, lines=LINES)
    verifier = await discover(run)
    state = await verifier.store.require_state(JOB_ID)
    found = state.result
    stripped = state.model_dump(mode="json")
    del stripped["result"]["local_rank_grid_rivals"]
    with pytest.raises(ValidationError, match="stored grid selection changed"):
        type(state).model_validate_json(canonical_json_bytes(stripped))
    assert found == run.result and found.local_rank_grid_rivals is not None
    for field in ("latitude", "longitude", "raw_rank", "listings", "provider_search_id"):
        assert field not in found.model_dump_json()
    for key in ("name", "review_count", "ahead_points", "first_place_points"):
        edited = found.model_dump(mode="json")
        record = edited["local_rank_grid_rivals"]["businesses"][0]["main_rival"]
        record[key] = "Changed" if key == "name" else record[key] + 1
        with pytest.raises(ValidationError, match="digest mismatch"):
            CompetitorDiscoveryResult.model_validate_json(canonical_json_bytes(edited))
    replaced = analyze_request(run.request, found.candidates[1:4])
    replaced.local_rank_grid = run.request.local_rank_grid
    link = await verifier.verify(discovery_id=JOB_ID, request=replaced, now=NOW)
    assert link.candidate_digest == found.candidate_digest
    assert link.local_rank_grid_snapshot == found.local_rank_grid_snapshot
    replaced.competitors[0].business_name = "Injected"
    with pytest.raises(DiscoverySelectionError):
        await verifier.verify(discovery_id=JOB_ID, request=replaced, now=NOW)


@pytest.mark.anyio
async def test_grid_only_peer_reaches_detail_reviews_and_replay_without_changing_market():
    run = Harness(replay, lines=LINES)
    verifier = await discover(run)
    found = run.result
    request = analyze_request(run.request, found.candidates)
    request.local_rank_grid = run.request.local_rank_grid
    shared = await verifier.market_store.get(input_digest=found.input_digest, now=NOW,
                                             snapshot_id=found.market_snapshot_id)
    original = shared.snapshot.model_dump_json()
    assert all(c.business_name not in original for c in request.competitors)
    calls = []

    async def fake(params, *, before_attempt, after_attempt):
        await before_attempt(1, "fake")
        await after_attempt(1, "fake", None)
        calls.append(params)
        if params["engine"] == "google_maps_reviews":
            return {"reviews": [{"review_id": "1", "rating": 4}]}
        assert params["type"] == "place" and set(params) == {"engine", "type", "hl", "data_cid"}
        cid = params["data_cid"]
        match = next(c for c in request.competitors if str(c.public_gbp_url).endswith("=" + cid))
        return {"place_results": {"title": match.business_name, "website": str(match.website_url),
                                  "data_cid": cid, "data_id": f"0x123:{hex(int(cid))}", "reviews": 0}}

    stage = CheckpointedCompetitorCollectionStage(site_stage=UnavailableSiteStage(),
        profile_stage=CheckpointedPublicProfileStage(SimpleNamespace(request=fake), clock=lambda: NOW), clock=lambda: NOW)
    kwargs = dict(job_id=uuid4(), request=request, discovery=found, shared_market=shared, checkpoints=run.checkpoints)
    output = await stage.collect(**kwargs)
    assert output == await stage.collect(**kwargs) and len(calls) == 6
    assert shared.snapshot.model_dump_json() == original
    for row in output.competitors:
        assert row.public_gbp.review_count == 0 and row.public_gbp.request_record_id
        assert row.public_gbp_status == row.reviews_status == "available" and len(row.reviews) == 1
        assert str(row.competitor.public_gbp_url).endswith("=" + row.public_gbp.provider_cid)


def test_no_website_rival_is_not_reintroduced_by_market_or_its_cached_site():
    def no_site(data, _i):
        data[0].update(cid="1810", website=None)
    ranking, summary = project(artificial([1]*9, [], mutate=no_site))
    assert summary.businesses[0].main_rival.competitor_id is None
    assert len(ranking.candidates) == 2 and "Alpha" not in names(ranking)
    assert all(entry.source == "panel_order" for entry in summary.recommended)


def test_market_conflict_disqualifies_the_whole_branch_not_just_one_observation():
    def conflicting(data, _i):
        data[0].update(cid="1810", place_id="AnotherPlaceId")
    ranking, summary = project(artificial([1]*9, [3]*4, mutate=conflicting))
    assert summary.businesses[0].main_rival.name == "Blue"
    assert not {"Alpha", "Red"}.intersection(names(ranking))


@pytest.mark.anyio
@pytest.mark.parametrize("failure", ["no_authority", "wrong_cid", "wrong_domain", "conflicting_ids", "no_ids"])
async def test_absent_14z_peer_cannot_borrow_another_profiles_reviews(failure):
    run = Harness(replay, lines=LINES)
    ranking, _ = project(grid_line())
    peer = analyze_request(run.request, ranking.candidates).competitors[0]
    calls = []

    async def fake(params, *, before_attempt, after_attempt):
        calls.append(params)
        await before_attempt(1, "fake")
        await after_attempt(1, "fake", None)
        assert params["type"] == "place"
        detail = dict(title=peer.business_name, data_cid=params["data_cid"], website=str(peer.website_url))
        if failure == "wrong_cid":
            detail["data_cid"] = "123"
        if failure == "wrong_domain":
            detail["website"] = "https://other.example/"
        if failure == "conflicting_ids":
            detail["data_id"] = "0x123:0x456"
        if failure == "no_ids":
            del detail["data_cid"]
        return {"place_results": detail}

    job = uuid4()
    stage = CheckpointedPublicProfileStage(SimpleNamespace(request=fake), clock=lambda: NOW)
    output = await stage.collect_one(job_id=job, competitor=peer, market_snapshot=market_with_three_competitors(),
        language="en", checkpoints=run.checkpoints, budget=SharedProviderAttemptBudget(run.checkpoints, job),
        grid_candidate=failure != "no_authority")
    assert output.profile is None and output.reviews == () and not output.identity_traceable
    assert len(calls) == (0 if failure == "no_authority" else 1)


@pytest.mark.anyio
async def test_wholly_failed_grid_keeps_old_panel_and_does_not_emit_rivals():
    def fail(*_args):
        return httpx.Response(200, json={"local_results": [{"bad": True}]})
    run = Harness(fail, lines=LINES)
    run.request.industry_v26 = True
    verifier = await discover(run)
    assert run.result.local_rank_grid_snapshot is not None
    grid = await run.stage.store.get(run.result.local_rank_grid_snapshot.snapshot_id, case_id=CASE_ID,
                                     input_digest=run.result.input_digest)
    assert all(point.status == "failed" for line in grid.businesses for point in line.points)
    assert "local_rank_grid_rivals" not in run.result.model_dump(mode="json")
    old = Harness(lines=LINES)
    old.request.industry_v26 = True
    old.request.local_rank_grid = None
    await old.run()
    assert run.result.candidates == old.result.candidates and len(run.result.candidates) == 3
    request = analyze_request(run.request, run.result.candidates, count=2)
    request.local_rank_grid = run.request.local_rank_grid
    with pytest.raises(DiscoverySelectionError):
        await verifier.verify(discovery_id=JOB_ID, request=request, now=NOW)
