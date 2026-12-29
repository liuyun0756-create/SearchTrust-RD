"""Application service for market-backed v2.2 competitor discovery."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from dataclasses import asdict
from datetime import datetime, timezone
from typing import Protocol
from uuid import UUID

from app.industry_profiles.catalog import supports_industry
from app.api.v2.competitor_models import CompetitorDiscoveryRequest, CompetitorDiscoveryResult
from app.collectors.serp_market_models import SerpMarketContext, SerpMarketSnapshot
from app.competitors_v22.candidates import rank_competitor_candidates
from app.competitors_v22.market_store import SharedMarketSnapshotStore
from app.competitors_v22.normalization import normalize_domain
from app.competitors_v22.supplements import SupplementalHomepageValidator
from app.api.v2.models import DataGap
from app.jobs_v22.checkpoints import JobCheckpoints
from app.jobs_v22.cost_ledger import JobCostLedger
from app.jobs_v22.digest import request_digest
from app.core.config import settings
from app.local_rank_grid.config import CONFIG as GRID_CONFIG
from app.local_rank_grid.rivals import select_rivals
from app.local_rank_grid.stage import GridStage
from app.local_rank_grid.store import GridStore


logger = logging.getLogger(__name__)


class MarketStage(Protocol):
    async def collect_context(
        self,
        *,
        job_id: UUID,
        context: SerpMarketContext,
        checkpoints: JobCheckpoints,
        cost_ledger: JobCostLedger | None = None,
    ) -> SerpMarketSnapshot: ...


def discovery_market_context(request: CompetitorDiscoveryRequest) -> SerpMarketContext:
    return SerpMarketContext(
        target_market=request.target_market,
        queries=request.queries,
        device=request.search_device,
        language=request.search_language,
    )


def competitor_discovery_input_digest(request: CompetitorDiscoveryRequest) -> str:
    body = {
        "schema_version": "competitor_discovery_input_v1",
        "case_id": str(request.case_id),
        "business_identity": request.business_identity.model_dump(mode="json"),
        "primary_service": request.primary_service,
        "market_context": discovery_market_context(request).model_dump(mode="json"),
    }
    if settings.V22_LOCAL_GRID_ENABLED and request.local_rank_grid:
        body["local_rank_grid"] = {
            "config": asdict(GRID_CONFIG),
            "businesses": [line.model_dump(mode="json") for line in request.local_rank_grid],
        }
    return request_digest(body)


class CompetitorDiscoveryService:
    def __init__(
        self,
        *,
        market_stage: MarketStage,
        market_store: SharedMarketSnapshotStore,
        supplemental_validator: SupplementalHomepageValidator | None = None,
        grid_stage: GridStage | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.market_stage = market_stage
        self.market_store = market_store
        self.supplemental_validator = supplemental_validator
        self.grid_stage = grid_stage
        self.clock = clock or (lambda: datetime.now(timezone.utc))

    async def discover(
        self,
        *,
        discovery_job_id: UUID,
        request: CompetitorDiscoveryRequest,
        checkpoints: JobCheckpoints,
        progress: Callable[[str, int, str], Awaitable[None]] | None = None,
        cost_ledger: JobCostLedger | None = None,
        grid_deadline: datetime | None = None,
    ) -> CompetitorDiscoveryResult:
        now = self.clock()
        input_digest = competitor_discovery_input_digest(request)
        shared = await self.market_store.get_current(input_digest=input_digest, now=now)
        if shared is None:
            snapshot = await self.market_stage.collect_context(
                job_id=discovery_job_id,
                context=discovery_market_context(request),
                checkpoints=checkpoints,
                cost_ledger=cost_ledger,
            )
            shared = await self.market_store.save(
                input_digest=input_digest,
                snapshot=snapshot,
                now=now,
            )
        grid, observations = await self._collect_grid(
            request, shared, checkpoints, cost_ledger, grid_deadline, progress,
        )
        if progress is not None:
            await progress("ranking_candidates", 70, "Ranking competitor candidates.")
            if request.supplemental_website_urls:
                await progress(
                    "validating_supplements",
                    80,
                    "Validating supplemental competitor websites.",
                )
        supplemental_urls = [str(url) for url in request.supplemental_website_urls]
        supplemental_gaps: list[DataGap] = []
        if supplemental_urls and self.supplemental_validator is not None:
            base_ranking = rank_competitor_candidates(
                shared.snapshot,
                business=request.business_identity,
                primary_service=request.primary_service,
                target_market=request.target_market,
            )
            eligible_by_domain = {
                record.identity.normalized_domain: record
                for record in base_ranking.audit_records
                if record.disposition == "eligible" and record.candidate is not None
            }
            validated_urls: list[str] = []
            for website_url in supplemental_urls:
                record = eligible_by_domain.get(normalize_domain(website_url))
                if record is None:
                    validated_urls.append(website_url)
                    continue
                assert record.candidate is not None
                valid = await self.supplemental_validator.validate(
                    website_url=website_url,
                    expected_name=record.candidate.business_name,
                    primary_service=request.primary_service,
                    target_market=request.target_market,
                )
                if valid:
                    validated_urls.append(website_url)
                else:
                    supplemental_gaps.append(
                        DataGap(
                            gap_code="SUPPLEMENTAL_COMPETITOR_IDENTITY_UNVERIFIED",
                            message="A supplemental competitor homepage did not confirm its market identity.",
                            blocking=False,
                            resolution="Choose another market-visible competitor or run discovery again.",
                        )
                    )
            supplemental_urls = validated_urls
        ranking = None
        if observations is not None:
            try:
                ranking, rivals = select_rivals(observations, shared.snapshot, request)
                candidate_digest = rivals.candidate_digest(
                    input_digest=input_digest, market_checksum=shared.snapshot_checksum,
                    snapshot=observations.reference(), candidates=ranking.candidates, ready=ranking.ready_for_confirmation,
                )
                grid["local_rank_grid_rivals"] = rivals
            except Exception as exc:
                # Optional evidence must never strand a paid workflow.
                logger.warning("Optional grid selection unavailable error=%s", type(exc).__name__)
                ranking = None
        if ranking is None:
            ranking = rank_competitor_candidates(
                shared.snapshot,
                business=request.business_identity,
                primary_service=request.primary_service,
                target_market=request.target_market,
                supplemental_website_urls=supplemental_urls,
                industry=request.industry_v26 and supports_industry(request),
            )
            candidate_digest = request_digest(
                {
                    "schema_version": "competitor_candidate_set_v1",
                    "input_digest": input_digest,
                    "supplemental_website_urls": supplemental_urls,
                    "ranking": ranking.model_dump(mode="json"),
                }
            )
        limitations = list(dict.fromkeys([*shared.snapshot.limitations, *ranking.limitations]))
        return CompetitorDiscoveryResult(
            **grid,
            discovery_id=discovery_job_id,
            case_id=request.case_id,
            input_digest=input_digest,
            candidate_digest=candidate_digest,
            market_snapshot_id=shared.snapshot_id,
            market_snapshot_checksum=shared.snapshot_checksum,
            candidates=ranking.candidates,
            ready_for_confirmation=ranking.ready_for_confirmation,
            data_gaps=[*ranking.data_gaps, *supplemental_gaps],
            limitations=limitations,
            created_at=now,
            expires_at=shared.expires_at,
        )

    async def _collect_grid(self, request, shared, checkpoints, ledger, deadline, progress):
        if not settings.V22_LOCAL_GRID_ENABLED:
            return {}, None
        if not request.local_rank_grid:
            logger.info("Optional local grid skipped reason=no_business")
            return {}, None
        if self.grid_stage is None:
            return {"local_rank_grid_skip_reason": "unavailable"}, None
        try:
            if progress is not None:
                await progress("collecting_market", 60, "Collecting optional local search observations.")
            grid = await self.grid_stage.enrich(
                request=request, input_digest=shared.input_digest, city=shared.snapshot.target_point,
                checkpoints=checkpoints, ledger=ledger, deadline=min(deadline or shared.expires_at, shared.expires_at),
            )
            ref = grid.get("local_rank_grid_snapshot")
            if not ref:
                return grid, None
            saved = await GridStore(self.market_store).get(
                ref.snapshot_id, case_id=request.case_id, input_digest=shared.input_digest,
            )
            if (saved is None or saved.reference() != ref
                    or [(b.business_line_id, b.query) for b in saved.businesses]
                    != [(b.business_line_id, b.query) for b in request.local_rank_grid]):
                raise ValueError("invalid grid selection input")
            # Keep the audit reference, but a wholly failed grid cannot replace the old ranking.
            if all(p.status == "failed" for line in saved.businesses for p in line.points):
                return grid, None
            return grid, saved
        except Exception as exc:
            logger.warning("Optional local grid unavailable error=%s", type(exc).__name__)
            return {"local_rank_grid_skip_reason": "unavailable"}, None
