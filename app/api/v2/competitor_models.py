"""Strict internal API contracts for v2.2 competitor discovery tasks."""

from __future__ import annotations

from typing import Annotated, Literal
from urllib.parse import urlsplit
from uuid import UUID

from pydantic import model_serializer, AwareDatetime, Field, HttpUrl, model_validator

from app.api.v2.models import CompetitorCandidate, DataGap
from app.competitors_v22.limits import COMPETITOR_MIN_COUNT
from app.local_rank_grid.contracts import GridRequest, GridReference
from app.local_rank_grid.rival_contracts import GridRivals
from app.report_v22.models import BusinessIdentity, StrictModel, TargetMarket


CompetitorDiscoveryStatus = Literal["queued", "running", "succeeded", "failed"]
CompetitorDiscoveryLimitation = Annotated[str, Field(min_length=1, max_length=300)]
CompetitorDiscoveryStage = Literal[
    "queued",
    "collecting_market",
    "ranking_candidates",
    "validating_supplements",
    "completed",
    "failed",
]


class CompetitorDiscoveryRequest(GridRequest):
    industry_v26: bool = False

    @model_serializer(mode="wrap")
    def omit_unset_grid(self, handler):
        data = super().omit_unset_grid(handler)
        if not self.industry_v26:
            data.pop("industry_v26", None)
        return data

    case_id: UUID
    business_identity: BusinessIdentity
    primary_service: str = Field(min_length=1, max_length=200)
    target_market: TargetMarket
    queries: list[str] = Field(min_length=3, max_length=10)
    search_language: str = Field(default="en", min_length=2, max_length=12, pattern=r"^[A-Za-z0-9-]+$")
    search_device: Literal["desktop", "mobile"] = "mobile"
    supplemental_website_urls: list[HttpUrl] = Field(default_factory=list, max_length=3)

    @model_validator(mode="after")
    def validate_unique_inputs(self) -> "CompetitorDiscoveryRequest":
        if not self.industry_v26 and len(self.queries) > 5:
            raise ValueError("legacy query limit")
        if self.industry_v26 and self.supplemental_website_urls:
            raise ValueError("the industry panel is automatic")
        normalized_queries = [query.casefold() for query in self.queries]
        if len(set(normalized_queries)) != len(normalized_queries):
            raise ValueError("queries must be unique after case normalization")
        supplemental_domains = [
            (urlsplit(str(url)).hostname or "").casefold().removeprefix("www.")
            for url in self.supplemental_website_urls
        ]
        if len(set(supplemental_domains)) != len(supplemental_domains):
            raise ValueError("supplemental competitor domains must be unique")
        return self


class CompetitorDiscoveryError(StrictModel):
    error_code: str = Field(min_length=1, max_length=120, pattern=r"^[A-Z0-9_]+$")
    user_message: str = Field(min_length=1, max_length=500)
    retryable: bool
    stage: CompetitorDiscoveryStage
    diagnostic_id: UUID


