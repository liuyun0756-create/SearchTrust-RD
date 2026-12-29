"""End-to-end private projection tests. All evidence is frozen or synthetic."""

from copy import deepcopy
from datetime import timedelta
from types import SimpleNamespace as View
from uuid import UUID

import pytest

from app.core.config import settings
from app.jobs_v22.capability_acquisition_input import build_acquisition_input
from app.jobs_v22.digest import canonical_json_bytes, request_digest
from app.local_rank_grid.comparison import build_local_grid_comparison
from app.local_rank_grid.comparison_models import LocalGridComparison
from app.local_rank_grid.comparison_profiles import customer_profile, rival_profile
from app.local_rank_grid.identity import confirmed_ids
from app.local_rank_grid.rivals import choose_lines, select_rivals
from app.report_v22.public_gbp_models import PublicGbpEntityKey
from test_v22_capability_acquisition_preparation import inputs
from test_v22_grid_distance import CASE_ID, CENTER, CUSTOMER, LINES, NOW, make_grid, request_for
from test_v22_grid_metrics import customer_sample, page, review, source


@pytest.fixture(autouse=True)
def enabled(monkeypatch):
    monkeypatch.setattr(settings, "V22_LOCAL_GRID_ENABLED", True)


def setup(grid, *, mode="hybrid"):
    args, _, _ = inputs()
    _, request = build_acquisition_input(**args)
    req = request_for(LINES)
    req.business_identity.operating_model = mode
    request.business_identity = req.business_identity
    market = next(s.payload for s in request.evidence_input.sources if s.kind == "serp")
    ranking, selection = select_rivals(grid, market, req)
    return dict(public_input=request, selection=selection, candidates=ranking.candidates, confirmation=source("confirmation"))


def compute(grid, **kwargs):
    return build_local_grid_comparison(grid, grid.reference(), **(kwargs or setup(grid)))


def test_patriot_projection_is_repeatable_field_scoped_and_never_exports_raw_evidence():
    grid = make_grid("H", "P")
    args = setup(grid)
    before = canonical_json_bytes(grid), canonical_json_bytes(args["public_input"])
    result = compute(grid, **args)
    raw = canonical_json_bytes(result)
    assert raw == canonical_json_bytes(compute(grid, **args))
    assert before == (canonical_json_bytes(grid), canonical_json_bytes(args["public_input"]))
    assert LocalGridComparison.model_validate_json(raw) == result
    assert result.local_rank_grid_snapshot == grid.reference()
    plumbing, heat = result.businesses
    assert plumbing.main_rival.name == "Deal's Plumbing" and plumbing.closer_target.name == "Spring Plumbing"
    assert heat.main_rival.name == "National Furnace & Air Conditioning"
    assert heat.closer_target.name == "Green's Furnace & Plumbing Co."
    assert [(m.category, m.relevance) for m in heat.closer_target.categories.rival_only] == [
        ("Bathroom remodeler", "other"), ("Boiler supplier", "other"), ("Heating contractor", "relevant")]
    assert plumbing.main_rival.categories.customer.value == ["HVAC contractor", "Plumber"]
    assert plumbing.main_rival.rating.result == "rival_higher" and plumbing.closer_target.rating.result == "equal"
    assert heat.closer_target.rating.result == "rival_lower" and heat.closer_target.review_count.rival.value == 98
    assert plumbing.main_rival.operating_hours["thursday"].result == "different"
    assert plumbing.main_rival.operating_hours["friday"].result == "not_checked"
    assert all(day.result == "equal" for day in heat.main_rival.operating_hours.values())
    assert heat.closer_target.service_page.rival.status == "not_collected"
    assert plumbing.closer_target.reviews_90d.rival.status == "not_collected"
    assert heat.main_rival.profile_link.rival.value.page == "homepage"
    assert heat.main_rival.profile_link.rival.value.path == "/"
    for key in ("cid", "data_id", "place_id", "coordinates", "latitude", "longitude", "address", "listings",
                "provider_search_id", "photo_count", "primary_category", "services", "reply_rate"):
        assert f'"{key}":'.encode() not in raw
    assert all(t not in raw for t in (b"Branch ", b"Visible test address", b"://", b"John Henry", b"Action Plumbing"))
    for line in result.businesses:
        for rival in [line.main_rival, line.closer_target]:
            for metric in [rival.rating, rival.review_count, rival.categories, rival.profile_link, rival.replies,
                           rival.reviews_90d, rival.service_page, *rival.operating_hours.values()]:
                for observation in (metric.customer, metric.rival):
                    assert observation.source.snapshot_id and observation.source.collected_at.tzinfo
                    if observation.source.source == "grid":
                        assert observation.source.snapshot_id == grid.snapshot_id


