"""Validation gate linking a discovery result to one formal analysis request."""

from __future__ import annotations

from datetime import datetime
from typing import Literal, Protocol
from uuid import UUID

from pydantic import Field, model_serializer, model_validator

from app.api.v2.competitor_models import CompetitorDiscoveryRequest
from app.api.v2.models import AnalyzeRequest
from app.collectors.serp_market_models import SerpMarketSnapshot
from app.competitors_v22.discovery_service import competitor_discovery_input_digest
from app.competitors_v22.limits import COMPETITOR_MIN_COUNT
from app.competitors_v22.market_store import SharedMarketSnapshotStore
from app.competitors_v22.normalization import canonical_competitor_url
from app.competitors_v22.store import CompetitorDiscoveryStore
from app.jobs_v22.errors import DeterministicJobError
from app.report_v22.models import StrictModel
from app.industry_profiles.catalog import supports_industry
from app.jobs_v22.target_keywords import TargetKeywordBinding
from app.local_rank_grid.contracts import GridReference


class AnalysisDiscoveryLink(StrictModel):
    discovery_id: UUID
    candidate_digest: str = Field(pattern=r"^sha256:[a-f0-9]{64}$")
    market_snapshot_id: UUID
    market_snapshot_checksum: str = Field(pattern=r"^sha256:[a-f0-9]{64}$")
    local_rank_grid_snapshot: GridReference | None = None

    @model_serializer(mode="wrap")
    def omit_unused_grid(self, handler):
        data = handler(self)
        if self.local_rank_grid_snapshot is None:
            data.pop("local_rank_grid_snapshot", None)
        return data


class AnalysisRequestEnvelope(StrictModel):
    schema_version: Literal["v22_analysis_request_envelope_v1", "v22_analysis_request_envelope_v2"]
    analyze_request: AnalyzeRequest
    competitor_discovery: AnalysisDiscoveryLink
    target_keywords: TargetKeywordBinding | None = None

    @model_serializer(mode="wrap")
    def preserve_old_envelope(self, handler):
        result = handler(self)
        if self.target_keywords is None:
            result.pop("target_keywords", None)
        return result

    @model_validator(mode="after")
    def same_confirmed_words(self):
        if self.schema_version=="v22_analysis_request_envelope_v1" and "target_keywords" in self.model_fields_set:
            raise ValueError("TARGET_KEYWORDS_ENVELOPE_VERSION_INVALID")
        if (self.schema_version=="v22_analysis_request_envelope_v2") != (self.target_keywords is not None):
            raise ValueError("TARGET_KEYWORDS_ENVELOPE_VERSION_INVALID")
        if self.target_keywords is not None and self.target_keywords.queries != self.analyze_request.queries:
            raise ValueError("TARGET_KEYWORDS_DISCOVERY_CONFLICT")
        return self


class DiscoverySelectionError(DeterministicJobError):
    pass


class DiscoveryVerifier(Protocol):
    async def verify(
        self,
        *,
        discovery_id: UUID | None,
        request: AnalyzeRequest,
        now: datetime,
    ) -> AnalysisDiscoveryLink: ...


def analysis_discovery_input_digest(request: AnalyzeRequest, *, market: SerpMarketSnapshot | None = None) -> str:
    # The market snapshot (not a caller override) preserves the original hl and
    # legacy search context. Neither value adds a device to a grid observation.
    context = market if request.local_rank_grid else None
    discovery_request = CompetitorDiscoveryRequest(
        case_id=request.case_id,
        industry_v26=len(request.queries) > 5,
        business_identity=request.business_identity,
        primary_service=request.primary_service,
        target_market=request.target_market,
        queries=request.queries,
        search_language=context.language if context else "en",
        search_device=context.device if context else "mobile",
        supplemental_website_urls=[],
        local_rank_grid=request.local_rank_grid,
    )
    return competitor_discovery_input_digest(discovery_request)


def _same_url(left: object, right: object) -> bool:
    return str(left).rstrip("/") == str(right).rstrip("/")


