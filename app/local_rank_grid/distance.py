"""Private point-by-point distance check. No ranking or causal inference."""

from __future__ import annotations

from typing import Literal

from pydantic import Field

from app.local_rank_grid.config import CONFIG
from app.local_rank_grid.identity import grid_rival_ids
from app.local_rank_grid.models import GridListing, LocalRankGridSnapshot
from app.local_rank_grid.observation import distance_km
from app.local_rank_grid.provenance import Source, grid_source
from app.report_v22.models import StrictModel


class PointCheck(StrictModel):
    result: Literal["distance_can_explain", "distance_cannot_explain", "cannot_tell", "not_ahead"]
    rival_km: float | None = Field(default=None, ge=0)
    source: Source


class LostPoint(StrictModel):
    direction: str
    customer_km: float = Field(ge=0)
    source: Source
    first: PointCheck
    main_rival: PointCheck | None
    closer_target: PointCheck | None


class DistanceSummary(StrictModel):
    lost_points: int = Field(ge=0, le=len(CONFIG.directions))
    can_explain: int = Field(ge=0)
    cannot_explain: int = Field(ge=0)
    cannot_tell: int = Field(ge=0)
    result: Literal["distance_alone_does_not_explain", "distance_can_explain_all",
                    "inconclusive", "no_lost_points"]
    source: Source


class DistanceCheck(StrictModel):
    status: Literal["checked", "city_center", "customer_address_hidden", "insufficient_qualified_points"]
    sources: list[Source] = Field(min_length=1)
    points: list[LostPoint] = Field(default_factory=list, max_length=len(CONFIG.directions))
    first: DistanceSummary | None = None
    main_rival: DistanceSummary | None = None
    closer_target: DistanceSummary | None = None


def distance_result(customer_km: float, rival_km: float) -> str:
    # The half-kilometre boundary is inclusive on the cannot-explain side.
    return "distance_can_explain" if customer_km > rival_km + 0.5 else "distance_cannot_explain"


def _check(point, source, customer_km, ahead, rival=None) -> PointCheck:
    match = next(((i, r) for i, r in ahead if rival is None or rival.matches(r)), None)
    if not match:
        return PointCheck(result="not_ahead" if rival else "cannot_tell", source=source)
    index, row = match
    ref = source.at(f"/listings/{index}")
    if not row.coordinates or row.address_state != "shown":
        return PointCheck(result="cannot_tell", source=ref)
    km = distance_km(point, row.coordinates)
    return PointCheck(result=distance_result(customer_km, km), rival_km=round(km, 1), source=ref)


def _summary(points, key, source) -> DistanceSummary:
    outcomes = [c.result for p in points if (c := getattr(p, key)) and c.result != "not_ahead"]
    can = outcomes.count("distance_can_explain")
    cannot = outcomes.count("distance_cannot_explain")
    if not outcomes:
        result = "no_lost_points"
    elif cannot >= 2:
        result = "distance_alone_does_not_explain"
    elif can == len(outcomes):
        result = "distance_can_explain_all"
    else:
        result = "inconclusive"
    return DistanceSummary(lost_points=len(outcomes), can_explain=can, cannot_explain=cannot,
                           cannot_tell=outcomes.count("cannot_tell"), result=result, source=source)


def check_distance(grid: LocalRankGridSnapshot, choice, *, public_address: bool,
                   address_sources: list[Source]) -> DistanceCheck:
    line = choice.line
    root = grid_source(grid)
    source = root.at(f"/businesses/{grid.businesses.index(line)}")
    sources = [source, root.at("/center", grid.started_at), *address_sources]
    if not grid.distance_check_eligible or grid.center.center_source == "city":
        return DistanceCheck(status="city_center", sources=sources)
    if not public_address:
        return DistanceCheck(status="customer_address_hidden", sources=sources)
    if line.qualified_points < CONFIG.min_qualified:
        return DistanceCheck(status="insufficient_qualified_points", sources=sources)
    main = grid_rival_ids(grid, choice.main.cid) if choice.main else None
    closer = grid_rival_ids(grid, choice.closer.cid) if choice.closer else None
    points = []
    for index, point in enumerate(line.points):
        if not point.qualified or point.local_rank == 1:
            continue
        ahead: list[tuple[int, GridListing]] = []
        for i, row in sorted(enumerate(point.listings), key=lambda item: item[1].rank):
            if grid.center.customer.matches(row):
                break
            if row.locality != "remote":
                # Missing coordinates do not move the next business up a position.
                ahead.append((i, row))
        if point.local_rank and len(ahead) != point.local_rank - 1:
            raise ValueError("inconsistent local rank")
        ref = source.at(f"/points/{index}", point.queried_at)
        km = distance_km(point, grid.center)
        points.append(LostPoint(
            direction=point.direction, customer_km=round(km, 1), source=ref,
            first=_check(point, ref, km, ahead),
            main_rival=_check(point, ref, km, ahead, main) if main else None,
            closer_target=_check(point, ref, km, ahead, closer) if closer else None,
        ))
    return DistanceCheck(
        status="checked", sources=sources, points=points,
        first=_summary(points, "first", source),
        main_rival=_summary(points, "main_rival", source) if choice.main else None,
        closer_target=_summary(points, "closer_target", source) if choice.closer else None,
    )
