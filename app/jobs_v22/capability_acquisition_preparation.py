"""Internal acquisition preparation seam; no public route or new debit here."""
from datetime import datetime, timezone
from typing import Literal
from uuid import UUID

from pydantic import AwareDatetime, Field, field_validator, model_validator

from app.competitors_v22.selection import AnalysisRequestEnvelope
from app.jobs_v22.capability_acquisition_input import build_acquisition_input
from app.jobs_v22.acquisition_input_budget import INDUSTRY_CANONICAL_TARGET, bound_customer_html
from app.jobs_v22.capability_input_repository import MAX_GENERATION_CANONICAL_BYTES
from app.jobs_v22.capability_dispatch import CapabilityDispatch, authorize_dispatch
from app.jobs_v22.cost_models import validate_cost_counters_snapshot
from app.jobs_v22.digest import canonical_json_bytes, verified_canonical_json_bytes, verified_request_digest
from app.jobs_v22.errors import DeterministicJobError, TransientJobError
from app.report_v22.capability import BusinessScope
from app.local_rank_grid.manifest import archive_grid
from app.report_v22.models import StrictModel


class AcquisitionPreparation(StrictModel):
    schema_version: Literal["v22_acquisition_preparation_v1"]
    user_id: UUID
    case_id: UUID
    job_id: UUID
    idempotency_key: str = Field(min_length=8, max_length=200, pattern=r"^[A-Za-z0-9._:-]+$")
    business: BusinessScope
    request_checksum: str = Field(pattern=r"^sha256:[a-f0-9]{64}$")
    created_at: AwareDatetime
    deadline_at: AwareDatetime
    run_generation: int = Field(ge=1)
    cost_counters: dict[str, int | float]
    dispatch: CapabilityDispatch | None

    @field_validator("cost_counters")
    @classmethod
    def bounded_costs(cls, value):
        return validate_cost_counters_snapshot(value)

    @model_validator(mode="after")
    def consistent(self):
        if (self.business.user_id != self.user_id or self.business.case_id != self.case_id
                or self.deadline_at <= self.created_at):
            raise ValueError("Invalid preparation receipt")
        if self.dispatch is not None:
            for field in ("user_id", "case_id", "job_id", "idempotency_key", "created_at", "deadline_at", "run_generation"):
                if getattr(self, field) != getattr(self.dispatch, field):
                    raise ValueError("Invalid prepared dispatch")
            if self.dispatch.request.capability_request.report_type != "prospect":
                raise ValueError("Invalid preparation mode")
        return self


def parse_acquisition_request(request):
    try:
        value = AnalysisRequestEnvelope.model_validate_json(canonical_json_bytes(request))
        if value.analyze_request.report_type != "prospect":
            raise ValueError()
        return value
    except (ValueError, TypeError, AttributeError):
        raise DeterministicJobError("V22_ACQUISITION_PREPARATION_INVALID",
            "This acquisition request could not be prepared.") from None


async def begin_acquisition_preparation(repository, *, user_id, job_id, idempotency_key,
                                        business_version_id, request):
    envelope = parse_acquisition_request(request)
    canonical = verified_canonical_json_bytes(envelope.model_dump(mode="json"))
    if len(canonical) > 150_000:
        raise DeterministicJobError("V22_ACQUISITION_PREPARATION_INVALID", "This acquisition request is too large.")
    raw = await repository.rpc.post("begin_v22_acquisition_preparation", dict(
        p_user_id=str(user_id), p_case_id=str(envelope.analyze_request.case_id), p_job_id=str(job_id),
        p_idempotency_key=idempotency_key, p_business_version_id=str(business_version_id),
        p_request_canonical=canonical.decode()))
    try:
        receipt = AcquisitionPreparation.model_validate_json(canonical_json_bytes(raw))
        req = envelope.analyze_request
        scope = receipt.business
        if (receipt.user_id != user_id or receipt.case_id != req.case_id or receipt.job_id != job_id
                or receipt.idempotency_key != idempotency_key or scope.id != business_version_id
                or receipt.request_checksum != verified_request_digest(envelope.model_dump(mode="json"))
                or scope.site_url != str(req.business_identity.site_url) or scope.primary_service != req.primary_service
                or scope.target_market != req.target_market.display_name
                or sorted(scope.competitor_sites) != sorted(str(c.website_url) for c in req.competitors)):
            raise ValueError()
        return receipt, envelope
    except (ValueError, TypeError, AttributeError):
        raise repository.rpc.invalid() from None