@pytest.mark.parametrize("change", ["checksum", "id", "row", "case", "foreign_source", "customer", "retained_branch", "selection"])
def test_mismatched_grid_is_not_projected(change):
    grid = make_grid()
    args = setup(grid)
    ref = grid.reference()
    request = args["public_input"]
    if change == "checksum":
        ref.snapshot_checksum = "sha256:" + "f" * 64
    elif change == "id":
        ref.snapshot_id = UUID(int=99)
    elif change == "row":
        grid.businesses[0].points[0].listings[0].rating = 1.5
    elif change == "case":
        request.evidence_input.context.case_id = UUID(int=11)
    elif change == "foreign_source":
        request.evidence_input.sources[0].binding.case_id = UUID(int=1)
    elif change == "customer":
        request.business_identity.public_gbp_url = "https://maps.google.com/?cid=111"
    elif change == "retained_branch":
        request.business_identity = View(public_gbp_url=request.business_identity.public_gbp_url,
                                         selected_branch_ref="wrong-branch")
    else:
        args["selection"].businesses[0].main_rival.name = "Wrong"
    assert build_local_grid_comparison(grid, ref, **args) is None


def test_no_rival_means_no_profile_comparison_and_a_reason():
    def first(data, _):
        data[0] = dict(CUSTOMER, address="Shown")
    line = compute(make_grid("P", change=first)).businesses[0]
    assert line.main_rival is line.closer_target is None
    assert line.no_main_reason == line.no_closer_reason == "no_rival_ahead_at_three_points"
    assert line.distance_check.first.result == "no_lost_points"


def field(value):
    return View(value=value, state="observed" if value is not None else "not_returned")


def saved_public(**overrides):
    fields = View(**(dict(categories=field(["Public category"]), rating=field(2.3), review_count=field(0),
        hours=field({"monday": "8 AM-5 PM"}), address=field("Synthetic public address"),
        website_url=field("https://test.invalid/inner?cid=111"), service_area_business=field(False)) | overrides))
    payload = View(collection_status="succeeded", identity_match_status="matched",
                   record=View(fields=fields, observed_entity_keys=[PublicGbpEntityKey(kind="cid", value=CENTER.customer.cid)]),
                   review_sample=customer_sample())
    return View(kind="public_gbp", payload=payload, binding=View(identity_match_status="matched",
                fetched_at=NOW, snapshot_id=UUID(int=80), case_id=CASE_ID))


def absent(data, _):
    for i, row in enumerate(data):
        if row["cid"] == CENTER.customer.cid:
            # Same name and website, but a different branch.
            data[i] = dict(row, cid="5000", place_id=None, data_id=None, rating=5.0, reviews=900)


@pytest.mark.parametrize("kind", ["cid", "data_id", "place_id"])
def test_customer_absent_uses_only_the_bound_public_profile(kind):
    grid = make_grid("P", change=absent)
    public = saved_public()
    public.payload.record.observed_entity_keys = [PublicGbpEntityKey(kind=kind, value=getattr(CENTER.customer, kind))]
    business = request_for(LINES).business_identity
    business.operating_model = "hybrid"
    profile, visible, _ = customer_profile(grid, {"public_gbp": public}, business, source("confirmation"), [])
    assert visible and profile.rating.value == 2.3 and profile.review_count.value == 0
    assert profile.categories.value == ["Public category"] and profile.rating.source.source == "public_gbp"
    assert profile.link.value.path == "/inner" and profile.hours["monday"].value == "08:00-17:00"
    assert profile.reviews.value.count == 2 and not profile.reviews.value.lower_bound
    public.payload.record.observed_entity_keys = [PublicGbpEntityKey(kind="cid", value="5000")]
    profile, visible, _ = customer_profile(grid, {"public_gbp": public}, business, source("confirmation"), [])
    assert not visible and profile.rating.status == "not_checked" and profile.reviews.status == "not_collected"


def test_latest_nonempty_per_field_does_not_fall_back_to_gbp_when_customer_is_present():
    def edit(data, i):
        for row in data:
            if row["cid"] == CENTER.customer.cid:
                row.update(reviews=100 + i, rating=None if i == 8 else i / 2, website=None)
    grid = make_grid("P", change=edit)
    profile, _, _ = customer_profile(grid, {"public_gbp": saved_public()}, request_for().business_identity,
                                     source("confirmation"), [])
    assert profile.review_count.value == 108 and profile.rating.value == 3.5 and not profile.link.value
    assert profile.review_count.source.collected_at == NOW + timedelta(seconds=8)
    assert profile.rating.source.collected_at == NOW + timedelta(seconds=7)


@pytest.mark.parametrize("kind", ["hidden", "flag", "mode", "resolved_mode"])
def test_hidden_or_pure_service_customer_omits_the_whole_distance_check(kind):
    def edit(data, _):
        if kind == "hidden":
            for row in data:
                if row["cid"] == CENTER.customer.cid:
                    row.pop("address", None)
    grid = make_grid("H", change=edit)
    args = setup(grid, mode="service_area" if kind == "mode" else "hybrid")
    value = args["public_input"]
    if kind == "resolved_mode":
        value.business_identity.operating_model = View(value="service_area")
    value.evidence_input.sources = [s for s in value.evidence_input.sources if s.kind != "public_gbp"] + [
        saved_public(service_area_business=field(kind == "flag"))]
    result = compute(grid, **args).businesses[0]
    assert result.main_rival.rating.result == "rival_higher"
    assert result.distance_check.status == "customer_address_hidden"
    assert not result.distance_check.points and result.distance_check.first is None