class CompetitorDiscoveryResult(StrictModel):
    discovery_id: UUID
    case_id: UUID
    input_digest: str = Field(pattern=r"^sha256:[a-f0-9]{64}$")
    candidate_digest: str = Field(pattern=r"^sha256:[a-f0-9]{64}$")
    market_snapshot_id: UUID
    market_snapshot_checksum: str = Field(pattern=r"^sha256:[a-f0-9]{64}$")
    candidates: list[CompetitorCandidate] = Field(default_factory=list, max_length=6)
    ready_for_confirmation: bool
    data_gaps: list[DataGap] = Field(default_factory=list, max_length=50)
    limitations: list[CompetitorDiscoveryLimitation] = Field(default_factory=list, max_length=100)
    created_at: AwareDatetime
    expires_at: AwareDatetime

    local_rank_grid_snapshot: GridReference | None = None
    local_rank_grid_rivals: GridRivals | None = None
    local_rank_grid_skip_reason: Literal[
        "missing_customer_id", "insufficient_quota", "unsupported_country", "unavailable"
    ] | None = None

    @model_serializer(mode="wrap")
    def omit_unused_grid(self, handler):
        data = handler(self)
        for key in ("local_rank_grid_snapshot", "local_rank_grid_skip_reason", "local_rank_grid_rivals"):
            if data.get(key) is None:
                data.pop(key, None)
        return data

    def grid_digest_valid(self) -> bool:
        rivals = self.local_rank_grid_rivals
        if rivals is None:
            return True  # Includes existing #47 snapshots.
        return self.local_rank_grid_snapshot is not None and self.candidate_digest == rivals.candidate_digest(
            input_digest=self.input_digest, market_checksum=self.market_snapshot_checksum,
            snapshot=self.local_rank_grid_snapshot, candidates=self.candidates, ready=self.ready_for_confirmation,
        )

    @model_validator(mode="after")
    def validate_discovery_result(self) -> "CompetitorDiscoveryResult":
        if self.local_rank_grid_snapshot and self.local_rank_grid_skip_reason:
            raise ValueError("grid snapshot cannot also be skipped")
        if self.expires_at <= self.created_at:
            raise ValueError("discovery expiry must follow creation")
        ids = [candidate.competitor_id for candidate in self.candidates]
        domains = [
            (urlsplit(str(candidate.website_url)).hostname or "").casefold().removeprefix("www.")
            for candidate in self.candidates
        ]
        if self.local_rank_grid_rivals:
            panel = self.local_rank_grid_rivals
            if (len(panel.recommended) != min(3, len(ids))
                    or len({b.business_line_id for b in panel.businesses}) != len(panel.businesses)
                    or [entry.competitor_id for entry in panel.recommended + panel.alternates] != ids):
                raise ValueError("grid panel does not match candidates")
            recommended = {entry.competitor_id for entry in panel.recommended if entry.source == "grid"}
            for line in panel.businesses:
                for rival in (line.main_rival, line.closer_target):
                    if rival and rival.competitor_id and rival.competitor_id not in recommended:
                        raise ValueError("grid rival outside recommended panel")
            if not self.grid_digest_valid():
                raise ValueError("grid selection digest mismatch")
        if len(set(ids)) != len(ids):
            raise ValueError("candidate IDs must be unique")
        if len(set(domains)) != len(domains):
            raise ValueError("candidate websites must be unique")
        if self.ready_for_confirmation and len(self.candidates) < COMPETITOR_MIN_COUNT:
            raise ValueError("ready discovery results require at least one candidate")
        if not self.ready_for_confirmation and not any(gap.blocking for gap in self.data_gaps):
            raise ValueError("unready discovery results require a blocking gap")
        return self


class CompetitorDiscoveryTaskCreateResponse(StrictModel):
    discovery_job_id: UUID
    status: Literal["queued"] = "queued"
    estimated_seconds: int = Field(ge=1, le=1800)


class CompetitorDiscoveryStatusResponse(StrictModel):
    discovery_job_id: UUID
    status: CompetitorDiscoveryStatus
    stage: CompetitorDiscoveryStage
    progress: int = Field(ge=0, le=100)
    message: str = Field(min_length=1, max_length=500)
    result: CompetitorDiscoveryResult | None = None
    error: CompetitorDiscoveryError | None = None
    created_at: AwareDatetime
    updated_at: AwareDatetime

    @model_validator(mode="after")
    def validate_lifecycle(self) -> "CompetitorDiscoveryStatusResponse":
        if self.updated_at < self.created_at:
            raise ValueError("updated_at must not precede created_at")
        if self.status == "succeeded":
            if self.result is None or self.error is not None or self.stage != "completed" or self.progress != 100:
                raise ValueError("succeeded discovery jobs require a completed result")
        elif self.status == "failed":
            if self.error is None or self.result is not None or self.stage != "failed":
                raise ValueError("failed discovery jobs require an error")
        elif self.result is not None or self.error is not None:
            raise ValueError("non-terminal discovery jobs cannot contain terminal payloads")
        return self


class CompetitorDiscoveryRetryResponse(StrictModel):
    discovery_job_id: UUID
    status: Literal["queued"] = "queued"
    attempt_count: int = Field(ge=2)
