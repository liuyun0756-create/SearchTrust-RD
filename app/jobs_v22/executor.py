"""Execution boundaries for the isolated SearchTrust v2.2 pipeline."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Protocol
from uuid import UUID

from pydantic import ValidationError

from app.api.v2.models import AnalyzeRequest
from app.api.v2.competitor_models import CompetitorDiscoveryResult
from app.collectors.site_inventory_models import SiteInventorySnapshot
from app.competitors_v22.models import CompetitorCollectionSnapshot, SharedMarketSnapshot
from app.competitors_v22.selection import AnalysisDiscoveryLink, AnalysisRequestEnvelope
from app.jobs_v22.checkpoints import JobCheckpoints
from app.jobs_v22.cost_ledger import JobCostLedger
from app.jobs_v22.digest import canonical_json_bytes
from app.jobs_v22.errors import DeterministicJobError
from app.jobs_v22.customer_public_gbp_stage import CustomerPublicGbpCollection
from app.jobs_v22.verified_models import VerifiedRequestEnvelope
from app.report_v22.models import ReportV22
from app.report_v22.public_gbp_models import CustomerPublicGbpReference, CustomerPublicGbpSnapshot


ExecutorRequest = dict[str, Any] | AnalysisRequestEnvelope | VerifiedRequestEnvelope


class V22JobExecutor(Protocol):
    async def execute(
        self,
        *,
        job_id: UUID,
        request: ExecutorRequest,
        submitted_at: datetime,
        checkpoints: JobCheckpoints,
        cost_ledger: JobCostLedger | None = None,
    ) -> ReportV22: ...


class DiscoveryStore(Protocol):
    async def require_state(self, discovery_id: UUID) -> Any: ...


class MarketStore(Protocol):
    async def get(
        self,
        *,
        input_digest: str,
        now: datetime,
        snapshot_id: UUID | None = None,
    ) -> SharedMarketSnapshot | None: ...


class SiteStage(Protocol):
    async def collect(
        self,
        *,
        job_id: UUID,
        request: AnalyzeRequest,
        checkpoints: JobCheckpoints,
        cost_ledger: JobCostLedger | None = None,
    ) -> SiteInventorySnapshot: ...


class CompetitorStage(Protocol):
    async def collect(
        self,
        *,
        job_id: UUID,
        request: AnalyzeRequest,
        discovery: CompetitorDiscoveryResult,
        shared_market: SharedMarketSnapshot,
        checkpoints: JobCheckpoints,
        cost_ledger: JobCostLedger | None = None,
    ) -> CompetitorCollectionSnapshot: ...


class CustomerPublicGbpStage(Protocol):
    async def collect(
        self,
        *,
        job_id: UUID,
        request: AnalyzeRequest,
        submitted_at: datetime,
        checkpoints: JobCheckpoints,
        cost_ledger: JobCostLedger | None = None,
    ) -> CustomerPublicGbpCollection: ...


class ProspectReportPipeline(Protocol):
    async def build(
        self,
        *,
        job_id: UUID,
        request: AnalyzeRequest,
        site_inventory: SiteInventorySnapshot,
        discovery: CompetitorDiscoveryResult,
        shared_market: SharedMarketSnapshot,
        competitor_collection: CompetitorCollectionSnapshot,
        public_gbp_snapshot: CustomerPublicGbpSnapshot,
        public_gbp_reference: CustomerPublicGbpReference,
        submitted_at: datetime,
        checkpoints: JobCheckpoints,
        cost_ledger: JobCostLedger | None = None,
    ) -> ReportV22: ...


class ResultPersister(Protocol):
    async def persist(
        self,
        *,
        job_id: UUID,
        request: AnalyzeRequest,
        site_inventory: SiteInventorySnapshot,
        shared_market: SharedMarketSnapshot,
        competitor_collection: CompetitorCollectionSnapshot,
        public_gbp_snapshot: CustomerPublicGbpSnapshot,
        public_gbp_reference: CustomerPublicGbpReference,
        report: ReportV22,
        run_generation: int | None = None,
    ) -> None: ...


@dataclass(frozen=True)
class CollectedProspectSources:
    site_inventory: SiteInventorySnapshot
    discovery: CompetitorDiscoveryResult
    shared_market: SharedMarketSnapshot
    competitor_collection: CompetitorCollectionSnapshot
    customer_public_gbp: CustomerPublicGbpCollection


class ProspectV22Executor:
    """Run a prospect report from the exact discovery snapshot the user confirmed."""

    def __init__(
        self,
        *,
        discovery_store: DiscoveryStore,
        market_store: MarketStore,
        site_stage: SiteStage,
        customer_public_gbp_stage: CustomerPublicGbpStage,
        competitor_stage: CompetitorStage,
        report_pipeline: ProspectReportPipeline,
        result_persister: ResultPersister | None = None,
        clock=None,
    ) -> None:
        self.discovery_store = discovery_store
        self.market_store = market_store
        self.site_stage = site_stage
        self.customer_public_gbp_stage = customer_public_gbp_stage
        self.competitor_stage = competitor_stage
        self.report_pipeline = report_pipeline
        self.result_persister = result_persister
        self.clock = clock or (lambda: datetime.now(timezone.utc))

    @staticmethod
    def _validate_envelope(request: ExecutorRequest) -> AnalysisRequestEnvelope:
        try:
            if isinstance(request, AnalysisRequestEnvelope):
                return AnalysisRequestEnvelope.model_validate(
                    request.model_dump(mode="python")
                )
            return AnalysisRequestEnvelope.model_validate_json(canonical_json_bytes(request))
        except (TypeError, ValueError, ValidationError):
            raise DeterministicJobError(
                "V22_ANALYSIS_REQUEST_INVALID",
                "The saved analysis request could not be validated.",
            ) from None

    @staticmethod
    def _validate_discovery_link(link: AnalysisDiscoveryLink, state: Any):
        result = getattr(state, "result", None)
        if (
            getattr(state, "status", None) != "succeeded"
            or not isinstance(result, CompetitorDiscoveryResult)
            or result.discovery_id != link.discovery_id
            or not result.grid_digest_valid()
            or result.candidate_digest != link.candidate_digest
            or result.market_snapshot_id != link.market_snapshot_id
            or result.market_snapshot_checksum != link.market_snapshot_checksum
            or result.local_rank_grid_snapshot != link.local_rank_grid_snapshot
        ):
            raise DeterministicJobError(
                "V22_COMPETITOR_DISCOVERY_INVALID",
                "The confirmed competitor discovery is unavailable or has changed.",
            )
        return result

    async def collect_sources(
        self,
        *,
        job_id: UUID,
        request: ExecutorRequest,
        submitted_at: datetime,
        checkpoints: JobCheckpoints,
        cost_ledger: JobCostLedger | None = None,
    ) -> CollectedProspectSources:
        envelope = self._validate_envelope(request)
        analyze = envelope.analyze_request
        if analyze.report_type != "prospect":
            raise DeterministicJobError(
                "V22_ANALYSIS_MODE_UNSUPPORTED",
                "This worker currently supports prospect reports only.",
            )

        return await self.collect_confirmed_sources(job_id=job_id, request=analyze,
            discovery_link=envelope.competitor_discovery, submitted_at=submitted_at,
            checkpoints=checkpoints, cost_ledger=cost_ledger)

    async def collect_confirmed_sources(self, *, job_id, request, discovery_link,
                                        submitted_at, checkpoints, cost_ledger):
        """Source-only seam shared with first service; never creates a report."""
        analyze = request
        await checkpoints.report_progress("collecting_market")
        state = await self.discovery_store.require_state(
            discovery_link.discovery_id
        )
        discovery = self._validate_discovery_link(discovery_link, state)
        shared_market = await self.market_store.get(
            input_digest=discovery.input_digest,
            now=self.clock(),
            snapshot_id=discovery.market_snapshot_id,
        )
        link = discovery_link
        if (
            shared_market is None
            or shared_market.snapshot_id != link.market_snapshot_id
            or shared_market.snapshot_checksum != link.market_snapshot_checksum
            or shared_market.input_digest != discovery.input_digest
        ):
            raise DeterministicJobError(
                "V22_COMPETITOR_MARKET_SNAPSHOT_INVALID",
                "The confirmed market snapshot is unavailable or has expired.",
            )

        await checkpoints.report_progress("collecting_site")
        site_inventory = await self.site_stage.collect(
            job_id=job_id,
            request=analyze,
            checkpoints=checkpoints,
            cost_ledger=cost_ledger,
        )
        customer_public_gbp = await self.customer_public_gbp_stage.collect(
            job_id=job_id,
            request=analyze,
            submitted_at=submitted_at,
            checkpoints=checkpoints,
            cost_ledger=cost_ledger,
        )
        await checkpoints.report_progress("collecting_competitors")
        competitor_collection = await self.competitor_stage.collect(
            job_id=job_id,
            request=analyze,
            discovery=discovery,
            shared_market=shared_market,
            checkpoints=checkpoints,
            cost_ledger=cost_ledger,
        )
        await checkpoints.report_progress("building_evidence")
        return CollectedProspectSources(site_inventory, discovery, shared_market,
            competitor_collection, customer_public_gbp)

    async def execute(
        self, *, job_id: UUID, request: ExecutorRequest, submitted_at: datetime,
        checkpoints: JobCheckpoints, cost_ledger: JobCostLedger | None = None,
    ) -> ReportV22:
        envelope = self._validate_envelope(request)
        analyze = envelope.analyze_request
        collected = await self.collect_sources(job_id=job_id, request=envelope,
            submitted_at=submitted_at, checkpoints=checkpoints, cost_ledger=cost_ledger)
        site_inventory = collected.site_inventory
        discovery = collected.discovery
        shared_market = collected.shared_market
        competitor_collection = collected.competitor_collection
        customer_public_gbp = collected.customer_public_gbp
        report = await self.report_pipeline.build(
            job_id=job_id,
            request=analyze,
            site_inventory=site_inventory,
            discovery=discovery,
            shared_market=shared_market,
            competitor_collection=competitor_collection,
            public_gbp_snapshot=customer_public_gbp.snapshot,
            public_gbp_reference=customer_public_gbp.reference,
            submitted_at=submitted_at,
            checkpoints=checkpoints,
            cost_ledger=cost_ledger,
        )
        try:
            validated = ReportV22.model_validate(report.model_dump(mode="python"))
        except (AttributeError, TypeError, ValueError, ValidationError):
            raise DeterministicJobError(
                "V22_REPORT_INVALID",
                "The analysis result did not satisfy the v2.2 report contract.",
            ) from None
        if self.result_persister is not None:
            await self.result_persister.persist(
                job_id=job_id,
                request=analyze,
                site_inventory=site_inventory,
                shared_market=shared_market,
                competitor_collection=competitor_collection,
                public_gbp_snapshot=customer_public_gbp.snapshot,
                public_gbp_reference=customer_public_gbp.reference,
                report=validated,
                run_generation=checkpoints.run_generation,
            )
        return validated


class UnavailableV22Executor:
    """Production-safe placeholder until the real v2.2 pipeline is delivered."""

    async def execute(
        self,
        *,
        job_id: UUID,
        request: ExecutorRequest,
        submitted_at: datetime,
        checkpoints: JobCheckpoints | None,
        cost_ledger: JobCostLedger | None = None,
    ) -> ReportV22:
        raise DeterministicJobError(
            "V22_PIPELINE_NOT_READY",
            "SearchTrust v2.2 analysis is not available yet.",
        )
