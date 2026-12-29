"""Combine previously anonymized positions (#47) and aliases (#48) by point and rank."""

from copy import deepcopy
from datetime import timedelta
import json
from pathlib import Path
from uuid import UUID

import httpx
import pytest

from app.core.config import settings
from app.jobs_v22.digest import canonical_json_bytes, request_digest
from app.local_rank_grid.distance import check_distance, distance_result
from app.local_rank_grid.models import LocalRankGridSnapshot
from app.local_rank_grid.observation import distance_km
from app.local_rank_grid.provenance import grid_source
from app.local_rank_grid.rivals import choose_lines
from app.report_v22.opening_hours import DAYS
from test_v22_competitor_discovery_service import market_with_three_competitors
from test_v22_competitor_models import CASE_ID, NOW
from test_v22_grid_rivals import DATA, LINES, grid_line, request_for, rows
from test_v22_local_rank_grid import CONFIG, CENTER, CUSTOMER, Harness, payload


EXTRA = json.loads((Path(__file__).parent / "fixtures/local_rank_grid/patriot-comparison.json").read_text())


@pytest.fixture(autouse=True)
def enabled(monkeypatch):
    monkeypatch.setattr(settings, "V22_LOCAL_GRID_ENABLED", True)


def fill_fields(group, data, index):
    positions = payload(group, CONFIG.directions[index])["local_results"]
    for alias, item, location in zip(DATA["points"][group][index], data, positions, strict=True):
        number = DATA["listings"][alias][0]
        item["gps_coordinates"] = location["gps_coordinates"]
        if number not in EXTRA["hidden"]:
            item["address"] = "Visible test address"
        rating, types, pattern = EXTRA["profiles"].get(str(number), [None, [item["type"]], "weekdays"])
        item.update(rating=rating, types=types if group == "P" else types[::-1])
        if number not in EXTRA["hours_missing"]:
            schedule = {d: "Open 24 hours" if pattern == "all_day" else
                        "8 AM–5 PM" if i < 5 else "Closed" for i, d in enumerate(DAYS)}
            schedule["thursday"] += " (New Year's Eve might affect these hours)"
            if pattern == "holiday":
                schedule["friday"] = "Closed (New Year's Day hours)"
            item["operating_hours"] = schedule


def replay_comparison(group, direction, _attempt):
    index = CONFIG.directions.index(direction)
    data = rows(group, index)
    fill_fields(group, data, index)
    return httpx.Response(200, json={"local_results": data})


def make_grid(*groups, change=None, center=None):
    lines = []
    for group in groups or ("P", "H"):
        def prepare(data, index):
            fill_fields(group, data, index)
            if change:
                change(data, index)
        lines.append(grid_line(group, prepare))
    center = center or deepcopy(CENTER)
    body = dict(
        schema_version="local_rank_grid_snapshot_v2", config_version=CONFIG.schema_version,
        snapshot_id=str(UUID(int=49)), case_id=str(CASE_ID), input_digest=request_digest(LINES),
        hl="en", gl="us", center=center.model_dump(mode="json"),
        distance_check_eligible=center.center_source == "business",
        started_at=NOW.isoformat().replace("+00:00", "Z"),
        completed_at=(NOW + timedelta(seconds=10)).isoformat().replace("+00:00", "Z"),
        request_count=len(lines) * 9 + center.lookup_attempts,
        businesses=[line.model_dump(mode="json") for line in lines],
    )
    return LocalRankGridSnapshot.model_validate_json(canonical_json_bytes(dict(body, snapshot_checksum=request_digest(body))))


def chosen(grid):
    return choose_lines(grid, market_with_three_competitors(), request_for(LINES).business_identity)[0]


def evaluate(grid, public=True):
    return check_distance(grid, chosen(grid)[0], public_address=public, address_sources=[grid_source(grid)])


@pytest.mark.parametrize("group,expected,totals", [
    ("P", ["Y--", "Y?Y", "N?Y", "Y?N", "N?N", "??N", "Y--", "N--", "N--"],
        [(4, 4, 1), (0, 0, 5), (2, 3, 0)]),
    ("H", ["YYY", "YNN", "NN-", "YYY", "NNN", "NNN", "YNY", "NN-", "YNN"],
        [(5, 4, 0), (2, 7, 0), (3, 4, 0)]),
])
def test_every_patriot_distance_cell_leader_and_rollup(group, expected, totals):
    grid = make_grid(group)
    result = evaluate(grid)
    symbols = {"distance_can_explain": "Y", "distance_cannot_explain": "N", "not_ahead": "-", "cannot_tell": "?"}
    columns = ("first", "main_rival", "closer_target")
    assert result.status == "checked" and len(result.points) == 9
    for index, point in enumerate(result.points):
        assert point.direction == CONFIG.directions[index]
        assert "".join(symbols[getattr(point, k).result] for k in columns) == expected[index], point.direction
        raw = grid.businesses[0].points[index]
        first = raw.listings[int(point.first.source.path.rsplit("/", 1)[1])]
        assert first.cid == str(100000 + EXTRA["first_aliases"][group][index])
        assert point.source.collected_at == raw.queried_at
        assert point.customer_km == round(distance_km(raw, grid.center), 1)
        if point.first.result != "cannot_tell":
            assert point.first.rival_km == round(distance_km(raw, first.coordinates), 1)
        if group == "P" and point.direction == "SE":
            assert distance_km(raw, grid.center) - distance_km(raw, first.coordinates) == pytest.approx(0.40, abs=0.02)
    for key, counts in zip(columns, totals, strict=True):
        summary = getattr(result, key)
        assert (summary.can_explain, summary.cannot_explain, summary.cannot_tell) == counts
        assert summary.lost_points == sum(counts)
        assert summary.result == ("inconclusive" if counts[2] == 5 else "distance_alone_does_not_explain")


