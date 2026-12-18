"""Internal interfaces only; the frozen Finding and LayerAssessment stay intact."""
from typing import Literal
from uuid import UUID

from pydantic import Field, HttpUrl, PrivateAttr, model_validator, model_serializer

from app.collectors.site_inventory_models import SitePageType
from app.report_v22.evidence_models import EvidenceBuildInput, EvidenceBuildResult
from app.report_v22.models import BusinessIdentity, CompetitorId, EvidenceId, Finding, FindingId, LayerAssessment, StrictModel
from app.report_v22.business_identity_v2 import BusinessIdentityV2
from app.report_v22.site_business_models import SiteBusinessLimits
from app.report_v22.site_gbp_alignment_models import SiteGbpAlignmentLimits, SiteGbpAlignmentResult

EvaluationState = Literal["triggered", "not_triggered", "not_checked"]
EvaluationReason = Literal[
    "sample_not_local", "page_out_of_scope", "hours_not_comparable", "conflicting_hours_sources",
    "condition_met", "condition_not_met", "source_missing", "source_ineligible",
    "field_not_observed", "insufficient_sample", "identity_unresolved",
    "rank_basis_mismatch", "comparison_time_gap", "ambiguous_page_observations",
    "customer_public_gbp_missing", "semantic_rules_not_implemented", "gbp_alignment_not_implemented",
    "exact_match", "semantic_match", "partial_match", "value_mismatch",
    "site_field_missing", "gbp_field_missing", "both_fields_missing", "field_not_applicable",
    "site_content_not_checked", "comparator_unsupported", "operating_model_unresolved", "operating_location_unresolved",
]


class PublicFindingsLimits(StrictModel):
    max_findings: int = Field(default=10_000, ge=1, le=10_000)
    max_evaluations: int = Field(default=20_000, ge=1, le=20_000)
    max_bytes: int = Field(default=20_000_000, ge=1, le=20_000_000)


class PublicFindingsInput(StrictModel):
    schema_version: Literal["public_findings_input_v2"] | None = None

    @model_serializer(mode="wrap")
    def preserve_legacy_input(self, handler):
        result = handler(self)
        if self.schema_version is None:
            result.pop("schema_version", None)
        return result

    @model_validator(mode="after")
    def versioned_identity(self):
        v2 = isinstance(self.business_identity, BusinessIdentityV2)
        if v2 != (self.schema_version == "public_findings_input_v2"):
            raise ValueError("identity and request version mismatch")
        if not v2 and "schema_version" in self.model_fields_set:
            raise ValueError("historical request must not carry version metadata")
        return self

    evidence_input: EvidenceBuildInput
    business_identity: BusinessIdentity | BusinessIdentityV2 | None = None
    site_business_limits: SiteBusinessLimits = Field(default_factory=SiteBusinessLimits)
    site_gbp_alignment_limits: SiteGbpAlignmentLimits = Field(default_factory=SiteGbpAlignmentLimits)
    limits: PublicFindingsLimits = Field(default_factory=PublicFindingsLimits)


class RuleTarget(StrictModel):
    kind: Literal["site", "page", "title_group", "market", "page_type", "customer_gbp"]
    snapshot_id: UUID | None = None
    urls: list[HttpUrl] = Field(default_factory=list)
    title_key: str | None = None
    query: str | None = None
    result_type: Literal["maps", "local_pack", "organic"] | None = None
    latitude: float | None = Field(default=None, ge=-90, le=90)
    longitude: float | None = Field(default=None, ge=-180, le=180)
    country_code: str | None = None
    language: str | None = None
    device: Literal["desktop", "mobile"] | None = None
    page_type: SitePageType | None = None
    competitor_ids: list[CompetitorId] = Field(default_factory=list)

    @model_validator(mode="after")
    def canonical_sets(self):
        self.urls = sorted(set(self.urls), key=str)
        self.competitor_ids = sorted(set(self.competitor_ids))
        return self


class RuleEvaluation(StrictModel):
    rule_id: str
    rule_version: str
    target: RuleTarget
    state: EvaluationState
    reason: EvaluationReason
    evidence_ids: list[EvidenceId] = Field(default_factory=list)
    comparator_ids: list[EvidenceId] = Field(default_factory=list)
    finding_id: FindingId | None = None
    limitations: list[str] = Field(default_factory=list)


class RuleOutcome(StrictModel):
    evaluation: RuleEvaluation
    finding: Finding | None = None


class SamplingCounts(StrictModel):
    discovered: int | None = Field(default=None, ge=0)
    checked: int | None = Field(default=None, ge=0)
    eligible_html: int | None = Field(default=None, ge=0)
    deep_analyzed: int | None = Field(default=None, ge=0)


class FindingsRollup(StrictModel):
    scope: Literal["sampled_site", "sampled_page_type"]
    site_url: HttpUrl
    page_type: SitePageType | None = None
    urls: list[HttpUrl] = Field(default_factory=list)
    counts: SamplingCounts
    finding_ids: list[FindingId]
    evidence_ids: list[EvidenceId]
    layers: list[LayerAssessment]
    limitations: list[str]


class PublicFindingsResult(StrictModel):
    # Internal handoff only: never exported into frozen findings contracts.
    _inherited_notes: dict[str, list[str]] = PrivateAttr(default_factory=dict)
    _phone_links: list[tuple[str, str]] = PrivateAttr(default_factory=list)
    _resource_limited_pages: list[str] = PrivateAttr(default_factory=list)
    _hours_alignment: dict | None = PrivateAttr(default=None)
    _contact_alignment: SiteGbpAlignmentResult | None = PrivateAttr(default=None)
    ruleset_version: Literal["v22_public_findings_v1"] = "v22_public_findings_v1"
    evidence_result: EvidenceBuildResult
    findings: list[Finding]
    rule_evaluations: list[RuleEvaluation]
    site_rollup: FindingsRollup
    cluster_rollups: list[FindingsRollup]