def validate_confirmed_competitors(
    *,
    request: AnalyzeRequest,
    candidates,
) -> None:
    by_id = {candidate.competitor_id: candidate for candidate in candidates}
    if len(by_id) < COMPETITOR_MIN_COUNT:
        raise DiscoverySelectionError(
            "COMPETITOR_DISCOVERY_NOT_READY",
            "The competitor discovery does not contain an eligible candidate.",
        )
    seen_domains: set[str] = set()
    for confirmed in request.competitors:
        if confirmed.confirmation_source != "user":
            raise DiscoverySelectionError(
                "COMPETITOR_CONFIRMATION_REQUIRED",
                "All competitors must be explicitly confirmed by the user.",
            )
        candidate = by_id.get(confirmed.competitor_id)
        if candidate is None:
            raise DiscoverySelectionError(
                "COMPETITOR_SELECTION_INVALID",
                "A confirmed competitor is not present in the current discovery result.",
            )
        domain_url = canonical_competitor_url(str(confirmed.website_url))
        candidate_url = canonical_competitor_url(str(candidate.website_url))
        if (
            confirmed.business_name != candidate.business_name
            or domain_url != candidate_url
            or not (
                confirmed.public_gbp_url is None
                and candidate.public_gbp_url is None
                or confirmed.public_gbp_url is not None
                and candidate.public_gbp_url is not None
                and _same_url(confirmed.public_gbp_url, candidate.public_gbp_url)
            )
        ):
            raise DiscoverySelectionError(
                "COMPETITOR_SELECTION_TAMPERED",
                "A confirmed competitor does not match its canonical discovery identity.",
            )
        assert domain_url is not None
        if domain_url in seen_domains:
            raise DiscoverySelectionError(
                "COMPETITOR_SELECTION_INVALID",
                "Confirmed competitors must use distinct canonical websites.",
            )
        seen_domains.add(domain_url)


class RedisDiscoveryVerifier:
    def __init__(
        self,
        *,
        store: CompetitorDiscoveryStore,
        market_store: SharedMarketSnapshotStore,
    ) -> None:
        self.store = store
        self.market_store = market_store

    async def verify(
        self,
        *,
        discovery_id: UUID | None,
        request: AnalyzeRequest,
        now: datetime,
    ) -> AnalysisDiscoveryLink:
        if discovery_id is None:
            raise DiscoverySelectionError(
                "COMPETITOR_DISCOVERY_REQUIRED",
                "A completed competitor discovery is required before analysis.",
            )
        state = await self.store.get_state(discovery_id)
        if state is None:
            raise DiscoverySelectionError(
                "COMPETITOR_DISCOVERY_NOT_FOUND",
                "The referenced competitor discovery was not found.",
            )
        if state.status != "succeeded" or state.result is None:
            raise DiscoverySelectionError(
                "COMPETITOR_DISCOVERY_INCOMPLETE",
                "The referenced competitor discovery has not completed successfully.",
            )
        result = state.result
        if result.expires_at <= now:
            raise DiscoverySelectionError(
                "COMPETITOR_DISCOVERY_EXPIRED",
                "The competitor discovery has expired. Run discovery again.",
            )
        if result.case_id != request.case_id:
            raise DiscoverySelectionError(
                "COMPETITOR_DISCOVERY_CASE_MISMATCH",
                "The competitor discovery belongs to a different case.",
            )
        shared = None
        if request.local_rank_grid:
            shared = await self.market_store.get(input_digest=result.input_digest, now=now,
                snapshot_id=result.market_snapshot_id)
        expected_digest = analysis_discovery_input_digest(request, market=shared.snapshot if shared else None)
        if not result.grid_digest_valid():
            raise DiscoverySelectionError("COMPETITOR_SELECTION_TAMPERED", "The discovery panel has changed.")
        if result.input_digest != expected_digest:
            raise DiscoverySelectionError(
                "COMPETITOR_DISCOVERY_CONTEXT_MISMATCH",
                "The competitor discovery does not match the confirmed analysis context.",
            )
        if not result.ready_for_confirmation:
            raise DiscoverySelectionError(
                "COMPETITOR_DISCOVERY_NOT_READY",
                "The competitor discovery does not contain an eligible competitor.",
            )
        if not request.local_rank_grid:
            shared = await self.market_store.get(input_digest=result.input_digest, now=now,
                snapshot_id=result.market_snapshot_id)
        if (
            shared is None
            or shared.snapshot_id != result.market_snapshot_id
            or shared.snapshot_checksum != result.market_snapshot_checksum
        ):
            raise DiscoverySelectionError(
                "COMPETITOR_MARKET_SNAPSHOT_INVALID",
                "The competitor market snapshot is unavailable or no longer valid.",
            )
        validate_confirmed_competitors(request=request, candidates=result.candidates)
        # A failed grid may still have an audit snapshot. It must not unlock
        # smaller confirmations on the unchanged automatic industry panel.
        if (result.local_rank_grid_snapshot and not result.local_rank_grid_rivals
                and len(request.competitors) < 3 and supports_industry(request)):
            original = await self.store.get_request(discovery_id)
            if original is None or original.get("industry_v26"):
                raise DiscoverySelectionError("COMPETITOR_SELECTION_INVALID", "Confirm the original three Google profiles.")
        return AnalysisDiscoveryLink(
            discovery_id=discovery_id,
            candidate_digest=result.candidate_digest,
            market_snapshot_id=result.market_snapshot_id,
            market_snapshot_checksum=result.market_snapshot_checksum,
            local_rank_grid_snapshot=result.local_rank_grid_snapshot,
        )