@pytest.mark.parametrize("gap,expected", [(0.49, False), (0.50, False), (0.51, True), (-1.0, False)])
def test_strict_distance_threshold(gap, expected):
    assert distance_result(8.0, 8.0 - gap) == ("distance_can_explain" if expected else "distance_cannot_explain")


@pytest.mark.parametrize("missing", ["gps_coordinates", "address"])
def test_unknown_leader_stays_first_without_a_distance(missing):
    def hide(data, _):
        data[0].pop(missing, None)
    result = evaluate(make_grid("H", change=hide))
    assert all(p.first.result == "cannot_tell" and p.first.rival_km is None for p in result.points)
    assert result.first.cannot_tell == 9 and result.first.result == "inconclusive"


def test_skip_city_hidden_or_insufficient():
    city = CENTER.model_copy(update=dict(center_source="city", fallback_reason="unavailable"))
    assert evaluate(make_grid("P", center=city)).status == "city_center"
    assert evaluate(make_grid("P"), public=False).status == "customer_address_hidden"
    def shorten(data, index):
        if index < 4:
            del data[10:]
    result = evaluate(make_grid("P", change=shorten))
    assert result.status == "insufficient_qualified_points" and not result.points and result.first is None


def test_remote_leader_does_not_count_and_customer_first_is_not_a_loss():
    def first(data, _):
        data[0]["gps_coordinates"] = dict(latitude=0, longitude=1)
        data[1] = dict(CUSTOMER, address="Visible")
    result = evaluate(make_grid("P", change=first))
    assert result.points == [] and result.first.result == "no_lost_points" and result.first.lost_points == 0
    assert result.main_rival is None and result.closer_target is None


def test_remote_leader_is_replaced_and_ineligible_points_never_enter_counts():
    def remote(data, index):
        if index >= 6:
            del data[10:]
        else:
            data[0]["gps_coordinates"] = dict(latitude=0, longitude=1)
            data[1] = dict(title="First local", address="Visible", gps_coordinates={
                k: getattr(CENTER, k) for k in ("latitude", "longitude")})
    result = evaluate(make_grid("P", change=remote))
    assert len(result.points) == 6 and all(p.first.source.path.endswith("/listings/1") for p in result.points)
    assert result.first.cannot_explain == 6


def test_all_lost_explainable_excludes_first_places():
    def positions(data, index):
        if index:
            data[0] = dict(CUSTOMER, address="Visible")
        else:
            data[0]["gps_coordinates"] = {k: getattr(point, k) for k in ("latitude", "longitude")}
    point = make_grid("P").businesses[0].points[0]
    result = evaluate(make_grid("P", change=positions))
    assert len(result.points) == 1 and result.first.result == "distance_can_explain_all"


@pytest.mark.anyio
@pytest.mark.parametrize("anyio_backend", ["asyncio"])
async def test_complete_bounded_anonymous_snapshot_and_no_extra_lookups():
    run = Harness(replay_comparison, lines=LINES)
    grid = await run.run()
    listings = [r for b in grid.businesses for p in b.points for r in p.listings]
    assert len(listings) == 360 and sum(r.address_state == "shown" for r in listings) == 326
    assert sum(r.operating_hours is not None for r in listings) == 352
    assert len(run.sent) == grid.request_count == 18 and not run.lookups
    assert len(canonical_json_bytes(grid)) < 3_000_000


@pytest.mark.parametrize("conflict", [False, True])
def test_cross_point_place_id_needs_an_unambiguous_cid_bridge(conflict):
    grid = make_grid("P")
    choice, = chosen(grid)
    rows = [r for p in choice.line.points for r in p.listings if r.cid == choice.closer.cid]
    for row in rows:
        row.place_id = "fixture-unique-place"
    point = choice.line.points[1]
    target = next(row for row in point.listings if row.cid == choice.closer.cid)
    target.cid = None
    if conflict:
        point.listings[0].place_id = target.place_id
    result = check_distance(grid, choice, public_address=True, address_sources=[grid_source(grid)])
    assert result.points[1].closer_target.result == ("not_ahead" if conflict else "distance_can_explain")


def test_no_persisted_rounded_distance_is_used_in_the_threshold():
    grid = make_grid("P")
    before = evaluate(grid)
    for point in grid.businesses[0].points:
        for row in point.listings:
            row.distance_to_point_km = 0.0
    assert evaluate(grid) == before
