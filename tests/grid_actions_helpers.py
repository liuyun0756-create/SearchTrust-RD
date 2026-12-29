"""Fictional two-line business. Build real frozen inputs; never contact providers."""

from collections import Counter
from dataclasses import replace
from datetime import timedelta
from uuid import UUID

from pydantic import HttpUrl

from app.collectors.site_inventory_models import InventoryCount
from app.jobs_v22.capability_acquisition_input import build_acquisition_input
from app.jobs_v22.digest import canonical_json_bytes, request_digest
from app.local_rank_grid.actions import build_local_grid_actions
from app.local_rank_grid.comparison import build_local_grid_comparison
from app.local_rank_grid.config import CONFIG
from app.local_rank_grid.identity import google_ids
from app.local_rank_grid.models import GridBusinessResult, GridCenter, LocalRankGridSnapshot
from app.local_rank_grid.observation import observe, positions
from app.local_rank_grid.provenance import Source
from app.local_rank_grid.rivals import select_rivals
from app.report_v22.capability import instant
from app.report_v22.public_gbp_models import CustomerPublicGbpSnapshotV2
from site_business_helpers import business_html, source
from test_v22_capability_acquisition_preparation import inputs
from test_v22_competitor_models import NOW
from test_v22_site_inventory_models import page


NAME = "Copper Finch Home Services"
ROOT = "https://example.test/"
LINK = ROOT + "drain-cleaning/"
PROFILE = "https://www.google.com/maps/place/Copper+Finch+Home+Services"
LINES = [("plumbing", "drain cleaning"), ("hvac", "furnace repair")]


def inventory(name=NAME, phone="(512) 555-0101", hours="Monday-Friday 8 AM-5 PM", extra=""):
    html = business_html(name=name, telephone=phone) + f"<h3>Business hours</h3><p>{hours}</p>" + extra
    saved = source(html).payload
    saved.pages[0].title = name
    saved.pages[0].h1 = "Welcome"
    detail = page(LINK)
    detail.page_type = "service_detail"
    detail.title, detail.h1 = "Our solutions | " + name, "Clear the blockage"
    saved.pages.append(detail)
    for path in ("team", "gallery", "careers", "faq"):
        other = page(ROOT + path + "/")
        other.page_type = "other"
        other.title, other.h1 = path.title() + " | " + name, path.title()
        saved.pages.append(other)
    saved.discovered_url_count = saved.structurally_checked_count = len(saved.pages)
    saved.source_counts[0].count = len(saved.pages)
    saved.page_type_counts = [InventoryCount(label=k, count=v)
                              for k, v in Counter(p.page_type for p in saved.pages).items()]
    return saved


def public_inputs(*, name=NAME, profile=PROFILE, google_phone="+1 512 555 0100", google_hours=None, **site):
    args, _, _ = inputs()
    request = args["request"]
    request.business_identity.business_name = name
    request.target_market.region, request.target_market.city = "TX", "Austin"
    request.business_identity.primary_location = request.target_market
    args["job_id"] = args["collected"].competitor_collection.job_id = UUID(int=5001)
    args["user_id"] = args["business"].user_id = UUID(int=5002)
    args["business"].id = UUID(int=5003)
    saved = args["collected"].customer_public_gbp
    url = HttpUrl(profile + "?cid=12345")
    request.business_identity.public_gbp_url = saved.reference.public_gbp_url = url
    saved.snapshot.request_target.public_gbp_url = saved.snapshot.record.observed_public_gbp_url = url
    saved.snapshot.subject_reference_checksum = request_digest(saved.reference)
    raw = saved.snapshot.model_dump(mode="json")
    raw["schema_version"] = "customer_public_gbp_snapshot_v2"
    fields = dict(business_name=name, phone=google_phone, website_url=LINK,
                  categories=["Plumber", "HVAC contractor"], rating=4.2, review_count=55,
                  operating_hours=google_hours or {"monday": "9 AM-6 PM", "friday": "9 AM-6 PM"},
                  hours=None, photo_count=None)
    raw["record"]["fields"].update({
        key: dict(state="observed" if val is not None else "not_returned", value=val) for key, val in fields.items()
    })
    saved.snapshot = CustomerPublicGbpSnapshotV2.model_validate_json(canonical_json_bytes(raw))
    saved.schema_version = "customer_public_gbp_checkpoint_v2"
    args["collected"] = replace(args["collected"], site_inventory=inventory(name=name, **site))
    manifest, public = build_acquisition_input(**args)
    return request, manifest, public


def fictional_grid(request, first_on=None):
    market = request.target_market
    center = GridCenter(center_source="business", latitude=market.latitude, longitude=market.longitude,
                        customer=google_ids(dict(cid="12345", place_id="fixture-customer-place")))
    coords = dict(latitude=market.latitude, longitude=market.longitude)
    lines = []
    for k, (key, query) in enumerate(LINES):
        service = ("Plumber", "HVAC contractor")[k]
        rival = ("Fox Creek Drain Works", "Cedar Vale Mechanical")[k]
        rows = [dict(title=rival if i == 0 else f"Example {key} {i}", cid=str(20000 + k * 100 + i),
                     type=service, types=[service, "Heating contractor"] if k and i < 5 else [service],
                     website=f"https://provider-{k}-{i}.test/", gps_coordinates=coords,
                     rating=4.8, reviews=161 + k * 66, address="Synthetic address")
                for i in range(19)]
        rows.insert(8, dict(title=request.business_identity.business_name, website=LINK, cid="12345",
                            type=service, types=["Plumber", "HVAC contractor"], reviews=55,
                            rating=4.2, gps_coordinates=coords))
        points = []
        for j, p in enumerate(positions(center)):
            ordered = [rows[8], *rows[:8], *rows[9:]] if key == first_on and j == 0 else rows
            points.append(observe({"local_results": ordered}, center=center, point=p, attempts=1,
                                  queried_at=NOW + timedelta(seconds=k * 9 + j)))
        lines.append(GridBusinessResult(business_line_id=key, query=query, points=points,
                                        qualified_points=9, can_conclude=True))
    grid = dict(schema_version="local_rank_grid_snapshot_v2", config_version=CONFIG.schema_version,
                snapshot_id=str(UUID(int=5004)), case_id=str(request.case_id), input_digest=request_digest(LINES),
                center=center.model_dump(mode="json"), distance_check_eligible=True, hl="en", gl="us",
                started_at=NOW.isoformat().replace("+00:00", "Z"),
                completed_at=(NOW + timedelta(seconds=18)).isoformat().replace("+00:00", "Z"),
                request_count=18, businesses=[line.model_dump(mode="json") for line in lines])
    return LocalRankGridSnapshot.model_validate_json(canonical_json_bytes(dict(grid, snapshot_checksum=request_digest(grid))))


def frozen(*, first_on=None, **kwargs):
    req, manifest, public = public_inputs(**kwargs)
    grid = fictional_grid(req, first_on)
    market = next(s.payload for s in public.evidence_input.sources if s.kind == "serp")
    ranking, selection = select_rivals(grid, market, req)
    confirmation = Source(source="confirmation", snapshot_id=manifest.id, path="/business_identity/operating_model",
                          collected_at=instant(manifest.business.confirmed_at))
    comparison = build_local_grid_comparison(grid, grid.reference(), public_input=public,
        selection=selection, candidates=ranking.candidates, confirmation=confirmation)
    assert comparison
    return dict(grid=grid, comparison=comparison, comparison_checksum=request_digest(comparison),
                public_input=public, manifest=manifest)


def fictional_plan(**kwargs):
    return build_local_grid_actions(**frozen(**kwargs))
