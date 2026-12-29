"""Public projection only: no provider identifiers, coordinates or raw observations."""

from __future__ import annotations

from typing import Literal

from pydantic import Field, model_validator

from app.jobs_v22.digest import request_digest
from app.local_rank_grid.config import CONFIG
from app.local_rank_grid.contracts import GridBusiness, GridReference
from app.report_v22.models import CompetitorId, StrictModel


MIN_AHEAD = 3
POINTS = len(CONFIG.directions)
NoRival = Literal["insufficient_qualified_points", "no_rival_ahead_at_three_points", "unsupported_business_line"]


class Rival(StrictModel):
    competitor_id: CompetitorId | None
    name: str = Field(min_length=1, max_length=300)
    ahead_points: int = Field(ge=MIN_AHEAD, le=POINTS)
    first_place_points: int = Field(ge=0, le=POINTS)
    review_count: int | None = Field(ge=0, lt=10**12)


class BusinessRivals(GridBusiness):
    qualified_points: int = Field(ge=0, le=POINTS)
    top_3_points: int = Field(ge=0, le=POINTS)
    top_10_points: int = Field(ge=0, le=POINTS)
    top_20_points: int = Field(ge=0, le=POINTS)
    main_rival: Rival | None
    closer_target: Rival | None
    no_main_reason: NoRival | None
    no_closer_reason: NoRival | Literal["customer_reviews_unavailable", "no_eligible_closer_target"] | None

    @model_validator(mode="after")
    def consistent(self):
        if not self.top_3_points <= self.top_10_points <= self.top_20_points <= self.qualified_points:
            raise ValueError("invalid local rank coverage")
        for rival, reason in ((self.main_rival, self.no_main_reason), (self.closer_target, self.no_closer_reason)):
            if (rival is None) != (reason is not None):
                raise ValueError("an absent rival requires a reason")
            if rival and not (rival.first_place_points <= rival.ahead_points <= self.qualified_points
                              and self.qualified_points >= CONFIG.min_qualified):
                raise ValueError("invalid local rival counts")
        if self.closer_target and (not self.main_rival or self.closer_target.review_count is None
                                   or (self.closer_target.competitor_id is not None
                                       and self.closer_target.competitor_id == self.main_rival.competitor_id)):
            raise ValueError("invalid closer target")
        return self


class PanelEntry(StrictModel):
    competitor_id: CompetitorId
    source: Literal["grid", "panel_order"]


class GridRivals(StrictModel):
    schema_version: Literal["local_rank_grid_selection_v1"] = "local_rank_grid_selection_v1"
    businesses: list[BusinessRivals] = Field(min_length=1, max_length=CONFIG.max_lines)
    recommended: list[PanelEntry] = Field(max_length=3)
    alternates: list[PanelEntry] = Field(max_length=3)

    def is_grid_candidate(self, competitor_id: str) -> bool:
        return any(item.source == "grid" and item.competitor_id == competitor_id
                   for item in self.recommended + self.alternates)

    def candidate_digest(self, *, input_digest: str, market_checksum: str, snapshot: GridReference,
                         candidates: list, ready: bool) -> str:
        """Reconstructible from a stored discovery, even after the private grid expires."""
        return request_digest({
            "schema_version": "competitor_candidate_set_v2",
            "input_digest": input_digest,
            "market_snapshot_checksum": market_checksum,
            "local_rank_grid_snapshot": snapshot.model_dump(mode="json"),
            "local_rank_grid_rivals": self.model_dump(mode="json"),
            "candidates": [c.model_dump(mode="json") for c in candidates],
            "ready_for_confirmation": ready,
        })
