"""Private, immutable-on-write grid snapshot. Never embed it in a customer response."""

from __future__ import annotations

from typing import Literal
from uuid import UUID

from pydantic import AwareDatetime, Field, model_serializer, model_validator

from app.jobs_v22.digest import request_digest
from app.local_rank_grid.config import CONFIG, Country
from app.local_rank_grid.contracts import GridBusiness, GridReference
from app.local_rank_grid.identity import Coordinates, GoogleIds
from app.report_v22.models import StrictModel
from app.report_v22.public_gbp_models import Category, HoursValue


OBSERVATION_FIELDS = frozenset({"categories", "operating_hours", "address_state"})


Failure = Literal[
    "timeout", "connection", "server_error", "rate_limited", "outcome_unknown",
    "quota_exhausted", "rejected", "circuit_open", "invalid_response", "unavailable",
]
RETRYABLE = frozenset({"timeout", "connection", "server_error", "rate_limited"})
CenterFallback = Failure | Literal["insufficient_quota", "id_mismatch", "missing_coordinates"]


class GridCenter(Coordinates):
    center_source: Literal["business", "city"]
    customer: GoogleIds
    lookup_attempts: int = Field(default=0, ge=0, le=1)
    fallback_reason: CenterFallback | None = None

    @model_validator(mode="after")
    def check_source(self):
        if (self.center_source == "city") != (self.fallback_reason is not None):
            raise ValueError("a city center must explain its fallback")
        if self.fallback_reason:
            unsent = self.fallback_reason in {"insufficient_quota", "circuit_open", "unavailable"}
            if self.lookup_attempts != int(not unsent):
                raise ValueError("center lookup count disagrees with the fallback reason")
        return self


class GridPosition(Coordinates):
    row: int = Field(ge=1, le=CONFIG.side)
    column: int = Field(ge=1, le=CONFIG.side)
    direction: str


class GridListing(GoogleIds):
    rank: int = Field(ge=1, le=CONFIG.top)
    name: str
    coordinates: Coordinates | None
    category: str | None
    rating: float | None
    review_count: int | None
    website: str | None
    distance_to_point_km: float | None
    locality: Literal["local", "remote", "unknown"]
    # category remains the original ranking signal; the full set is evidence only.
    categories: list[Category] = Field(default_factory=list, max_length=20)
    operating_hours: HoursValue | None = None
    address_state: Literal["shown", "not_shown"] | None = None

    @model_serializer(mode="wrap")
    def preserve_legacy_bytes(self, handler):
        row = handler(self)
        if self.model_fields_set.isdisjoint(OBSERVATION_FIELDS):
            for key in OBSERVATION_FIELDS:
                row.pop(key, None)
        return row

    @model_validator(mode="after")
    def validate_observations(self):
        if len({value.casefold() for value in self.categories}) != len(self.categories):
            raise ValueError("duplicate grid categories")
        if not self.model_fields_set.isdisjoint(OBSERVATION_FIELDS) and self.address_state is None:
            raise ValueError("missing grid address visibility")
        return self


class GridPoint(GridPosition):
    queried_at: AwareDatetime | None
    provider_search_id: str | None = None
    attempts: int = Field(ge=0, le=CONFIG.max_attempts)
    status: Literal["ranked", "not_in_top_20", "insufficient_local", "failed"]
    reason: Failure | Literal["matched", "absent", "too_many_remote", "too_few_local"]
    local_rank: int | None = Field(default=None, ge=1, le=CONFIG.top)
    raw_rank: int | None = Field(default=None, ge=1, le=CONFIG.top)
    local_count: int = 0
    remote_count: int = 0
    missing_coordinates_count: int = 0
    missing_coordinates_ahead: bool = False
    listings: list[GridListing] = Field(default_factory=list, max_length=CONFIG.top)

    @property
    def qualified(self) -> bool:
        return self.status in {"ranked", "not_in_top_20"}

    @model_validator(mode="after")
    def consistent(self):
        if (self.status == "ranked") != (self.local_rank is not None):
            raise ValueError("only qualified hits have a local rank")
        if self.local_count + self.remote_count + self.missing_coordinates_count != len(self.listings):
            raise ValueError("invalid listing counts")
        if self.qualified != (self.local_count >= CONFIG.min_local and self.remote_count <= CONFIG.max_remote):
            raise ValueError("invalid qualification")
        return self


class GridBusinessResult(GridBusiness):
    points: list[GridPoint]
    qualified_points: int
    can_conclude: bool

    @model_validator(mode="after")
    def consistent(self):
        if (tuple(p.direction for p in self.points) != CONFIG.directions
                or self.qualified_points != sum(p.qualified for p in self.points)
                or self.can_conclude != (self.qualified_points >= CONFIG.min_qualified)):
            raise ValueError("invalid business grid")
        return self


class LocalRankGridSnapshot(GridReference):
    schema_version: Literal["local_rank_grid_snapshot_v1", "local_rank_grid_snapshot_v2"] = "local_rank_grid_snapshot_v2"
    config_version: str = CONFIG.schema_version
    case_id: UUID
    input_digest: str
    center: GridCenter
    distance_check_eligible: bool
    hl: str
    gl: Country
    started_at: AwareDatetime
    completed_at: AwareDatetime
    request_count: int = Field(ge=0, le=CONFIG.max_requests)
    businesses: list[GridBusinessResult] = Field(min_length=1, max_length=CONFIG.max_lines)

    @model_validator(mode="after")
    def consistent(self):
        legacy = self.schema_version == "local_rank_grid_snapshot_v1"
        if any((row.address_state is None) != legacy
               for line in self.businesses for point in line.points for row in point.listings):
            raise ValueError("grid listing version mismatch")
        if (self.config_version != CONFIG.schema_version
                or self.distance_check_eligible != (self.center.center_source == "business")
                or self.completed_at < self.started_at
                or self.request_count != self.center.lookup_attempts + sum(
                    p.attempts for b in self.businesses for p in b.points)
                or request_digest(self.model_dump(mode="json", exclude={"snapshot_checksum"})) != self.snapshot_checksum):
            raise ValueError("invalid local grid snapshot")
        return self

    def reference(self) -> GridReference:
        return GridReference(snapshot_id=self.snapshot_id, snapshot_checksum=self.snapshot_checksum)
