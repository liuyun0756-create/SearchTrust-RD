"""Backend-only comparison contract. No provider IDs, addresses, coordinates or review text."""

from __future__ import annotations

from typing import Generic, Literal, TypeVar

from pydantic import Field, model_validator

from app.local_rank_grid.config import CONFIG
from app.local_rank_grid.contracts import GridBusiness, GridReference
from app.local_rank_grid.distance import DistanceCheck
from app.local_rank_grid.provenance import Source
from app.local_rank_grid.rival_contracts import NoRival
from app.report_v22.models import StrictModel
from app.report_v22.public_gbp_models import Category, Weekday


T = TypeVar("T")


class Observation(StrictModel, Generic[T]):
    value: T | None
    status: Literal["observed", "not_checked", "not_collected"]
    source: Source

    @model_validator(mode="after")
    def present(self):
        if (self.status == "observed") != (self.value is not None):
            raise ValueError("invalid comparison observation")
        return self


class Pair(StrictModel, Generic[T]):
    customer: Observation[T]
    rival: Observation[T]
    result: Literal["not_checked", "not_collected", "comparison_time_gap", "observations_only",
                    "equal", "different", "rival_higher", "rival_lower", "inconclusive"]


class MissingCategory(StrictModel):
    category: Category
    relevance: Literal["relevant", "other"]


class CategoryPair(Pair[list[Category]]):
    rival_only: list[MissingCategory] | None


class ReviewWindow(StrictModel):
    count: int = Field(ge=0)
    lower_bound: bool
    display: str


class ReplySample(StrictModel):
    sample_size: int = Field(gt=0)
    visible_replies: int = Field(ge=0)
    unknown: int = Field(ge=0)


class ProfileLink(StrictModel):
    page: Literal["homepage", "inner_page"]
    path: str = Field(pattern="^/", max_length=2083)


class ServicePage(StrictModel):
    status: Literal["found", "not_found_in_checked_pages"]
    checked_pages: int = Field(ge=0)
    path: str | None = None
    title: str | None = None
    h1: str | None = None


class RivalComparison(StrictModel):
    name: str
    categories: CategoryPair
    rating: Pair[float]
    review_count: Pair[int]
    reviews_90d: Pair[ReviewWindow]
    replies: Pair[ReplySample]
    operating_hours: dict[Weekday, Pair[str]] = Field(min_length=7, max_length=7)
    profile_link: Pair[ProfileLink]
    service_page: Pair[ServicePage]


class BusinessComparison(GridBusiness):
    selection_sources: list[Source] = Field(min_length=1)
    main_rival: RivalComparison | None
    closer_target: RivalComparison | None
    no_main_reason: NoRival | None
    no_closer_reason: NoRival | Literal["customer_reviews_unavailable", "no_eligible_closer_target"] | None
    distance_check: DistanceCheck

    @model_validator(mode="after")
    def require_reason(self):
        if (self.main_rival is None) != bool(self.no_main_reason) or (
                (self.closer_target is None) != bool(self.no_closer_reason)):
            raise ValueError("an absent rival needs a reason")
        return self


class LocalGridComparison(StrictModel):
    schema_version: Literal["local_grid_comparison_v1"] = "local_grid_comparison_v1"
    local_rank_grid_snapshot: GridReference
    businesses: list[BusinessComparison] = Field(min_length=1, max_length=CONFIG.max_lines)