class CapabilityAcquisitionPreparer:
    """Called by a future intake worker with its original checkpoints/budget.

    The existing collector is reused via collect_sources, never execute: this
    phase must not generate, persist or charge for a legacy report first.
    """
    def __init__(self, *, repository, collector, discovery_verifier, clock=None, render_stage=None, target_keywords_enabled=False, gbp_comparison_enabled=False, landing_page_comparison_enabled=False, comparison_reasons_enabled=False, local_entity_coverage_enabled=False, action_example_copy_enabled=False, customer_reviews_stage=None, customer_report_enabled=False, customer_narrative_enabled=False, industry_accounts=''):
        # Only the entire setting can be a wildcard, never an entry in a CSV.
        self.industry_all_accounts = industry_accounts.strip() == "all"
        self.industry_accounts = {x.strip() for x in industry_accounts.split(',') if x.strip()}
        self.target_keywords_enabled = target_keywords_enabled
        self.gbp_comparison_enabled = gbp_comparison_enabled
        self.landing_page_comparison_enabled = landing_page_comparison_enabled
        self.comparison_reasons_enabled = comparison_reasons_enabled
        self.local_entity_coverage_enabled = local_entity_coverage_enabled
        self.action_example_copy_enabled = action_example_copy_enabled
        self.customer_reviews_stage = customer_reviews_stage
        self.customer_report_enabled = customer_report_enabled
        self.customer_narrative_enabled = customer_narrative_enabled
        self.repository = repository
        self.collector = collector
        self.render_stage = render_stage
        self.discovery_verifier = discovery_verifier
        self.clock = clock or (lambda: datetime.now(timezone.utc))

    def industry_account_enabled(self, user_id: UUID) -> bool:
        return isinstance(user_id, UUID) and (
            self.industry_all_accounts or str(user_id) in self.industry_accounts
        )

    async def prepare(self, *, user_id, job_id, idempotency_key, business_version_id,
                      request, checkpoints, cost_ledger):
        receipt, envelope = await begin_acquisition_preparation(self.repository, user_id=user_id,
            job_id=job_id, idempotency_key=idempotency_key, business_version_id=business_version_id, request=request)
        # This also recovers a successful prepare whose HTTP response was lost.
        if receipt.dispatch is not None:
            return receipt.dispatch
        if (not receipt.created_at <= self.clock() < receipt.deadline_at
                or checkpoints.run_generation != receipt.run_generation
                or cost_ledger is None or cost_ledger.job_id != job_id
                or cost_ledger.job_created_at != receipt.created_at):
            raise DeterministicJobError("V22_ACQUISITION_PREPARATION_INVALID",
                "This analysis cannot resume with a different deadline or execution budget.")
        if receipt.cost_counters and not await cost_ledger.redis.exists(cost_ledger.key):
            raise TransientJobError("CAPABILITY_RECOVERY_REQUIRED", "This analysis is awaiting recovery.")
        link = await self.discovery_verifier.verify(discovery_id=envelope.competitor_discovery.discovery_id,
            request=envelope.analyze_request, now=self.clock())
        if link != envelope.competitor_discovery:
            raise DeterministicJobError("V22_ACQUISITION_PREPARATION_INVALID", "The confirmed discovery changed.")
        if envelope.target_keywords is not None and not self.target_keywords_enabled:
            raise DeterministicJobError("TARGET_KEYWORDS_UNAVAILABLE", "Target keyword generation is unavailable for this saved workflow.")
        from app.industry_profiles.catalog import supports_industry
        industry = (self.customer_report_enabled and self.customer_narrative_enabled
                    and supports_industry(envelope.analyze_request)
                    and self.industry_account_enabled(receipt.user_id) and envelope.target_keywords is not None)
        if len(envelope.analyze_request.queries) > 5 and not industry:
            raise DeterministicJobError("TARGET_KEYWORDS_UNAVAILABLE", "This keyword plan requires industry comparison.")
        if industry:
            from app.competitors_v22.map_panel import cid_of
            cids = {cid_of(c.public_gbp_url) for c in envelope.analyze_request.competitors}
            # A grid panel is explicitly editable (1–3). Keep the fixed legacy trio otherwise.
            if link.local_rank_grid_snapshot is not None:
                if None in cids or len(cids) != len(envelope.analyze_request.competitors):
                    raise DeterministicJobError("COMPETITOR_SELECTION_INVALID", "Distinct Google profiles are required.")
            elif None in cids or len(cids) != 3:
                raise DeterministicJobError("COMPETITOR_SELECTION_INVALID", "Three separate Google profiles are required.")
        collected = await self.collector.collect_sources(job_id=job_id, request=envelope,
            submitted_at=receipt.created_at, checkpoints=checkpoints, cost_ledger=cost_ledger)
        def build_input(sources, rendered=None):
            manifest, value = build_acquisition_input(user_id=user_id, job_id=job_id, business=receipt.business,
                request=envelope.analyze_request, collected=sources, created_at=receipt.created_at,
                deadline_at=receipt.deadline_at, now=self.clock(), rendered=rendered)
            if self.target_keywords_enabled and envelope.target_keywords is not None:
                if value.evidence_input.context.queries != envelope.target_keywords.queries:
                    raise DeterministicJobError("TARGET_KEYWORDS_DISCOVERY_CONFLICT", "The saved search sample does not match the confirmed keywords.")
                from app.report_v22.keyword_visibility import prepare_keyword_input
                manifest, value = prepare_keyword_input(manifest, value, confirmed_queries=envelope.target_keywords.queries, industry=industry)
            from app.report_v22.local_entity_coverage import RULESET as LOCAL_ENTITY_RULESET, select_local_entity_ruleset
            selected_ruleset = select_local_entity_ruleset(
                self.gbp_comparison_enabled, self.landing_page_comparison_enabled,
                self.comparison_reasons_enabled, self.local_entity_coverage_enabled)
            from app.report_v22.action_advice import (
                RULESET as ADVICE_RULESET, prepare_action_advice_input, select_action_advice_ruleset,
            )
            selected_ruleset = select_action_advice_ruleset(selected_ruleset, self.action_example_copy_enabled)
            if selected_ruleset in {LOCAL_ENTITY_RULESET, ADVICE_RULESET}:
                from app.report_v22.local_entity_coverage import prepare_local_entity_input
                manifest, value = prepare_local_entity_input(manifest, value)
                return prepare_action_advice_input(manifest, value) if selected_ruleset == ADVICE_RULESET else (manifest, value)
            if self.gbp_comparison_enabled:
                from app.report_v22.gbp_comparison import prepare_comparison_input
                manifest, value = prepare_comparison_input(manifest, value)
                if selected_ruleset in {"v22_capability_public_v16", "v22_capability_public_v17"}:
                    from app.report_v22.landing_page_comparison import prepare_landing_input
                    manifest, value = prepare_landing_input(manifest, value)
                    if selected_ruleset == "v22_capability_public_v17":
                        from app.report_v22.comparison_reasons import prepare_reasons_input
                        manifest, value = prepare_reasons_input(manifest, value)
            return manifest, value

        manifest, value = build_input(collected)
        generation_size = len(verified_canonical_json_bytes(value.model_dump(mode="json")))
        excess = max(0, generation_size - INDUSTRY_CANONICAL_TARGET) if industry else 0
        if excess or generation_size > MAX_GENERATION_CANONICAL_BYTES:
            limited = bound_customer_html(collected, max_html_bytes=value.site_business_limits.max_html_bytes_total,
                required_urls=receipt.business.target_pages, trim_optional_bytes=excess,
                hard_excess=generation_size - MAX_GENERATION_CANONICAL_BYTES)
            if limited is not collected:
                collected = limited
                manifest, value = build_input(collected)
        # Rendering binds to the admitted static snapshot, so apply the budget
        # before computing its checkpoint key or collecting/rendering any page.
        rendered = None
        if self.render_stage is not None:
            rendered = await self.render_stage.collect(job_id=job_id, business=receipt.business,
                static=collected.site_inventory, gbp=collected.customer_public_gbp.snapshot,
                country=envelope.analyze_request.target_market.country_code,
                checkpoints=checkpoints, cost_ledger=cost_ledger)
        if rendered is not None:
            manifest, value = build_input(collected, rendered)
        pin = await self.repository.acquisition_identity_pin(user_id=user_id, case_id=receipt.case_id, job_id=job_id)
        if pin is not None:
            from app.report_v22.identity_inheritance import PinnedPreflightBranch, inherit_identity, inherit_preflight_branch
            if isinstance(pin, PinnedPreflightBranch):
                # Only the job -> charge -> immutable reservation lookup confers this trust.
                manifest, value = inherit_preflight_branch(manifest, value, pin, reservation_bound=True)
            else:
                manifest, value = inherit_identity(manifest, value, pin)
        if self.customer_reviews_stage is not None:
            from app.jobs_v22.customer_gbp_review_binding import bind_customer_review_sample, eligible_profile
            from app.report_v22.capability import instant

            profile = eligible_profile(manifest, value)
            if profile is not None:
                deadline = min(receipt.deadline_at, *(instant(source.expires_at) for source in manifest.snapshots))
                sample = await self.customer_reviews_stage.collect(job_id=job_id, snapshot=profile.payload,
                    branch_ref=value.business_identity.selected_branch_ref, checkpoints=checkpoints,
                    cost_ledger=cost_ledger, deadline_at=deadline)
                if sample is not None and sample.completed_at < deadline:
                    manifest, value = bind_customer_review_sample(manifest, value, sample)
        if self.customer_report_enabled:
            from app.report_v22.customer_report_version import promote_public_manifest

            source = "none"
            if pin is not None:
                source = "automatic" if isinstance(pin, PinnedPreflightBranch) and pin.evidence.receipt_source == "automatic" else "manual"
            manifest = promote_public_manifest(manifest, narrative=self.customer_narrative_enabled,
                                               industry=industry, receipt_source=source)
        # Do not compensate on a timeout: SQL may have committed. The next begin
        # recovers its dispatch; the database deadline handles genuine orphans.
        await self.repository.prepare(manifest=manifest, request=value, run_generation=receipt.run_generation)
        result = await authorize_dispatch(self.repository, user_id=user_id, case_id=receipt.case_id,
            job_id=job_id, idempotency_key=idempotency_key)
        if (result.request.capability_request.manifest_id != manifest.id
                or result.request.capability_request.input_checksum != manifest.input_checksum):
            raise self.repository.rpc.invalid()
        if link.local_rank_grid_snapshot is not None:
            await archive_grid(repository=self.repository, verifier=self.discovery_verifier, collected=collected,
                               manifest=manifest, deadline=receipt.deadline_at, now=self.clock(), public_input=value)
        return result
