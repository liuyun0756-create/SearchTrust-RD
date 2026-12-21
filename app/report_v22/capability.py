"""Versioned P1 capability contracts; existing 2.2.1 jobs keep their contract."""
from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal, get_args
from uuid import UUID

from pydantic import ConfigDict, Field, FiniteFloat, ValidationInfo, field_validator, model_serializer, model_validator

from app.jobs_v22.digest import verified_request_digest
from app.report_v22.models import StrictModel as LegacyStrictModel, TargetMarket


class StrictModel(LegacyStrictModel):
    # Preserve exact evidence and timestamp bytes across Python and JavaScript.
    model_config = ConfigDict(str_strip_whitespace=False, revalidate_instances="always")

    @field_validator("*", mode="before")
    @classmethod
    def canonical_uuid_text(cls, value, info: ValidationInfo):
        annotation=cls.model_fields[info.field_name].annotation
        if (annotation is UUID or UUID in get_args(annotation)) and isinstance(value,str) and value != value.lower():
            raise ValueError("UUID text must be lowercase")
        return value


Text = Annotated[str, Field(min_length=1, max_length=2000, pattern=r"\S")]
Label = Annotated[str, Field(min_length=1, max_length=200, pattern=r"\S")]
Timestamp = Annotated[str, Field(pattern=r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?Z$", json_schema_extra={"format":"date-time"})]
SafeInteger = Annotated[int, Field(ge=-9007199254740991, le=9007199254740991)]
Checksum = Annotated[str, Field(pattern=r"^sha256:[a-f0-9]{64}$")]
SourceKind = Literal["site", "serp", "competitor", "public_gbp", "gsc", "ga4", "official_gbp", "rendered"]
Mode = Literal["acquisition", "after_acquisition", "first_service", "review"]
SOURCE_ORDER = ("site", "serp", "competitor", "public_gbp", "gsc", "ga4", "official_gbp", "rendered")
SOURCE_SCHEMAS = dict(zip(SOURCE_ORDER, ("site_inventory_snapshot_v1", "serp_market_snapshot_v1",
    "competitor_collection_snapshot_v1", "customer_public_gbp_snapshot_v1", "gsc_sync_v1", "ga4_sync_v1", "gbp_sync_v1", "site_rendered_snapshot_v1")))


def instant(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


class ExecutionConditions(StrictModel):
    capacity: Literal["unknown", "limited", "available"]
    publishing_access: Literal["unknown", "needs_approval", "available"]


class BusinessScope(StrictModel):
    id: UUID
    user_id: UUID
    case_id: UUID
    revision: int = Field(ge=1)
    site_url: str = Field(pattern=r"^https?://[^\s]+$", max_length=2000)
    primary_service: Label
    target_market: Label
    target_pages: list[Text] = Field(max_length=20)
    competitor_sites: list[Text] = Field(min_length=1, max_length=3)
    priority: Label | None
    confirmation_source: Literal["seo_confirmation", "client_confirmation"]
    confirmed_at: Timestamp
    execution_conditions: ExecutionConditions | None = None

    @model_serializer(mode="wrap")
    def preserve_historical_scope(self, handler):
        result = handler(self)
        if self.execution_conditions is None:
            result.pop("execution_conditions", None)
        return result

    @model_validator(mode="after")
    def validate_competitors(self):
        if self.execution_conditions is None and "execution_conditions" in self.model_fields_set:
            raise ValueError("absent historical conditions must not be null")
        from urllib.parse import urlsplit
        domains = []
        for site in [self.site_url, *self.competitor_sites]:
            parsed = urlsplit(site)
            if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password:
                raise ValueError("invalid business website")
            domains.append(parsed.hostname.lower().removeprefix("www."))
        if len(set(domains)) != len(domains):
            raise ValueError("duplicate business or competitor domain")
        instant(self.confirmed_at)
        return self


class SnapshotReference(StrictModel):
    snapshot_id: UUID
    case_id: UUID
    source_kind: SourceKind
    schema_version: Label
    payload_checksum: Checksum
    fetched_at: Timestamp
    expires_at: Timestamp
    health: Literal["healthy"]
    identity_match: Literal["matched"]
    binding_id: UUID | None
    scope: Text


class ReportReference(StrictModel):
    report_id: UUID
    case_id: UUID
    report_type: Literal["prospect", "verified_execution"]
    version: int = Field(ge=1)
    payload_checksum: Checksum


class ImplementationReference(StrictModel):
    id: UUID
    revision: int = Field(ge=1)
    checksum: Checksum


from app.report_v22.action_advice_models import ActionAdvice
from app.report_v22.keyword_visibility import KeywordVisibility
from app.report_v22.gbp_comparison import GbpComparison
from app.report_v22.landing_page_comparison import LandingComparison
from app.report_v22.local_entity_coverage import LocalEntityCoverage
from app.report_v22.comparison_reasons import PossibleReasons, build_possible_reasons
from app.report_v22.customer_review_sample import (
    BASE_RULESETS as REVIEWS_BASE_RULESETS, MANIFEST_SCHEMA as REVIEWS_MANIFEST,
    REPORT_SCHEMA as REVIEWS_REPORT, RULESET as REVIEWS_RULESET, SNAPSHOT_SCHEMA as REVIEWS_SNAPSHOT,
)
from app.report_v22.identity_inheritance_contract import (
    BASE_VERSIONS, BaseRuleset, MANIFEST_SCHEMA as INHERITED_MANIFEST, REPORT_SCHEMA as INHERITED_REPORT,
    RULESET as INHERITED_RULESET, IdentityInheritance,
)
from app.report_v22.customer_report_version import (
    CUSTOMER_VERSIONS, INDUSTRY_REPORT, INDUSTRY_MANIFEST, NARRATIVE_RULESET, NARRATIVE_MANIFEST, NARRATIVE_REPORT,
    RULESET as CUSTOMER_REPORT_RULESET, MANIFEST_SCHEMA as CUSTOMER_REPORT_MANIFEST, REPORT_SCHEMA as CUSTOMER_REPORT,
)


from app.report_v22.customer_narrative import CustomerNarrative, profile_match_kind


class AnalysisInputManifest(StrictModel):
    schema_version: Literal["v22_analysis_input_v1", "v22_analysis_input_v2", "v22_analysis_input_v3", "v22_analysis_input_v4", "v22_analysis_input_v5", "v22_analysis_input_v6", "v22_analysis_input_v7", "v22_analysis_input_v8", "v22_analysis_input_v10", "v22_analysis_input_v11", "v22_analysis_input_v12", "v22_analysis_input_v13", "v22_analysis_input_v14", "v22_analysis_input_v15"]
    id: UUID
    job_id: UUID
    user_id: UUID
    case_id: UUID
    mode: Mode
    business: BusinessScope
    snapshots: list[SnapshotReference] = Field(min_length=4, max_length=8)
    evaluated_at: Timestamp
    ruleset_version: Label
    generation_input_checksum: Checksum
    previous_report: ReportReference | None
    implementation: ImplementationReference | None
    input_checksum: Checksum
    keyword_queries: list[Annotated[str, Field(min_length=1, max_length=300)]] | None = Field(default=None, min_length=3, max_length=10)
    identity_version_id: UUID | None = None
    identity_checksum: Checksum | None = None
    target_market: TargetMarket | None = None
    evidence_as_of: Timestamp | None = None
    execution_type: Literal["public_reassessment"] | None = None
    base_report_ref: ReportReference | None = None

    # Absent on historical inputs. "none" is an explicit absence of a pinned receipt.
    branch_receipt_source: Literal["none", "manual", "automatic"] | None = None
    identity_inheritance: IdentityInheritance | None = None
    customer_report_base_ruleset: BaseRuleset | None = None

    @property
    def content_ruleset(self):
        if self.customer_report_base_ruleset is not None:
            return self.customer_report_base_ruleset
        return self.identity_inheritance.base_ruleset if self.identity_inheritance else self.ruleset_version

    @property
    def content_schema(self):
        return BASE_VERSIONS[self.content_ruleset][0] if self.identity_inheritance or self.customer_report_base_ruleset else self.schema_version

    @property
    def has_customer_reviews(self):
        return self.ruleset_version == REVIEWS_RULESET or (
            self.ruleset_version in CUSTOMER_VERSIONS
            and any(source.source_kind == "public_gbp" and source.schema_version == REVIEWS_SNAPSHOT for source in self.snapshots)
        )

    @model_serializer(mode="wrap")
    def preserve_historical_manifest(self, handler):
        result = handler(self)
        if self.branch_receipt_source is None:
            result.pop("branch_receipt_source", None)
        if self.identity_inheritance is None:
            result.pop("identity_inheritance", None)
        if self.customer_report_base_ruleset is None:
            result.pop("customer_report_base_ruleset", None)
        if self.execution_type is None:
            result.pop("execution_type", None)
            result.pop("base_report_ref", None)
        if self.content_schema not in {"v22_analysis_input_v4", "v22_analysis_input_v5", "v22_analysis_input_v6", "v22_analysis_input_v7", "v22_analysis_input_v8", "v22_analysis_input_v10"}:
            result.pop("keyword_queries", None)
        if self.content_schema not in {"v22_analysis_input_v3", "v22_analysis_input_v4", "v22_analysis_input_v5", "v22_analysis_input_v6", "v22_analysis_input_v7", "v22_analysis_input_v8", "v22_analysis_input_v10"}:
            for key in ("identity_version_id", "identity_checksum", "target_market", "evidence_as_of"):
                result.pop(key, None)
        return result

    @model_validator(mode="after")
    def validate_binding(self):
        inherits = self.identity_inheritance is not None
        if "branch_receipt_source" in self.model_fields_set and (
            self.schema_version != INDUSTRY_MANIFEST or self.branch_receipt_source is None
            or (self.branch_receipt_source == "none") == inherits
        ):
            raise ValueError("receipt provenance mismatch")
        versions = {INHERITED_RULESET: INHERITED_MANIFEST, REVIEWS_RULESET: REVIEWS_MANIFEST}
        customer_report = self.ruleset_version in CUSTOMER_VERSIONS
        if (customer_report != (self.schema_version in {CUSTOMER_REPORT_MANIFEST, NARRATIVE_MANIFEST, INDUSTRY_MANIFEST})
                or customer_report and self.schema_version != CUSTOMER_VERSIONS[self.ruleset_version][0]
                or customer_report != (self.customer_report_base_ruleset is not None)
                or not customer_report and "customer_report_base_ruleset" in self.model_fields_set
                or customer_report and self.customer_report_base_ruleset not in REVIEWS_BASE_RULESETS
                or customer_report and inherits and self.identity_inheritance.base_ruleset != self.customer_report_base_ruleset):
            raise ValueError("customer report manifest and ruleset mismatch")
        if not customer_report and (inherits != (self.ruleset_version in versions)
                or inherits != (self.schema_version in versions.values())
                or inherits and self.schema_version != versions[self.ruleset_version]):
            raise ValueError("identity inheritance manifest and ruleset mismatch")
        if self.has_customer_reviews and (
                not inherits or self.identity_inheritance.branch != "retained"
                or self.content_ruleset not in REVIEWS_BASE_RULESETS):
            raise ValueError("customer review sampling requires a retained GBP branch")
        if (inherits and (self.mode != "acquisition"
                         or self.execution_type is not None and not (self.has_customer_reviews or customer_report)
                         or instant(self.identity_inheritance.confirmed_at) > instant(self.evaluated_at))
                or not inherits and "identity_inheritance" in self.model_fields_set):
            raise ValueError("identity inheritance provenance mismatch")
        v3 = self.content_schema in {"v22_analysis_input_v3", "v22_analysis_input_v4", "v22_analysis_input_v5", "v22_analysis_input_v6", "v22_analysis_input_v7", "v22_analysis_input_v8", "v22_analysis_input_v10"}
        v4 = self.content_schema in {"v22_analysis_input_v4", "v22_analysis_input_v5", "v22_analysis_input_v6", "v22_analysis_input_v7", "v22_analysis_input_v8", "v22_analysis_input_v10"}
        if (self.content_schema == "v22_analysis_input_v10") != (self.content_ruleset == "v22_capability_public_v20"):
            raise ValueError("action advice requires manifest v10 / v20")
        if (self.content_schema == "v22_analysis_input_v8") != (self.content_ruleset == "v22_capability_public_v18"):
            raise ValueError("local entity coverage requires v8 / v18")
        if (self.content_schema == "v22_analysis_input_v7") != (self.content_ruleset == "v22_capability_public_v17"):
            raise ValueError("possible reasons requires v7 / v17")
        if (self.content_schema == "v22_analysis_input_v6") != (self.content_ruleset == "v22_capability_public_v16"):
            raise ValueError("landing comparison requires v6 / v16")
        if (self.content_schema == "v22_analysis_input_v5") != (self.content_ruleset == "v22_capability_public_v15"):
            raise ValueError("GBP comparison requires manifest v5 / v15")
        if v4 != (self.content_ruleset in {"v22_capability_public_v14", "v22_capability_public_v15", "v22_capability_public_v16", "v22_capability_public_v17", "v22_capability_public_v18", "v22_capability_public_v20"}):
            raise ValueError("keyword manifest requires v14")
        if v4:
            if self.keyword_queries is None or len({q.casefold() for q in self.keyword_queries}) != len(self.keyword_queries):
                raise ValueError("confirmed keyword queries required")
        elif "keyword_queries" in self.model_fields_set:
            raise ValueError("historical manifest cannot carry keyword queries")
        if v3 != (self.content_ruleset in {"v22_capability_public_v13", "v22_capability_public_v14", "v22_capability_public_v15", "v22_capability_public_v16", "v22_capability_public_v17", "v22_capability_public_v18", "v22_capability_public_v20"}):
            raise ValueError("identity v2 requires manifest v3 and public v13")
        fields = ("identity_version_id", "identity_checksum", "target_market", "evidence_as_of")
        if v3:
            if any(getattr(self, key) is None for key in fields) or self.mode != "acquisition":
                raise ValueError("identity binding required")
            if self.target_market.display_name != self.business.target_market:
                raise ValueError("target market mismatch")
            if self.execution_type is None and self.evidence_as_of != self.evaluated_at:
                raise ValueError("acquisition cannot refresh saved evidence")
        elif any(key in self.model_fields_set for key in fields):
            raise ValueError("historical manifest cannot carry v2 identity")
        if self.execution_type:
            if (not v3 or self.base_report_ref is None or self.base_report_ref.case_id != self.case_id
                    or self.base_report_ref.report_type != "prospect" or self.base_report_ref.report_id == self.job_id
                    or instant(self.evidence_as_of) > instant(self.evaluated_at)):
                raise ValueError("public reassessment requires a separate saved public base")
        elif any(key in self.model_fields_set for key in ("execution_type", "base_report_ref")):
            raise ValueError("reassessment fields require public reassessment")
        if self.business.user_id != self.user_id or self.business.case_id != self.case_id:
            raise ValueError("business ownership mismatch")
        if instant(self.business.confirmed_at) > instant(self.evaluated_at):
            raise ValueError("business confirmation is in the future")
        kinds = [s.source_kind for s in self.snapshots]
        ids = [s.snapshot_id for s in self.snapshots]
        if len(set(kinds)) != len(kinds) or len(set(ids)) != len(ids):
            raise ValueError("duplicate snapshot source or identity")
        if kinds != sorted(kinds, key=SOURCE_ORDER.index):
            raise ValueError("snapshot order is not canonical")
        required = set(SOURCE_ORDER[:4 if self.mode == "acquisition" else 6])
        if self.content_schema in {"v22_analysis_input_v2", "v22_analysis_input_v3", "v22_analysis_input_v4", "v22_analysis_input_v5", "v22_analysis_input_v6", "v22_analysis_input_v7", "v22_analysis_input_v8", "v22_analysis_input_v10"}:
            if self.mode != "acquisition" or self.content_ruleset not in {"v22_capability_public_v7", "v22_capability_public_v8", "v22_capability_public_v9", "v22_capability_public_v10", "v22_capability_public_v11", "v22_capability_public_v12", "v22_capability_public_v13", "v22_capability_public_v14", "v22_capability_public_v15", "v22_capability_public_v16", "v22_capability_public_v17", "v22_capability_public_v18", "v22_capability_public_v20"}:
                raise ValueError("rendered inputs require their own acquisition ruleset")
            if self.content_schema == "v22_analysis_input_v2" or "rendered" in kinds:
                required.add("rendered")
        elif "rendered" in kinds or self.content_ruleset == "v22_capability_public_v7":
            raise ValueError("rendered source requires a versioned manifest")
        if not required <= set(kinds) or (self.mode == "acquisition" and set(kinds) != required):
            raise ValueError("required sources missing or private acquisition source")
        if self.has_customer_reviews != any(
            source.source_kind == "public_gbp" and source.schema_version == REVIEWS_SNAPSHOT for source in self.snapshots
        ):
            raise ValueError("customer review snapshot requires v22 and conversely")
        for source in self.snapshots:
            if source.schema_version != SOURCE_SCHEMAS[source.source_kind] and not (
                    (source.source_kind == "public_gbp" and source.schema_version in {"customer_public_gbp_snapshot_v2", REVIEWS_SNAPSHOT})
                    or (source.source_kind == "site" and source.schema_version == "site_inventory_snapshot_v3" and self.content_ruleset in {"v22_capability_public_v11", "v22_capability_public_v12", "v22_capability_public_v13", "v22_capability_public_v14", "v22_capability_public_v15", "v22_capability_public_v16", "v22_capability_public_v17", "v22_capability_public_v18", "v22_capability_public_v20"})
                    or (source.source_kind == "site" and source.schema_version == "site_inventory_snapshot_v2" and self.content_ruleset in {"v22_capability_public_v9", "v22_capability_public_v10", "v22_capability_public_v11", "v22_capability_public_v12", "v22_capability_public_v13", "v22_capability_public_v14", "v22_capability_public_v15", "v22_capability_public_v16", "v22_capability_public_v17", "v22_capability_public_v18", "v22_capability_public_v20"})):
                raise ValueError("source schema mismatch")
            if source.case_id != self.case_id or not instant(source.fetched_at) <= instant(self.evidence_as_of or self.evaluated_at) < instant(source.expires_at):
                raise ValueError("source Case or freshness mismatch")
            if (source.source_kind in {"gsc", "ga4", "official_gbp"}) != (source.binding_id is not None):
                raise ValueError("source binding mismatch")
        if self.mode in {"acquisition", "first_service"}:
            if self.previous_report is not None:
                raise ValueError("initial analysis cannot have historical report")
        elif self.previous_report is None or self.previous_report.case_id != self.case_id:
            raise ValueError("historical report missing or wrong Case")
        elif self.previous_report.report_type != ("prospect" if self.mode == "after_acquisition" else "verified_execution"):
            raise ValueError("historical report type mismatch")
        if self.previous_report is not None and self.previous_report.report_id == self.job_id:
            raise ValueError("historical report cannot be the current task")
        if (self.mode == "review") != (self.implementation is not None):
            raise ValueError("implementation reference mismatch")
        if verified_request_digest(self.model_dump(mode="json", exclude={"input_checksum"})) != self.input_checksum:
            raise ValueError("manifest checksum mismatch")
        return self


class CapabilityEvidence(StrictModel):
    id: Label
    snapshot_id: UUID
    source_kind: SourceKind
    object: Text
    field_path: Text
    observed_at: Timestamp
    value: Annotated[str, Field(max_length=2000)] | SafeInteger | FiniteFloat | bool | None
    unit: Label | None
    comparison_scope: Text
    limitations: list[Text] = Field(max_length=20)


class FindingCoverage(StrictModel):
    source: Literal["site", "gbp", "serp", "competitor", "citation", "gsc", "ga4", "rendered"]
    checked: bool


class CapabilityFinding(StrictModel):
    id: Label
    rule_id: Label
    rule_version: Label
    classification: Literal["fact", "inference", "estimate"]
    kind: Literal["fact", "inference", "recommendation"] | None = None
    status: Literal["confirmed", "not_detected", "not_checked", "not_assessed"] | None = None
    coverage: list[FindingCoverage] | None = Field(default=None, min_length=1, max_length=8)

    @model_serializer(mode="wrap")
    def preserve_unlabelled_findings(self, handler):
        value = handler(self)
        for field in ("kind", "status", "coverage"):
            if getattr(self, field) is None:
                value.pop(field, None)
        return value

    @model_validator(mode="after")
    def validate_labels(self):
        labels = (self.kind, self.status, self.coverage)
        if any(v is not None for v in labels):
            if any(v is None for v in labels):
                raise ValueError("finding labels must be complete")
            if self.kind != "fact" and self.status != "not_assessed":
                raise ValueError("non-factual findings cannot claim factual confirmation")
            if len({v.source for v in self.coverage}) != len(self.coverage):
                raise ValueError("duplicate coverage source")
        elif {"kind", "status", "coverage"} & self.model_fields_set:
            raise ValueError("historical finding labels must be absent, not null")
        return self
    severity: Literal["low", "medium", "high", "critical"]
    confidence: Literal["low", "medium", "high"]
    target: Text
    observed_fact: Text
    observed_at: Timestamp
    comparison_scope: Text
    judgment: Text
    interpretation: Literal["supported", "needs_verification", "conflicting"]
    impact_path: Text
    evidence_ids: list[Label] = Field(min_length=1, max_length=20)
    limitations: list[Text] = Field(max_length=20)


class ExecutionMaterial(StrictModel):
    id: Label
    kind: Literal["title_brief", "service_brief", "profile_correction", "technical_check", "measurement_check"]
    title: Label
    target: Text
    body: Text
    readiness: Literal["instructions", "requires_confirmation", "ready_to_use"]
    confirmation_items: list[Text] = Field(max_length=12)
    evidence_ids: list[Label] = Field(min_length=1, max_length=20)

    @model_validator(mode="after")
    def validate_readiness(self):
        if len(set(self.evidence_ids)) != len(self.evidence_ids):
            raise ValueError("duplicate material evidence")
        if self.readiness == "ready_to_use" and self.confirmation_items:
            raise ValueError("unconfirmed material cannot be ready to use")
        if self.readiness == "requires_confirmation" and not self.confirmation_items:
            raise ValueError("conditional material must name confirmation items")
        return self


class CapabilityAction(StrictModel):
    id: Label
    title: Label
    target: Text
    finding_ids: list[Label] = Field(min_length=1, max_length=20)
    steps: list[Text] = Field(min_length=1, max_length=12)
    completion: list[Text] = Field(min_length=1, max_length=12)
    review: Text
    dependencies: list[Label] = Field(max_length=2)
    materials: list[ExecutionMaterial] = Field(max_length=3)


class CapabilityChange(StrictModel):
    finding_id: Label
    previous_fingerprint: Checksum
    current_fingerprint: Checksum
    reason: Text


class PriorityCandidateInput(StrictModel):
    action_id: Label
    target: Text
    finding_ids: list[Label] = Field(min_length=1, max_length=20)
    dependencies: list[Label] = Field(max_length=2)
    material_kinds: list[Literal["title_brief", "service_brief", "profile_correction", "technical_check", "measurement_check"]] = Field(max_length=5)
    readiness: list[Literal["instructions", "requires_confirmation", "ready_to_use"]] = Field(max_length=3)


class PriorityDecision(StrictModel):
    technical_finding_ids: list[Label] | None = Field(default=None, max_length=20)
    default_visible: bool | None = None

    @model_serializer(mode="wrap")
    def preserve_old(self, handler):
        result = handler(self)
        for key in ("technical_finding_ids", "default_visible"):
            if getattr(self, key) is None: result.pop(key, None)
        return result

    input: PriorityCandidateInput
    prerequisite: Literal["access_indexing", "measurement", "none"]
    business_match: Literal["confirmed_target", "confirmed_objective", "not_matched", "unknown"]
    evidence_support: Literal["supported", "needs_verification", "conflicting"]
    execution: Literal["confirmation_required", "instructions_only", "ready_to_use"]
    severity: Literal["low", "medium", "high", "critical"]
    confidence: Literal["low", "medium", "high"]
    impact_paths: list[Text] = Field(min_length=1, max_length=20)
    comparison_scopes: list[Text] = Field(min_length=1, max_length=20)
    reason_codes: list[Label] = Field(min_length=1, max_length=12)
    explanation: Text
    selected_order: int | None = Field(ge=1, le=3)


class PrioritizationTrace(StrictModel):
    candidate_order: list[Label] | None = Field(default=None, max_length=1000)

    @model_serializer(mode="wrap")
    def preserve_old(self, handler):
        result = handler(self)
        if self.candidate_order is None: result.pop("candidate_order", None)
        return result

    rules_version: Literal["v22_business_priority_v1", "v22_business_priority_v2", "v22_business_priority_v3"]
    input_checksum: Checksum
    business_priority: Label | None
    target_pages: list[Text] = Field(max_length=20)
    action_order: list[Label] = Field(max_length=3)
    candidates: list[PriorityDecision] = Field(max_length=1000)
    limitations: list[Text] = Field(min_length=1, max_length=5)


    @model_validator(mode="after")
    def versioned_candidate_metadata(self):
        v3 = self.rules_version == "v22_business_priority_v3"
        if v3:
            if self.candidate_order is None or any(e.technical_finding_ids is None or e.default_visible is None for e in self.candidates):
                raise ValueError("v3 requires complete candidate metadata")
        elif "candidate_order" in self.model_fields_set or any({"technical_finding_ids", "default_visible"} & e.model_fields_set for e in self.candidates):
            raise ValueError("new candidate metadata requires v3")
        return self


class ContactCheck(StrictModel):
    result: Literal["match", "partial_match", "mismatch", "none"]
    field: Literal["phone", "address", "business_name", "service_area", "opening_hours"]
    status: Literal["confirmed", "not_detected", "not_checked", "not_assessed"]
    basis: Literal["structured", "text_pattern", "rendered"]
    compared_components: list[Label] = Field(max_length=20)
    omitted_components: list[Label] = Field(max_length=20)
    evidence_ids: list[Label] = Field(max_length=500)
    not_checked_reason: Literal[
        "source_missing", "source_ineligible", "identity_unresolved", "site_content_not_checked",
        "comparison_time_gap", "comparator_unsupported", "operating_model_unresolved",
        "operating_location_unresolved", "public_profile_field_not_readable", "field_not_observed",
        "hours_not_comparable", "conflicting_hours_sources",
    ] | None = None

    @model_serializer(mode="wrap")
    def omit_absent_reason(self, handler):
        result = handler(self)
        if self.not_checked_reason is None:
            result.pop("not_checked_reason", None)
        return result

    @model_validator(mode="after")
    def unique_references(self):
        for items in (self.compared_components, self.omitted_components, self.evidence_ids):
            if len(items) != len(set(items)):
                raise ValueError("duplicate contact check component or reference")
        if "not_checked_reason" in self.model_fields_set and (self.status != "not_checked" or self.not_checked_reason is None):
            raise ValueError("contact reason requires an unchecked field")
        return self


def inheritance_schema(schema):
    for block in schema["allOf"][:6]:
        version = block["if"]["properties"]["schema_version"]
        base_versions = version.get("enum", [version.get("const")])
        allowed = [ruleset for ruleset, (_, report) in BASE_VERSIONS.items() if report in base_versions]
        block["if"] = {"anyOf": [block["if"], {"properties": {
            "schema_version": {"enum": [INHERITED_REPORT, REVIEWS_REPORT]},
            "input_manifest": {"type": "object", "required": ["identity_inheritance"], "properties": {
                "identity_inheritance": {"type": "object", "properties": {"base_ruleset": {"enum": allowed}}},
            }},
        }}, {"properties": {
            "schema_version": {"enum": [CUSTOMER_REPORT, NARRATIVE_REPORT, INDUSTRY_REPORT]},
            "input_manifest": {"type": "object", "required": ["customer_report_base_ruleset"], "properties": {
                "customer_report_base_ruleset": {"enum": allowed},
            }},
        }}]}
    delivery_blocks = schema["allOf"][-2:]
    for report, ruleset, manifest in (
        (INHERITED_REPORT, INHERITED_RULESET, INHERITED_MANIFEST),
        (REVIEWS_REPORT, REVIEWS_RULESET, REVIEWS_MANIFEST),
    ):
        schema["allOf"].append({"if": {"properties": {"schema_version": {"const": report}}},
            "then": {"properties": {"input_manifest": {"type": "object", "required": ["identity_inheritance"],
                "properties": {"identity_inheritance": {"type": "object"},
                               "ruleset_version": {"const": ruleset},
                               "schema_version": {"const": manifest}}}}}})
        for block in delivery_blocks:
            block["if"]["properties"]["schema_version"]["enum"].append(report)
        schema["if"]["properties"]["schema_version"]["enum"].append(report)
        schema["then"]["if"]["properties"]["input_manifest"]["properties"]["ruleset_version"]["enum"].append(ruleset)
    for ruleset, (manifest, report) in CUSTOMER_VERSIONS.items():
        for block in delivery_blocks:
            block["if"]["properties"]["schema_version"]["enum"].append(report)
        schema["if"]["properties"]["schema_version"]["enum"].append(report)
        schema["then"]["if"]["properties"]["input_manifest"]["properties"]["ruleset_version"]["enum"].append(ruleset)
        schema["allOf"].append({"if": {"properties": {"schema_version": {"const": report}}},
            "then": {"properties": {"input_manifest": {"type": "object", "required": ["customer_report_base_ruleset"],
                "properties": {"customer_report_base_ruleset": {"type": "string"},
                               "ruleset_version": {"const": ruleset}, "schema_version": {"const": manifest}}}}}})
    schema["allOf"].append({"if": {"properties": {"schema_version": {"enum": [NARRATIVE_REPORT, INDUSTRY_REPORT]}}},
        "then": {"required": ["customer_narrative"], "properties": {"customer_narrative": {"type": "object"}}},
        "else": {"not": {"required": ["customer_narrative"]}}})
    return schema


class CapabilityReport(StrictModel):
    model_config = ConfigDict(json_schema_extra=inheritance_schema({
        "allOf": [
            {"if": {"properties": {"schema_version": {"enum": ["2.2.13", "2.2.15"]}}},
             "then": {"required": ["local_entity_coverage"], "properties": {"local_entity_coverage": {"type": "object"}}},
             "else": {"not": {"required": ["local_entity_coverage"]}}},
            {"if": {"properties": {"schema_version": {"const": "2.2.15"}}},
             "then": {"required": ["action_advice"], "properties": {"action_advice": {"type": "array"}}},
             "else": {"not": {"required": ["action_advice"]}}},
            {"if":{"properties":{"schema_version":{"enum":["2.2.12", "2.2.13", "2.2.15"]}}},"then":{"required":["possible_reasons"],"properties":{"possible_reasons":{"type":"object"}}},"else":{"not":{"required":["possible_reasons"]}}}, {"if":{"properties":{"schema_version":{"enum":["2.2.11", "2.2.12", "2.2.13", "2.2.15"]}}},"then":{"required":["landing_page_comparison"],"properties":{"landing_page_comparison":{"type":"object"}}},"else":{"not":{"required":["landing_page_comparison"]}}}, {"if": {"properties": {"schema_version": {"enum": ["2.2.10", "2.2.11", "2.2.12", "2.2.13", "2.2.15"]}}}, "then": {"required": ["gbp_comparison"], "properties": {"gbp_comparison": {"type": "object"}}}, "else": {"not": {"required": ["gbp_comparison"]}}}, {"if": {"properties": {"schema_version": {"enum": ["2.2.9", "2.2.10", "2.2.11", "2.2.12", "2.2.13", "2.2.15"]}}},
            "then": {"required": ["keyword_visibility"], "properties": {"keyword_visibility": {"type": "object"}}},
            "else": {"not": {"required": ["keyword_visibility"]}}}] + [
            {"if": {"properties": {"schema_version": {"const": version}}},
             "then": {"properties": {"input_manifest": {"type": "object", "properties": {"ruleset_version": {"const": rules}}}}}}
            for version, rules in (("2.2.6", "v22_capability_public_v11"), ("2.2.7", "v22_capability_public_v12"), ("2.2.8", "v22_capability_public_v13"), ("2.2.9", "v22_capability_public_v14"), ("2.2.10", "v22_capability_public_v15"), ("2.2.11", "v22_capability_public_v16"), ("2.2.12", "v22_capability_public_v17"), ("2.2.13", "v22_capability_public_v18"), ("2.2.15", "v22_capability_public_v20"))
        ] + [{"if": {"properties": {"schema_version": {"enum": ["2.2.7", "2.2.8", "2.2.9", "2.2.10", "2.2.11", "2.2.12", "2.2.13", "2.2.15"]}}},
              "then": {"required": ["action_candidates"], "properties": {"action_candidates": {"type": "array"}}},
              "else": {"not": {"properties": {"action_candidates": {}}, "required": ["action_candidates"]}}},
             {"if": {"properties": {"schema_version": {"enum": ["2.2.6", "2.2.7", "2.2.8", "2.2.9", "2.2.10", "2.2.11", "2.2.12", "2.2.13", "2.2.15"]}}},
              "else": {"properties": {"contact_checks": {"type": "array", "maxItems": 4, "items": {"type": "object", "properties": {
                "field": {"enum": ["phone", "address", "business_name", "service_area"]}}}}}}}],
        "if": {"properties": {"schema_version": {"enum": ["2.2.5", "2.2.6", "2.2.7", "2.2.8", "2.2.9", "2.2.10", "2.2.11", "2.2.12", "2.2.13", "2.2.15"]}}, "required": ["schema_version"]},
        "then": {
            "if": {"properties": {"input_manifest": {"type": "object", "properties": {
                "ruleset_version": {"enum": ["v22_capability_public_v8", "v22_capability_public_v9", "v22_capability_public_v10", "v22_capability_public_v11", "v22_capability_public_v12", "v22_capability_public_v13", "v22_capability_public_v14", "v22_capability_public_v15", "v22_capability_public_v16", "v22_capability_public_v17", "v22_capability_public_v18", "v22_capability_public_v20"]}}, "required": ["ruleset_version"]}},
                "required": ["input_manifest"]},
            "then": {"properties": {"contact_checks": {"type": "array"}}, "required": ["contact_checks"]},
            "else": {"not": {"properties": {"contact_checks": {}}, "required": ["contact_checks"]}},
            "properties": {"findings": {"type": "array", "items": {
            "type": "object", "required": ["kind", "status", "coverage"],
            "properties": {"kind": {"enum": ["fact", "inference", "recommendation"]},
                "status": {"enum": ["confirmed", "not_detected", "not_checked", "not_assessed"]},
                "coverage": {"type": "array"}}
        }}}},
        "else": {"not": {"properties": {"contact_checks": {}}, "required": ["contact_checks"]},
            "properties": {"findings": {"type": "array", "items": {
            "type": "object", "not": {"anyOf": [{"properties": {name: {}}, "required": [name]} for name in ("kind", "status", "coverage")]}
        }}}}
    }))
    schema_version: Literal["2.2.2", "2.2.4", "2.2.5", "2.2.6", "2.2.7", "2.2.8", "2.2.9", "2.2.10", "2.2.11", "2.2.12", "2.2.13", "2.2.15", "2.2.16", "2.2.17", "2.2.18", "2.2.19", "2.2.20"]
    id: UUID
    report_type: Literal["prospect", "verified_execution"]
    version: int = Field(ge=1)
    generated_at: Timestamp
    input_manifest: AnalysisInputManifest
    title: Label
    summary: Text
    evidence: list[CapabilityEvidence] = Field(min_length=1, max_length=500)
    findings: list[CapabilityFinding] = Field(min_length=1, max_length=50)
    keyword_visibility: KeywordVisibility | None = None
    gbp_comparison: GbpComparison | None = None
    landing_page_comparison: LandingComparison | None = None
    possible_reasons: PossibleReasons | None = None
    local_entity_coverage: LocalEntityCoverage | None = None
    action_advice: list[ActionAdvice] | None = Field(default=None, max_length=1000)
    customer_narrative: CustomerNarrative | None = None
    contact_checks: list[ContactCheck] | None = Field(default=None, max_length=5)
    action_state: Literal["actions_supported", "insufficient_basis"]
    action_candidates: list[CapabilityAction] | None = Field(default=None, max_length=1000)
    actions: list[CapabilityAction] = Field(max_length=3)
    limitations: list[Text] = Field(min_length=1, max_length=40)
    changes: list[CapabilityChange] = Field(max_length=50)
    settlement_policy: Literal["one_credit_per_completed_analysis", "no_charge_public_reassessment"]
    prioritization: PrioritizationTrace | None = None

    @model_serializer(mode="wrap")
    def preserve_historical_bytes(self, handler):
        result = handler(self)
        # Adding optional metadata must not change historical report digests.
        if self.customer_narrative is None:
            result.pop("customer_narrative", None)
        if self.action_advice is None:
            result.pop("action_advice", None)
        if self.local_entity_coverage is None:
            result.pop("local_entity_coverage", None)
        if self.possible_reasons is None:
            result.pop("possible_reasons", None)
        if self.landing_page_comparison is None:
            result.pop("landing_page_comparison", None)
        if self.gbp_comparison is None:
            result.pop("gbp_comparison", None)
        if self.keyword_visibility is None:
            result.pop("keyword_visibility", None)
        if self.prioritization is None:
            result.pop("prioritization", None)
        if self.contact_checks is None:
            result.pop("contact_checks", None)
        if self.action_candidates is None:
            result.pop("action_candidates", None)
        return result

    @model_validator(mode="after")
    def validate_references(self):
        manifest = self.input_manifest
        inherits = manifest.identity_inheritance is not None
        reviews = manifest.has_customer_reviews
        customer_report = manifest.ruleset_version in CUSTOMER_VERSIONS
        if ((self.schema_version in {NARRATIVE_REPORT, INDUSTRY_REPORT}) != (self.customer_narrative is not None)
                or self.schema_version not in {NARRATIVE_REPORT, INDUSTRY_REPORT} and "customer_narrative" in self.model_fields_set):
            raise ValueError("customer narrative requires v24")
        if (customer_report != (self.schema_version in {CUSTOMER_REPORT, NARRATIVE_REPORT, INDUSTRY_REPORT})
                or customer_report and self.schema_version != CUSTOMER_VERSIONS[manifest.ruleset_version][1]):
            raise ValueError("customer report version mismatch")
        if (self.schema_version == INDUSTRY_REPORT) != bool(self.customer_narrative and self.customer_narrative.industry):
            raise ValueError("industry comparison version mismatch")
        if self.customer_narrative:
            kind = self.customer_narrative.customer_profile.match_kind
            if (manifest.branch_receipt_source or kind == "automatic") and kind not in (
                "unresolved", profile_match_kind(manifest)
            ):
                raise ValueError("customer profile receipt mismatch")
        if self.schema_version != INDUSTRY_REPORT and len(manifest.keyword_queries or []) > 5:
            raise ValueError("legacy keyword limit")
        if not customer_report and (inherits != (self.schema_version in {INHERITED_REPORT, REVIEWS_REPORT})
                or (self.schema_version == REVIEWS_REPORT) != reviews):
            raise ValueError("identity inheritance report version mismatch")
        report_schema = BASE_VERSIONS[manifest.content_ruleset][1] if inherits or customer_report else self.schema_version
        advice_version = manifest.content_ruleset == "v22_capability_public_v20"
        if advice_version != (report_schema == "2.2.15") or advice_version != (self.action_advice is not None):
            raise ValueError("action advice requires v20 / 2.2.15")
        if not advice_version and "action_advice" in self.model_fields_set:
            raise ValueError("historical report cannot carry action advice")
        local_entity = manifest.content_ruleset in {"v22_capability_public_v18", "v22_capability_public_v20"}
        coverage = self.local_entity_coverage
        if local_entity != (report_schema in {"2.2.13", "2.2.15"}) or local_entity != (coverage is not None):
            raise ValueError("local entity coverage requires v18 / 2.2.13")
        if not local_entity and "local_entity_coverage" in self.model_fields_set:
            raise ValueError("historical report cannot carry local entity coverage")
        if coverage:
            site = next((source for source in manifest.snapshots if source.source_kind == "site"), None)
            if coverage.target_city != manifest.target_market.city or any(
                not site or e.snapshot_id != site.snapshot_id or not e.path.startswith("/payload/selected_pages/")
                for e in coverage.evidence
            ):
                raise ValueError("local entity coverage source binding mismatch")
        reasons = manifest.content_ruleset in {"v22_capability_public_v17", "v22_capability_public_v18", "v22_capability_public_v20"}
        if reasons != (report_schema in {"2.2.12", "2.2.13", "2.2.15"}) or reasons != (self.possible_reasons is not None):
            raise ValueError("possible reasons requires v17 / 2.2.12")
        if not reasons and "possible_reasons" in self.model_fields_set:
            raise ValueError("historical report cannot carry possible reasons")
        if reasons and self.possible_reasons != build_possible_reasons(self.gbp_comparison, self.landing_page_comparison):
            raise ValueError("possible reasons evidence gates mismatch")
        landing = manifest.content_ruleset in {"v22_capability_public_v16", "v22_capability_public_v17", "v22_capability_public_v18", "v22_capability_public_v20"}
        if landing != (report_schema in {"2.2.11", "2.2.12", "2.2.13", "2.2.15"}) or landing != (self.landing_page_comparison is not None):
            raise ValueError("landing comparison requires v16 / 2.2.11")
        if not landing and "landing_page_comparison" in self.model_fields_set:
            raise ValueError("historical report cannot carry landing comparison")
        if landing:
            if self.landing_page_comparison.target_city != manifest.target_market.city:
                raise ValueError("landing target city binding mismatch")
            expected_sources = {s.source_kind: s for s in manifest.snapshots}
            for i, row in enumerate(self.landing_page_comparison.rows):
                source = expected_sources.get("site" if i == 0 else "competitor")
                expected_path = "/payload" if i == 0 else f"/payload/competitors/{i-1}/site_inventory"
                if row.snapshot_id != (source.snapshot_id if source else None) or row.inventory_path != expected_path:
                    raise ValueError("landing inventory source binding mismatch")
                for metric in row.metrics.values():
                    for e in metric.evidence:
                        if e.snapshot_id != row.snapshot_id or not e.path.startswith(expected_path + "/selected_pages/"):
                            raise ValueError("landing evidence source binding mismatch")
        comparison = manifest.content_ruleset in {"v22_capability_public_v15", "v22_capability_public_v16", "v22_capability_public_v17", "v22_capability_public_v18", "v22_capability_public_v20"}
        if comparison != (report_schema in {"2.2.10", "2.2.11", "2.2.12", "2.2.13", "2.2.15"}) or comparison != (self.gbp_comparison is not None):
            raise ValueError("GBP comparison requires v15 / 2.2.10")
        if not comparison and "gbp_comparison" in self.model_fields_set:
            raise ValueError("historical report cannot carry GBP comparison")
        if comparison:
            if self.gbp_comparison.schema_version != ("gbp_comparison_v2" if reviews else "gbp_comparison_v1"):
                raise ValueError("GBP comparison version mismatch")
            refs = {s.source_kind: str(s.snapshot_id) for s in manifest.snapshots}
            for index, row in enumerate(self.gbp_comparison.rows):
                for key, metric in row.metrics.items():
                    expected = (([refs["public_gbp"] + ":/payload/review_sample"] if reviews else [])
                        if index == 0 and key in ("reviews_90d", "latest_review", "visible_replies") else
                        [refs["public_gbp"] + ":/payload/record/fields/" + key] if index == 0 else
                        [refs["competitor"] + f":/payload/competitors/{index-1}/" + ("public_gbp/" + key if key in ("categories", "rating", "review_count") else "reviews")])
                    if metric.source_refs != expected:
                        raise ValueError("GBP comparison source binding mismatch")
        keyword = manifest.content_ruleset in {"v22_capability_public_v14", "v22_capability_public_v15", "v22_capability_public_v16", "v22_capability_public_v17", "v22_capability_public_v18", "v22_capability_public_v20"}
        if keyword != (report_schema in {"2.2.9", "2.2.10", "2.2.11", "2.2.12", "2.2.13", "2.2.15"}) or keyword != (self.keyword_visibility is not None):
            raise ValueError("keyword visibility requires v14 / 2.2.9")
        if not keyword and "keyword_visibility" in self.model_fields_set:
            raise ValueError("historical report cannot carry keyword visibility")
        if keyword:
            module = self.keyword_visibility
            source = next((s for s in manifest.snapshots if s.source_kind == "serp"), None)
            if [r.query for r in module.rows] != manifest.keyword_queries or (source and (module.sample.snapshot_id != source.snapshot_id or module.sample.payload_checksum != source.payload_checksum or instant(module.sample.observed_at) != instant(source.fetched_at))):
                raise ValueError("keyword source and query binding mismatch")
        v12 = manifest.content_ruleset in {"v22_capability_public_v12", "v22_capability_public_v13", "v22_capability_public_v14", "v22_capability_public_v15", "v22_capability_public_v16", "v22_capability_public_v17", "v22_capability_public_v18", "v22_capability_public_v20"}
        if (report_schema in {"2.2.7", "2.2.8", "2.2.9", "2.2.10", "2.2.11", "2.2.12", "2.2.13", "2.2.15"}) != v12 or v12 != (self.action_candidates is not None):
            raise ValueError("candidate pool requires v12")
        if not v12 and "action_candidates" in self.model_fields_set:
            raise ValueError("historical report cannot contain candidate pool")
        if (report_schema == "2.2.8") != (manifest.content_ruleset == "v22_capability_public_v13"):
            raise ValueError("identity v2 report version mismatch")
        labelled = report_schema in {"2.2.5", "2.2.6", "2.2.7", "2.2.8", "2.2.9", "2.2.10", "2.2.11", "2.2.12", "2.2.13", "2.2.15"}
        if (report_schema == "2.2.6") != (manifest.content_ruleset == "v22_capability_public_v11"):
            raise ValueError("hours require v11")
        if labelled != (manifest.content_ruleset in {"v22_capability_public_v8", "v22_capability_public_v9", "v22_capability_public_v10", "v22_capability_public_v11", "v22_capability_public_v12", "v22_capability_public_v13", "v22_capability_public_v14", "v22_capability_public_v15", "v22_capability_public_v16", "v22_capability_public_v17", "v22_capability_public_v18", "v22_capability_public_v20", "v22_capability_service_v5"}):
            raise ValueError("finding labels require a versioned ruleset")
        if any((f.kind is not None) != labelled for f in self.findings):
            raise ValueError("finding labels require the new report version")
        if not labelled and (report_schema == "2.2.4") != (manifest.content_schema == "v22_analysis_input_v2"):
            raise ValueError("report and manifest versions disagree")
        if self.id != manifest.job_id or instant(self.generated_at) < instant(manifest.evaluated_at):
            raise ValueError("report task or evaluation binding mismatch")
        if self.report_type != ("prospect" if manifest.mode == "acquisition" else "verified_execution"):
            raise ValueError("report type mismatch")
        reference = manifest.base_report_ref or manifest.previous_report
        if self.version != (1 if reference is None else reference.version + 1):
            raise ValueError("report version mismatch")
        if (self.settlement_policy == "no_charge_public_reassessment") != (manifest.execution_type == "public_reassessment"):
            raise ValueError("reassessment settlement mismatch")
        if bool(self.actions) != (self.action_state == "actions_supported"):
            raise ValueError("action result state mismatch")
        for items in (self.evidence, self.findings, self.actions):
            if len({item.id for item in items}) != len(items):
                raise ValueError("duplicate result identity")
        snapshots = {s.snapshot_id: s for s in manifest.snapshots}
        evidence = {e.id: e for e in self.evidence}
        findings = {f.id: f for f in self.findings}
        has_checks = manifest.content_ruleset in {"v22_capability_public_v8", "v22_capability_public_v9", "v22_capability_public_v10", "v22_capability_public_v11", "v22_capability_public_v12", "v22_capability_public_v13", "v22_capability_public_v14", "v22_capability_public_v15", "v22_capability_public_v16", "v22_capability_public_v17", "v22_capability_public_v18", "v22_capability_public_v20"}
        if has_checks != (self.contact_checks is not None) or (not has_checks and "contact_checks" in self.model_fields_set):
            raise ValueError("contact checks require public v8")
        checks = self.contact_checks or []
        if any(("not_checked_reason" in check.model_fields_set) != (customer_report and check.status == "not_checked")
               for check in checks):
            raise ValueError("contact reason requires customer report and unchecked status")
        if not customer_report and self.keyword_visibility and any(
                "unread_results_at_least" in position.model_fields_set
                for row in self.keyword_visibility.rows for position in (row.maps, row.local_pack, row.organic)):
            raise ValueError("record read limits require customer report")
        if manifest.content_ruleset not in {"v22_capability_public_v11", "v22_capability_public_v12", "v22_capability_public_v13", "v22_capability_public_v14", "v22_capability_public_v15", "v22_capability_public_v16", "v22_capability_public_v17", "v22_capability_public_v18", "v22_capability_public_v20"} and (len(checks)>4 or any(c.field=="opening_hours" for c in checks)):
            raise ValueError("hours require v11")
        if len({c.field for c in checks}) != len(checks):
            raise ValueError("duplicate contact check field")
        if any(not set(c.evidence_ids) <= evidence.keys() for c in checks):
            raise ValueError("contact check references unknown evidence")
        prior: set[str] = set()
        for item in self.evidence:
            snapshot = snapshots.get(item.snapshot_id)
            if snapshot is None or snapshot.source_kind != item.source_kind or item.observed_at != snapshot.fetched_at:
                raise ValueError("evidence source binding mismatch")
        for finding in self.findings:
            if len(set(finding.evidence_ids)) != len(finding.evidence_ids) or not set(finding.evidence_ids) <= evidence.keys():
                raise ValueError("finding references unknown or duplicate evidence")
            if instant(finding.observed_at) != max(instant(evidence[key].observed_at) for key in finding.evidence_ids):
                raise ValueError("finding observation time mismatch")
        for action in (self.action_candidates if v12 else self.actions):
            if not set(action.finding_ids) <= findings.keys() or len(set(action.finding_ids)) != len(action.finding_ids):
                raise ValueError("action references unknown or duplicate findings")
            if not set(action.dependencies) <= prior or len(set(action.dependencies)) != len(action.dependencies):
                raise ValueError("action dependencies must precede action")
            allowed_evidence = {key for fid in action.finding_ids for key in findings[fid].evidence_ids}
            if len({item.id for item in action.materials}) != len(action.materials):
                raise ValueError("duplicate material identity")
            if any(not set(item.evidence_ids) <= allowed_evidence for item in action.materials):
                raise ValueError("material references evidence outside its action")
            prior.add(action.id)
        if v12:
            pool = {a.id: a for a in self.action_candidates}
            if len(pool) != len(self.action_candidates) or any(pool.get(a.id) != a for a in self.actions):
                raise ValueError("selected action must equal frozen candidate")
            seen = set()
            for a in self.actions:
                if not set(a.dependencies) <= seen: raise ValueError("selected dependencies missing")
                seen.add(a.id)
        for change in self.changes:
            if manifest.previous_report is None or change.finding_id not in findings or change.previous_fingerprint == change.current_fingerprint:
                raise ValueError("invalid or unchanged history badge")
            if change.current_fingerprint != verified_request_digest(findings[change.finding_id].model_dump(mode="json")):
                raise ValueError("changed finding fingerprint mismatch")
        if len({c.finding_id for c in self.changes}) != len(self.changes):
            raise ValueError("duplicate history badge")
        if advice_version:
            from app.report_v22.action_advice import (
                COPY_KINDS, CONFIDENCE, EFFORT, approved_options, contains_phrase,
                copy_target_verified, restricted, safe_copy,
            )
            pool = self.action_candidates or []
            ranks = {action.id: number for number, action in enumerate(self.actions, 1)}
            if [advice.action_id for advice in self.action_advice] != [action.id for action in pool]:
                raise ValueError("advice must follow the frozen action pool")
            for action, advice in zip(pool, self.action_advice):
                basis = [findings[key] for key in action.finding_ids]
                eligible = [finding for finding in basis if finding.status == "confirmed" and finding.confidence != "low"]
                used = eligible or basis
                kind = action.materials[0].kind if action.materials else None
                if (advice.reference or advice.example) and (
                    not eligible or kind not in COPY_KINDS or not copy_target_verified(
                        action.target, manifest.business.site_url, {finding.rule_id for finding in eligible}
                    )
                ):
                    raise ValueError("this action cannot carry published copy")
                expected_evidence = list(dict.fromkeys(key for finding in used for key in finding.evidence_ids))[:50]
                reference = advice.reference
                expected_fix = ["Reuse the cited passage on the proposed page.", *action.steps[:11]] if reference else action.steps
                if (advice.priority != ranks.get(action.id) or advice.where != action.target
                        or advice.verification != action.completion or advice.fix != expected_fix
                        or advice.problem != list(dict.fromkeys(f.observed_fact for f in used))
                        or advice.why_important != list(dict.fromkeys(f.impact_path for f in used))
                        or advice.confidence != min((f.confidence for f in used), key=CONFIDENCE.__getitem__)
                        or advice.effort != EFFORT.get(kind, "not_assessed")
                        or advice.evidence_ids != expected_evidence):
                    raise ValueError("advice substance must match the frozen action and findings")
                if reference:
                    from urllib.parse import urlsplit
                    source_url = urlsplit(reference.url)
                    target_url = urlsplit(action.target)
                    city = manifest.target_market.city
                    if (source_url.username is not None or source_url.password is not None
                        or (source_url.hostname or "").removeprefix("www.") != (target_url.hostname or "").removeprefix("www.")
                        or source_url.path.rstrip("/") == target_url.path.rstrip("/")
                        or not city or not contains_phrase(reference.text, city)
                        or not contains_phrase(reference.text, manifest.business.primary_service)
                        or not any(e.url == reference.url and e.location == "body" for e in coverage.evidence)
                        or not any(
                            entry.url == reference.url and entry.path == reference.path and entry.quote == reference.text
                            and entry.snapshot_id == reference.snapshot_id and entry.location == "body"
                            for metric in self.landing_page_comparison.rows[0].metrics.values() for entry in metric.evidence
                        )
                    ):
                        raise ValueError("advice reference must be bound to customer page evidence")
                if advice.example and not any(
                    option.template == advice.example.template and option.text == advice.example.text
                    for option in approved_options(manifest.business.primary_service)
                ):
                    raise ValueError("unbound action example")
                copy = reference or advice.example
                if copy and (not safe_copy(copy.text) or restricted(copy.text)):
                    raise ValueError("advice includes unpublishable copy")
        priority_rules = {"v22_capability_public_v2", "v22_capability_service_v2", "v22_capability_public_v3", "v22_capability_service_v3", "v22_capability_public_v4", "v22_capability_service_v4", "v22_capability_public_v5", "v22_capability_public_v6", "v22_capability_public_v7", "v22_capability_public_v8", "v22_capability_public_v9", "v22_capability_public_v10", "v22_capability_public_v11", "v22_capability_public_v12", "v22_capability_public_v13", "v22_capability_public_v14", "v22_capability_public_v15", "v22_capability_public_v16", "v22_capability_public_v17", "v22_capability_public_v18", "v22_capability_public_v20", "v22_capability_service_v5"}
        if self.prioritization is None and "prioritization" in self.model_fields_set:
            raise ValueError("absent historical priority must not be serialized as null")
        if (manifest.content_ruleset in priority_rules) != (self.prioritization is not None):
            raise ValueError("priority trace ruleset mismatch")
        if self.prioritization is not None:
            from app.report_v22.capability_priority import candidate_input, prioritize
            trace = self.prioritization.model_dump(mode="json")
            expected_version = "v22_business_priority_v3" if v12 else "v22_business_priority_v2" if manifest.content_ruleset.endswith(("_v3", "_v4", "_v5", "_v6", "_v7", "_v8", "_v9", "_v10", "_v11")) else "v22_business_priority_v1"
            if trace["rules_version"] != expected_version:
                raise ValueError("priority version mismatch")
            replay = prioritize([entry["input"] for entry in trace["candidates"]],
                [f.model_dump(mode="json") for f in self.findings], manifest.business.model_dump(mode="json"), manifest.input_checksum,
                rules_version=expected_version)
            if trace != replay or trace["action_order"] != [a.id for a in self.actions]:
                raise ValueError("priority trace does not reproduce report order")
            inputs = {e["input"]["action_id"]: e["input"] for e in trace["candidates"]}
            if any(inputs.get(a.id) != candidate_input(a.model_dump(mode="json")) for a in (self.action_candidates if v12 else self.actions)):
                raise ValueError("priority inputs do not match delivered action")
            if v12 and trace.get("candidate_order") != [a.id for a in self.action_candidates]:
                raise ValueError("candidate pool order or completeness mismatch")
        return self

    def validate_previous_report(self, previous: "CapabilityReport"):
        reference = self.input_manifest.previous_report
        if (reference is None or reference.report_id != previous.id
                or reference.case_id != previous.input_manifest.case_id
                or self.input_manifest.user_id != previous.input_manifest.user_id
                or reference.report_type != previous.report_type or reference.version != previous.version
                or reference.payload_checksum != verified_request_digest(previous.model_dump(mode="json"))):
            raise ValueError("historical report binding mismatch")
        prior = {f.id: verified_request_digest(f.model_dump(mode="json")) for f in previous.findings}
        if any(prior.get(c.finding_id) != c.previous_fingerprint for c in self.changes):
            raise ValueError("historical finding fingerprint mismatch")
        return self


class EditableAction(StrictModel):
    id: Label
    title: Label
    target: Text
    steps: list[Text] = Field(min_length=1, max_length=12)
    completion: list[Text] = Field(min_length=1, max_length=12)
    review: Text
    materials: list[ExecutionMaterial] = Field(max_length=3)


class TechnicalOmissionConfirmation(StrictModel):
    @field_validator("confirmed", mode="before")
    @classmethod
    def explicit_boolean_confirmation(cls, value):
        if value is not True:
            raise ValueError("confirmation must be explicit true")
        return value

    confirmed: Literal[True]
    omitted_action_ids: list[Label] = Field(min_length=1, max_length=1000)
    selected_action_ids: list[Label] = Field(max_length=3)
    client_action_ids: list[Label] = Field(max_length=3)


class DeliveryRevision(StrictModel):
    model_config = ConfigDict(json_schema_extra={
        "allOf": [
            {"if": {"properties": {"schema_version": {"enum": ["v22_delivery_revision_v2", "v22_delivery_revision_v3"]}}},
             "then": {"required": ["client_action_ids"], "properties": {"client_action_ids": {"type": "array"}}},
             "else": {"not": {"properties": {"client_action_ids": {}}, "required": ["client_action_ids"]}}},
            {"if": {"properties": {"schema_version": {"const": "v22_delivery_revision_v3"}}},
             "else": {"not": {"properties": {"technical_omission_confirmation": {}}, "required": ["technical_omission_confirmation"]}}}
        ]
    })
    schema_version: Literal["v22_delivery_revision_v1", "v22_delivery_revision_v2", "v22_delivery_revision_v3"]
    client_action_ids: list[Label] | None = Field(default=None, max_length=3)
    technical_omission_confirmation: TechnicalOmissionConfirmation | None = None

    @model_serializer(mode="wrap")
    def preserve_v1(self, handler):
        result = handler(self)
        for key in ("client_action_ids", "technical_omission_confirmation"):
            if getattr(self, key) is None: result.pop(key, None)
        return result

    @model_validator(mode="after")
    def visibility_version(self):
        if self.schema_version in {"v22_delivery_revision_v2", "v22_delivery_revision_v3"}:
            ids = self.client_action_ids
            if ids is None or len(set(ids)) != len(ids) or not set(ids) <= {a.id for a in self.actions}:
                raise ValueError("client action selection must reference unique delivery actions")
        elif "client_action_ids" in self.model_fields_set:
            raise ValueError("client action selection requires revision v2")
        if self.schema_version != "v22_delivery_revision_v3" and "technical_omission_confirmation" in self.model_fields_set:
            raise ValueError("technical confirmation requires v3")
        if "technical_omission_confirmation" in self.model_fields_set and self.technical_omission_confirmation is None:
            raise ValueError("absent confirmation must not be null")
        return self
    report_id: UUID
    user_id: UUID
    case_id: UUID
    expected_revision: int = Field(ge=0)
    source_checksum: Checksum
    status: Literal["draft", "approved"]
    title: Label
    summary: Text
    client_note: Text | None
    actions: list[EditableAction] = Field(max_length=3)

    def validate_report(self, report: CapabilityReport):
        report = CapabilityReport.model_validate(report)
        manifest = report.input_manifest
        v3 = self.schema_version == "v22_delivery_revision_v3"
        if v3 != (report.schema_version in {"2.2.7", "2.2.8", "2.2.9", "2.2.10", "2.2.11", "2.2.12", "2.2.13", "2.2.15", INHERITED_REPORT, REVIEWS_REPORT, CUSTOMER_REPORT, NARRATIVE_REPORT, INDUSTRY_REPORT}):
            raise ValueError("v12 report requires revision v3")
        if self.schema_version == "v22_delivery_revision_v2" and report.schema_version not in {"2.2.5", "2.2.6"}:
            raise ValueError("visibility edits require labelled findings")
        if (self.report_id != report.id or self.user_id != manifest.user_id or self.case_id != manifest.case_id
                or self.source_checksum != verified_request_digest(report.model_dump(mode="json"))):
            raise ValueError("delivery source binding mismatch")
        ids = [a.id for a in self.actions]
        if len(set(ids)) != len(ids) or len(ids) != len(report.actions) or (not v3 and set(ids) != {a.id for a in report.actions}):
            raise ValueError("delivery must preserve system action identities")
        originals = {a.id: a for a in (report.action_candidates if v3 else report.actions)}
        if not set(ids) <= originals.keys(): raise ValueError("unknown frozen candidate")
        if v3:
            from app.report_v22.candidate_delivery import validate_selection
            validate_selection(report, ids, self.client_action_ids,
                self.technical_omission_confirmation.model_dump(mode="json") if self.technical_omission_confirmation else None)
        if report.prioritization and report.prioritization.rules_version == "v22_business_priority_v2":
            from app.report_v22.capability_priority import valid_delivery_order
            if not valid_delivery_order(ids, report.prioritization.model_dump(mode="json")):
                raise ValueError("delivery order violates prerequisites")
        for action in self.actions:
            source = {item.id: item for item in originals[action.id].materials}
            if len({item.id for item in action.materials}) != len(action.materials) or {item.id for item in action.materials} != source.keys():
                raise ValueError("delivery must preserve material identities")
            for item in action.materials:
                if item.model_dump(exclude={"title", "body"}) != source[item.id].model_dump(exclude={"title", "body"}):
                    raise ValueError("material evidence and confirmation state are immutable")
        return self


from app.report_v22.business_identity_v2 import BusinessIdentityV2


class CapabilityContracts(StrictModel):
    business_identity_v2: BusinessIdentityV2
    report: CapabilityReport
    delivery_revision: DeliveryRevision