def test_time_gap_is_field_specific_and_does_not_mask_other_observations():
    grid = make_grid("P")
    for point in grid.businesses[0].points:
        for row in point.listings:
            if grid.center.customer.matches(row):
                if point.direction == "NW":
                    point.queried_at -= timedelta(hours=25)
                else:
                    row.rating = None
    grid.started_at -= timedelta(hours=25)
    grid.snapshot_checksum = request_digest(grid.model_dump(mode="json", exclude={"snapshot_checksum"}))
    result = compute(grid).businesses[0].main_rival
    assert result.rating.result == "comparison_time_gap"
    assert result.review_count.result == "rival_higher" and result.categories.result == "different"


@pytest.mark.parametrize("mismatch", ["not_selected", "different_profile", "not_matched", "wrong_branch", "conflict", None])
def test_rival_samples_and_site_cannot_follow_a_name_or_domain(mismatch):
    grid = make_grid("P")
    args = setup(grid)
    req = args["public_input"]
    market = next(s.payload for s in req.evidence_input.sources if s.kind == "serp")
    main = choose_lines(grid, market, req.business_identity)[0][0].main
    confirmed = deepcopy(args["candidates"][0])
    cid = confirmed_ids(confirmed.public_gbp_url).cid
    assert cid == main.cid
    profile = View(public_gbp_url=None, provider_place_id=None, provider_data_id=None, provider_cid=cid)
    other = deepcopy(confirmed)
    if mismatch == "different_profile":
        profile.provider_cid = "5555"
    elif mismatch == "wrong_branch":
        other.public_gbp_url = "https://maps.google.com/?cid=5555"
    elif mismatch == "conflict":
        profile.provider_data_id = "0x123:0x555"
    item = View(competitor=other, public_gbp=profile, public_gbp_status="available",
                reviews_status="available", reviews=[review(1)], site_inventory=View(
                    pages=[page("/plumbing", "Plumbing", "Local plumbing")], completed_at=NOW))
    collection = View(kind="competitor", payload=View(competitors=[item]), binding=View(snapshot_id=UUID(int=32),
                     identity_match_status="mismatch" if mismatch == "not_matched" else "matched", fetched_at=NOW))
    result = rival_profile(grid, main, {"competitor": collection},
                           [] if mismatch == "not_selected" else [confirmed], ["plumbing"])
    expected = "not_collected" if mismatch else "observed"
    assert result.reviews.status == result.replies.status == result.site.status == expected
    assert result.rating.value == 4.9 and result.rating.source.source == "grid"


@pytest.mark.anyio
@pytest.mark.parametrize("anyio_backend", ["asyncio"])
@pytest.mark.parametrize("scenario", ["disabled", "calculation", "receipt", "wrong_snapshot"])
async def test_optional_projection_cannot_change_the_committed_manifest(monkeypatch, caplog, scenario):
    from app.local_rank_grid.manifest import AnalysisInputManifestV16, archive_grid
    from test_v22_grid_distance import Harness, replay_comparison

    args, _, _ = inputs()
    manifest, public_input = build_acquisition_input(**args)
    before = canonical_json_bytes(manifest), canonical_json_bytes(public_input)
    run = Harness(replay_comparison, lines=LINES)
    await run.run()
    private = AnalysisInputManifestV16.bind(manifest, run.result)
    calls = []

    async def post(name, body):
        calls.append(name)
        return "wrong" if scenario == "receipt" else private.input_checksum

    def unavailable(*_):
        calls.append("calculate")
        raise RuntimeError("secret-observation")

    if scenario == "disabled":
        monkeypatch.setattr(settings, "V22_LOCAL_GRID_ENABLED", False)
    if scenario == "wrong_snapshot":
        run.result.local_rank_grid_snapshot.snapshot_checksum = "sha256:" + "a" * 64
    monkeypatch.setattr("app.local_rank_grid.comparison.comparison_for_archive", unavailable)
    await archive_grid(repository=View(rpc=View(post=post)), verifier=View(market_store=run.market_store),
                       collected=View(discovery=run.result), manifest=manifest, deadline=NOW + timedelta(minutes=2),
                       now=NOW, public_input=public_input)
    assert before == (canonical_json_bytes(manifest), canonical_json_bytes(public_input))
    assert "secret-observation" not in caplog.text
    assert calls == {"disabled": [], "wrong_snapshot": [], "receipt": ["archive_v22_local_rank_grid"],
                     "calculation": ["archive_v22_local_rank_grid", "calculate"]}[scenario]
