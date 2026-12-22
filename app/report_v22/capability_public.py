"""Frozen public snapshots -> specific 2.2.2 findings and execution materials.

No network, model calls, clock reads, payment or persistence. The caller must
freeze the manifest through the authorized repository first. Does not enable a
new intake path or replace the legacy worker before atomic settlement is ready.
"""
from __future__ import annotations

from app.jobs_v22.digest import canonical_json_bytes, request_digest, verified_request_digest
from app.report_v22.action_advice import RULESET as ACTION_ADVICE_RULESET, build_action_advice
from app.report_v22.action_models import PublicActionPlanInput
from app.report_v22.actions import select_public_action_skeletons
from app.report_v22.customer_review_sample import RULESET as REVIEWS_RULESET, REPORT_SCHEMA as REVIEWS_REPORT
from app.report_v22.customer_report_version import CUSTOMER_VERSIONS, INDUSTRY_RULESET, NARRATIVE_RULESET, RULESET as CUSTOMER_REPORT_RULESET
from app.report_v22.capability import AnalysisInputManifest, CapabilityReport, instant
from app.report_v22.findings import build_public_findings
from app.report_v22.findings_models import PublicFindingsInput
from app.report_v22.models import same_target_market_identity
from app.report_v22.capability_finding_status import PUBLIC_RULESET as LABELLED_RULESET, LABELLED_RULESETS, PUBLIC_LABELLED_RULESETS, RESOURCE_RULESETS, SAMPLING_RULESET, HOURS_RULESET, IDENTITY_RULESET, KEYWORD_RULESET, GBP_COMPARISON_RULESET, LANDING_RULESET, REASONS_RULESET, LOCAL_ENTITY_RULESET, annotate_findings
from app.report_v22.public_rule_catalog import AHEAD, ASSET, DOMAIN, OBSERVED, HOURS, GBP_RULES, HTTP, NOINDEX, TITLE
from app.report_v22.public_presentation import POSITION_RULESETS, NEUTRAL_ZERO_ACTION_SUMMARY, finish_presentation

LEGACY_RULESET = "v22_capability_public_v1"
PRIORITY_RULESET = "v22_capability_public_v2"
BUSINESS_RULESET = "v22_capability_public_v3"
REVIEWED_RULESET = "v22_capability_public_v4"
TITLE_RULESET = "v22_capability_public_v5"
RULESET = "v22_capability_public_v6"
RENDERED_RULESET = "v22_capability_public_v7"
_ORDER = {"low": 0, "medium": 1, "high": 2, "critical": 3}
_BOUNDARY = "Saved public observations do not establish lost enquiries, a ranking cause or the effect of future work."
_COPY = {
    OBSERVED: ("This records a position in the saved sample only.", "No cause or business effect is established by this observation."),
    HOURS: ("The published hours on the two channels differ. Please check both channels.", "These public statements do not establish actual operating hours."),
    HTTP: ("Check the saved response before changing the page.", "An unintended HTTP error can prevent a visitor reaching the intended page."),
    NOINDEX: ("Confirm indexing intent before changing the directive.", "An unintended noindex directive can conflict with the intended search availability; actual indexing is not established here."),
    TITLE: ("Review whether each page needs a more distinct, accurate title.", "Distinct titles can clarify which page represents each offer; repeated titles do not prove duplicate body content."),
    DOMAIN: ("Repeat the same search context before drawing a wider visibility conclusion.", "An unobserved domain in this saved sample is a question to investigate, not a ranking cause."),
    AHEAD: ("Review the comparable saved positions, not a site-wide ranking claim.", "The sampled position difference may inform further checks; it does not explain why the difference exists."),
    ASSET: ("Validate the offering and intended page before deciding whether to build anything.", "A sampled page-type difference can prompt a coverage discussion, but does not justify copying a competitor."),
    **{rule: ("Confirm the authoritative business detail before correcting either channel.", "If a contact or location detail is wrong, visitors may have difficulty contacting the intended branch; a valid branch or tracking difference needs no correction.") for rule in GBP_RULES},
}
_MATERIAL = {
    "restore_site_access_indexing": ("technical_check", "Response and indexing check", "instructions",
        "Inspect the recorded response and explicit indexing directive at each target. Confirm the intended policy, correct only an unintended condition and capture a new response. Preserve intentional redirects and exclusions.", []),
    "differentiate_page_titles": ("title_brief", "Page-title editing brief", "requires_confirmation",
        "Prepare a distinct title for each target using its confirmed page purpose. Keep the actual offer accurate; do not add an unverified location, opening hour, service promise or keyword claim. Publish only after the purpose and wording are approved.",
        ["Confirm the distinct purpose and approved offering of each target page."]),
    "close_page_type_gap": ("service_brief", "Service-page decision brief", "requires_confirmation",
        "Check whether an existing page already serves this need. If the offering and need for a distinct page are confirmed, outline its service scope, process, approved proof and contact route. Otherwise record a no-build decision; competitor page counts alone do not justify a new page.",
        ["Confirm the offering and intended page.", "Obtain approved service details and supporting proof before drafting publishable copy."]),
    "align_public_gbp": ("profile_correction", "Public-detail correction brief", "requires_confirmation",
        "Compare the recorded website and public-profile fields for the same business and branch. Confirm the authoritative value and any branch or call-tracking setup. Correct only the confirmed inaccurate channel, then recheck both channels.",
        ["Confirm authoritative business details, branch and tracking configuration."]),
    "review_market_visibility": ("technical_check", "Comparable search recheck", "instructions",
        "Repeat the recorded query, location, language, device and result type. Record the client and confirmed competitor observations together. Use separate page or profile evidence before recommending a causal fix; do not promise a position change.", []),
}


class CapabilityPublicError(ValueError):
    """Safe boundary error; never echo customer text or source payloads."""

    def __init__(self):
        super().__init__("CAPABILITY_PUBLIC_INPUT_OR_RESULT_INVALID")


def _kind(source):
    if source.kind in {"public_gbp", "rendered"}:
        return source.kind
    return source.binding.source_type

def _bound_public_sources(manifest, value):
    # JSON round-trip revalidates model_copy mutations in nested legacy models.
    request = PublicFindingsInput.model_validate_json(canonical_json_bytes(value))
    context = request.evidence_input.context
    from app.report_v22.business_identity_v2 import BusinessIdentityV2
    v2 = isinstance(request.business_identity, BusinessIdentityV2)
    if v2 != (manifest.content_ruleset in {IDENTITY_RULESET, KEYWORD_RULESET, GBP_COMPARISON_RULESET, LANDING_RULESET, REASONS_RULESET, LOCAL_ENTITY_RULESET, ACTION_ADVICE_RULESET}):
        raise CapabilityPublicError()
    if v2 and (manifest.identity_checksum != request_digest(request.business_identity)
            or not same_target_market_identity(manifest.target_market, context.target_market)):
        raise CapabilityPublicError()
    if v2:
        reference = context.customer_public_gbp
        branch_keys = {key.value for key in reference.entity_keys} if reference else set()
        if request.business_identity.selected_branch_ref is not None and request.business_identity.selected_branch_ref not in branch_keys:
            raise CapabilityPublicError()
        from app.report_v22.operating_model import inspect_operating_model
        from app.report_v22.identity_input import source_set_checksum
        auto, _ = inspect_operating_model(request)
        confirmation = request.business_identity.operating_model.confirmation_ref
        visit = request.business_identity.operating_location.confirmation_ref
        inherited = manifest.identity_inheritance
        review_reassessment = (manifest.has_customer_reviews or manifest.ruleset_version in CUSTOMER_VERSIONS
                               ) and manifest.execution_type == "public_reassessment"
        if review_reassessment:
            if (confirmation and (confirmation.confirmed_at != manifest.evaluated_at
                    or confirmation.confirmed_by != str(manifest.user_id)
                    or not confirmation.source_ref.startswith("identity-review:"))
                    or visit and bool(visit.source_identity_version_id) == bool(confirmation)):
                raise CapabilityPublicError()
        elif inherited:
            if ((inherited.operating_model == "retained") != bool(confirmation)
                    or (inherited.visits == "retained") != bool(visit)
                    or inherited.branch == "needs_confirmation" and (confirmation or visit)
                    or confirmation and confirmation.confirmed_at != inherited.confirmed_at
                    or visit and (visit.source_identity_version_id != inherited.source_identity_version_id
                                  or visit.confirmed_at != inherited.confirmed_at)):
                raise CapabilityPublicError()
        elif visit and visit.source_identity_version_id:
            raise CapabilityPublicError()
        expected = auto.model_copy(update={"value": confirmation.value, "state": "resolved", "source": "explicit_confirmation", "confirmation_ref": confirmation}) if confirmation else auto
        if expected != request.business_identity.operating_model or (confirmation and confirmation.evidence_checksum != source_set_checksum(request)):
            raise CapabilityPublicError()
    if manifest.has_customer_reviews:
        gbp = next(source.payload for source in request.evidence_input.sources if source.kind == "public_gbp")
        if (gbp.review_sample.branch_ref != request.business_identity.selected_branch_ref
                or gbp.review_sample.sampled_at and gbp.review_sample.sampled_at < instant(manifest.identity_inheritance.confirmed_at)):
            raise CapabilityPublicError()
    if manifest.content_ruleset in {KEYWORD_RULESET, GBP_COMPARISON_RULESET, LANDING_RULESET, REASONS_RULESET, LOCAL_ENTITY_RULESET, ACTION_ADVICE_RULESET} and manifest.keyword_queries != context.queries:
        raise CapabilityPublicError()
    refs = {s.source_kind: s for s in manifest.snapshots if s.source_kind in {"site", "serp", "competitor", "public_gbp", "rendered"}}
    sources = request.evidence_input.sources
    if manifest.content_ruleset not in {HOURS_RULESET, LABELLED_RULESET, IDENTITY_RULESET, KEYWORD_RULESET, GBP_COMPARISON_RULESET, LANDING_RULESET, REASONS_RULESET, LOCAL_ENTITY_RULESET, ACTION_ADVICE_RULESET} and any(s.kind == "site" and s.payload.schema_version == "site_inventory_snapshot_v3" for s in sources):
        raise ValueError("v11 inventory requires v11 rules")
    if manifest.content_ruleset not in RESOURCE_RULESETS and any(s.kind == "site" and s.payload.schema_version == "site_inventory_snapshot_v2" for s in sources):
        raise CapabilityPublicError()
    if (context.case_id != manifest.case_id or context.report_type != "prospect"
            or str(context.site_url) != manifest.business.site_url
            or context.primary_service != manifest.business.primary_service
            or context.target_market.display_name != manifest.business.target_market
            or context.evaluated_at != instant(manifest.evidence_as_of or manifest.evaluated_at)
            or set(_kind(s) for s in sources) != set(refs) or len(sources) != len(refs)
            or sorted(str(c.website_url) for c in context.competitors) != sorted(manifest.business.competitor_sites)):
        raise CapabilityPublicError()
    for source in sources:
        ref, binding = refs[_kind(source)], source.binding
        if source.kind == "rendered":
            from app.collectors.site_inventory_urls import SiteScope, canonicalize_site_resource_url
            scope = SiteScope.from_root(manifest.business.site_url)
            allowed = []
            for raw in [manifest.business.site_url, *manifest.business.target_pages]:
                url = canonicalize_site_resource_url(raw, scope=scope)
                if url and url not in allowed:
                    allowed.append(url)
                if len(allowed) == 2:
                    break
            if any(str(p.url) not in allowed for p in source.payload.pages):
                raise CapabilityPublicError()
        if (binding.snapshot_id != ref.snapshot_id or binding.case_id != manifest.case_id
                or binding.schema_version != ref.schema_version
                or binding.payload_checksum != ref.payload_checksum
                or request_digest(source.payload) != ref.payload_checksum
                or binding.fetched_at != instant(ref.fetched_at)
                or binding.expires_at != instant(ref.expires_at)
                or binding.health_status != ref.health or binding.identity_match_status != ref.identity_match):
            raise CapabilityPublicError()
    return request


def _target(evaluation, fallback):
    target = evaluation.target
    if target.urls:
        return "\n".join(map(str, target.urls))
    if target.query:
        return f"{target.query} · {target.result_type} · {target.latitude},{target.longitude} · {target.language} · {target.device}"
    if target.page_type:
        return f"{fallback} · sampled {target.page_type} pages"
    return fallback


def _public_report_content(manifest: AnalysisInputManifest, value: PublicFindingsInput) -> dict:
    """Public rule contribution for a fully bound acquisition or service request.

    Callers validate mode, full generation-input checksum and historical binding.
    This contribution must pass final contract validation before any delivery.
    """
    try:
        manifest = AnalysisInputManifest.model_validate_json(canonical_json_bytes(manifest))
        request = _bound_public_sources(manifest, value)
        customer_report = manifest.ruleset_version in CUSTOMER_VERSIONS
        labelled = manifest.content_ruleset in LABELLED_RULESETS
        reviewed = labelled or manifest.content_ruleset in {RENDERED_RULESET, RULESET, TITLE_RULESET, REVIEWED_RULESET, "v22_capability_service_v4"}
        resource_limits = manifest.content_ruleset in RESOURCE_RULESETS
        sampling_quality = manifest.content_ruleset in {SAMPLING_RULESET, HOURS_RULESET, LABELLED_RULESET, IDENTITY_RULESET, KEYWORD_RULESET, GBP_COMPARISON_RULESET, LANDING_RULESET, REASONS_RULESET, LOCAL_ENTITY_RULESET, ACTION_ADVICE_RULESET}
        opening_hours = manifest.content_ruleset in {HOURS_RULESET, LABELLED_RULESET, IDENTITY_RULESET, KEYWORD_RULESET, GBP_COMPARISON_RULESET, LANDING_RULESET, REASONS_RULESET, LOCAL_ENTITY_RULESET, ACTION_ADVICE_RULESET}
        positions = manifest.content_ruleset in POSITION_RULESETS
        result = (build_public_findings(request, text_patterns=True, reviewed_evidence=True,
                    rendered_pages=manifest.content_schema in {"v22_analysis_input_v2", "v22_analysis_input_v3", "v22_analysis_input_v4", "v22_analysis_input_v5", "v22_analysis_input_v6", "v22_analysis_input_v7", "v22_analysis_input_v8", "v22_analysis_input_v10"}, resource_limits=True,
                    **({"sampling_quality": True} if sampling_quality else {}),
                    **({"opening_hours": True} if opening_hours else {}),
                    **({"observed_positions": True} if positions else {}),
                    **({"deduplicate_filters": True} if manifest.branch_receipt_source else {}),
                    **({"industry_report": True} if manifest.ruleset_version == INDUSTRY_RULESET else {}),
                    **({"ruleset_version": CUSTOMER_REPORT_RULESET} if customer_report
                       else {"ruleset_version": manifest.content_ruleset} if manifest.content_ruleset in {LOCAL_ENTITY_RULESET, ACTION_ADVICE_RULESET} else {}),
                    **({"identity_v2": True} if manifest.content_ruleset in {IDENTITY_RULESET, KEYWORD_RULESET, GBP_COMPARISON_RULESET, LANDING_RULESET, REASONS_RULESET, LOCAL_ENTITY_RULESET, ACTION_ADVICE_RULESET} else {}))
                  if resource_limits else build_public_findings(request, text_patterns=True, reviewed_evidence=True, rendered_pages=True)
                  if manifest.content_ruleset == RENDERED_RULESET or (labelled and manifest.content_schema in {"v22_analysis_input_v2", "v22_analysis_input_v3", "v22_analysis_input_v4", "v22_analysis_input_v5", "v22_analysis_input_v6", "v22_analysis_input_v7", "v22_analysis_input_v8", "v22_analysis_input_v10"})
                  else build_public_findings(request, text_patterns=True, reviewed_evidence=reviewed)
                  if manifest.content_ruleset == RULESET or (labelled and manifest.mode == "acquisition")
                  else build_public_findings(request, reviewed_evidence=reviewed))
        overflow_notes = []
        skeletons = select_public_action_skeletons(PublicActionPlanInput(
            findings_result=result, planning_date=instant(manifest.evidence_as_of or manifest.evaluated_at).date()),
            overflow_notes=overflow_notes if manifest.ruleset_version == INDUSTRY_RULESET else None,
            candidate_only=resource_limits, all_candidates=labelled or manifest.content_ruleset in {RENDERED_RULESET, RULESET, TITLE_RULESET, REVIEWED_RULESET, BUSINESS_RULESET, PRIORITY_RULESET, "v22_capability_service_v2", "v22_capability_service_v3", "v22_capability_service_v4"})
        refs = {s.snapshot_id: s for s in manifest.snapshots}
        original = {e.evidence_id: e for e in result.evidence_result.evidence_index}
        traces = {e.evidence_id: e for e in result.evidence_result.source_traces}
        evaluations = {e.finding_id: e for e in result.rule_evaluations if e.finding_id}
        findings = []
        used = set()
        for finding in sorted(result.findings, key=lambda f: (-_ORDER[f.severity], f.finding_id)):
            ids = sorted(set(finding.evidence_ids + finding.comparator_ids))
            omitted = 0
            if resource_limits:
                from app.report_v22.resource_limits import select_evidence
                ids, omitted = select_evidence(ids, lambda key: refs[original[key].snapshot_id].source_kind)
            judgment, impact = _COPY[finding.rule_id]
            used.update(ids)
            findings.append(dict(id=finding.finding_id, rule_id=finding.rule_id, rule_version=finding.rule_version,
                classification=finding.classification, severity=finding.severity, confidence=finding.confidence,
                target=_target(evaluations[finding.finding_id], manifest.business.site_url),
                observed_fact=finding.statement, observed_at=max((refs[original[key].snapshot_id].fetched_at for key in ids), key=instant),
                comparison_scope=manifest.business.target_market + " · saved public sample",
                judgment=judgment, interpretation="needs_verification" if finding.rule_id in {ASSET, *GBP_RULES} else "supported",
                impact_path=impact, evidence_ids=ids, limitations=[*finding.missing_data, *([f"Another {omitted} similar evidence items are not listed."] if omitted else [])]))
        if not findings:
            # A clean/insufficient sample is not proof that SEO is healthy.
            sample = sorted((e for e in original.values() if e.source_type == "site" and e.health_status == "healthy"), key=lambda e: e.evidence_id)[:3]
            if not sample:
                raise CapabilityPublicError()
            used.update(e.evidence_id for e in sample)
            findings.append(dict(id="fn-public-assessment", rule_id="v22_capability.public_assessment", rule_version="1.0.0",
                classification="fact", severity="low", confidence="low", target=manifest.business.site_url,
                observed_fact="The eligible saved website fields below were checked. The supported public rules did not produce an actionable finding.",
                observed_at=max((refs[e.snapshot_id].fetched_at for e in sample), key=instant),
                comparison_scope="Saved public sample only", judgment="No change is proposed from this evidence. Confirm the scope and unresolved checks before deciding what to investigate next.",
                interpretation="needs_verification", impact_path="No business impact or healthy-site conclusion is established.",
                evidence_ids=[e.evidence_id for e in sample], limitations=[_BOUNDARY]))
        if manifest.content_ruleset == RENDERED_RULESET or (labelled and manifest.content_schema in {"v22_analysis_input_v2", "v22_analysis_input_v3", "v22_analysis_input_v4", "v22_analysis_input_v5", "v22_analysis_input_v6", "v22_analysis_input_v7", "v22_analysis_input_v8", "v22_analysis_input_v10"}):
            used.update(sorted(e.evidence_id for e in original.values() if refs[e.snapshot_id].source_kind == "rendered")[:50])
        contact_checks = None
        if manifest.content_ruleset in PUBLIC_LABELLED_RULESETS:
            from app.report_v22.capability_contact_checks import contact_checks_from_alignment
            contact_checks = contact_checks_from_alignment(
                result._contact_alignment, request, original, include_reason=customer_report)
            if opening_hours:
                from app.report_v22.opening_hours import contact_check
                contact_checks.append(contact_check(result._hours_alignment, include_reason=customer_report))
            used.update(key for check in contact_checks for key in check["evidence_ids"])
        evidence = []
        for key in sorted(used):
            item, trace = original[key], traces[key]
            ref = refs[item.snapshot_id]
            evidence.append(dict(id=key, snapshot_id=item.snapshot_id, source_kind=ref.source_kind,
                object=str(item.source_locator.url or item.source_locator.query or manifest.business.site_url),
                field_path="\n".join(trace.origin_paths), observed_at=ref.fetched_at, value=item.original_value,
                unit=trace.selector.unit, comparison_scope=ref.scope, limitations=result._inherited_notes.get(key, item.limitations)))
        by_id = {f["id"]: f for f in findings}
        actions = []
        for skeleton in skeletons:
            selected = [by_id[key] for key in skeleton.finding_ids]
            target = "\n".join(dict.fromkeys(f["target"] for f in selected))
            kind, title, readiness, instruction, confirmation = _MATERIAL[skeleton.template_key]
            first = selected[0]
            # Exact rule observation, not model-generated metrics or business facts.
            body = f"Observed: {first['observed_fact']}\n\n{instruction}"
            actions.append(dict(id=skeleton.action_id, title=title, target=target, finding_ids=skeleton.finding_ids,
                steps=[f"Target: {target}", *[step.instruction for step in skeleton.implementation_steps]],
                completion=skeleton.definition_of_done, review=skeleton.validation_metrics[0].success_condition,
                dependencies=skeleton.dependencies, materials=[dict(id=f"{skeleton.action_id}-material", kind=kind,
                    title=title, target=target, body=body, readiness=readiness, confirmation_items=confirmation,
                    evidence_ids=first["evidence_ids"])]))
        lead = by_id[skeletons[0].finding_ids[0]] if skeletons else findings[0]
        summary = (f"{lead['observed_fact']} {lead['judgment']}" if actions else
            NEUTRAL_ZERO_ACTION_SUMMARY if positions else
            f"No action is proposed from the available public evidence for {manifest.business.site_url}. {findings[0]['observed_fact']}")
        limits = [_BOUNDARY, *overflow_notes]
        if manifest.ruleset_version == INDUSTRY_RULESET:
            from app.report_v22.phone_review import phone_review_note
            note = phone_review_note(request, contact_checks or [], result._phone_links)
            if note:
                limits.append(note)
            throttled = sum(p.status_code == 429 for s in request.evidence_input.sources
                            if s.kind == "site" for p in s.payload.pages)
            if throttled:
                limits.append(f"Rate limiting (HTTP 429) prevented checking {throttled} pages. This does not show that those pages are broken.")
        if resource_limits:
            if result._resource_limited_pages:
                limits.append(f"Content on {len(result._resource_limited_pages)} saved pages was not checked because it exceeded the processing limits. This does not establish that information is missing.")
        if manifest.mode == "acquisition":
            limits.append("Private Search Console, Analytics, lead and revenue data are not included in this public diagnosis.")
        if manifest.content_ruleset == RENDERED_RULESET or (labelled and manifest.content_schema in {"v22_analysis_input_v2", "v22_analysis_input_v3", "v22_analysis_input_v4", "v22_analysis_input_v5", "v22_analysis_input_v6", "v22_analysis_input_v7", "v22_analysis_input_v8", "v22_analysis_input_v10"}):
            from app.report_v22.rendered_alignment import RENDER_NOTE
            limits.extend(sorted({note for source in request.evidence_input.sources if source.kind == "rendered" for note in source.payload.limitations}))
            if any(refs[original[key].snapshot_id].source_kind == "rendered" and original[key].source_type != "coverage" for key in used):
                limits.append(RENDER_NOTE)
        unchecked = sorted({f"{e.rule_id}: {e.reason}" for e in result.rule_evaluations if e.state == "not_checked"})
        if reviewed:
            from app.report_v22.quality_copy import unchecked_limits
            limits.extend(unchecked_limits(result.rule_evaluations))
        else:
            limits.extend(unchecked)
        narrative_paths = set() if manifest.ruleset_version in {NARRATIVE_RULESET, INDUSTRY_RULESET} else None
        raw = dict(schema_version="2.2.15" if manifest.content_ruleset == ACTION_ADVICE_RULESET else "2.2.13" if manifest.content_ruleset == LOCAL_ENTITY_RULESET else "2.2.12" if manifest.content_ruleset == REASONS_RULESET else "2.2.11" if manifest.content_ruleset == LANDING_RULESET else "2.2.10" if manifest.content_ruleset in {GBP_COMPARISON_RULESET, LANDING_RULESET, REASONS_RULESET, LOCAL_ENTITY_RULESET, ACTION_ADVICE_RULESET} else "2.2.9" if manifest.content_ruleset in {KEYWORD_RULESET, GBP_COMPARISON_RULESET, LANDING_RULESET, REASONS_RULESET, LOCAL_ENTITY_RULESET, ACTION_ADVICE_RULESET} else "2.2.8" if manifest.content_ruleset == IDENTITY_RULESET else "2.2.7" if manifest.content_ruleset == LABELLED_RULESET else "2.2.6" if opening_hours else "2.2.5" if labelled else "2.2.4" if manifest.content_schema in {"v22_analysis_input_v2", "v22_analysis_input_v3", "v22_analysis_input_v4", "v22_analysis_input_v5", "v22_analysis_input_v6", "v22_analysis_input_v7", "v22_analysis_input_v8", "v22_analysis_input_v10"} else "2.2.2", id=str(manifest.job_id),
            report_type="prospect" if manifest.mode == "acquisition" else "verified_execution",
            version=(manifest.base_report_ref.version + 1 if manifest.base_report_ref else
                1 if manifest.previous_report is None else manifest.previous_report.version + 1),
            generated_at=manifest.evaluated_at, input_manifest=manifest.model_dump(mode="json"), title=manifest.business.primary_service,
            summary=summary, evidence=evidence, findings=findings, action_state="actions_supported" if actions else "insufficient_basis",
            actions=actions, limitations=limits, changes=[], settlement_policy=("no_charge_public_reassessment"
                if manifest.execution_type else "one_credit_per_completed_analysis"))
        if manifest.execution_type:
            raw["limitations"].append("Reassessed from saved observations. No new pages or search results were collected.")
        if manifest.content_ruleset in {*PUBLIC_LABELLED_RULESETS, RENDERED_RULESET, RULESET, TITLE_RULESET}:
            from app.report_v22.page_title_review import extend_report
            extend_report(raw, manifest, request, result)
        if contact_checks is not None:
            raw["contact_checks"] = contact_checks
        if manifest.ruleset_version == INDUSTRY_RULESET:
            from app.report_v22.public_report_budget import bound_public_graph
            bound_public_graph(raw)
        if labelled:
            annotate_findings(raw)
        if manifest.content_ruleset in {KEYWORD_RULESET, GBP_COMPARISON_RULESET, LANDING_RULESET, REASONS_RULESET, LOCAL_ENTITY_RULESET, ACTION_ADVICE_RULESET}:
            from app.report_v22.keyword_visibility import build_keyword_visibility
            raw["keyword_visibility"] = build_keyword_visibility(
                request, record_read_limits=customer_report,
                industry=manifest.ruleset_version == INDUSTRY_RULESET).model_dump(mode="json")
        if manifest.content_ruleset in {GBP_COMPARISON_RULESET, LANDING_RULESET, REASONS_RULESET, LOCAL_ENTITY_RULESET, ACTION_ADVICE_RULESET}:
            from app.report_v22.gbp_comparison import build_gbp_comparison
            raw["gbp_comparison"] = build_gbp_comparison(
                request, industry=manifest.ruleset_version == INDUSTRY_RULESET, review_metrics=manifest.has_customer_reviews).model_dump(mode="json")
        if manifest.content_ruleset in {LANDING_RULESET, REASONS_RULESET, LOCAL_ENTITY_RULESET, ACTION_ADVICE_RULESET}:
            from app.report_v22.landing_page_comparison import build_landing_comparison
            raw["landing_page_comparison"] = build_landing_comparison(
                request, percent_discounts=customer_report, parsed_paths=narrative_paths,
                html5_attributes=manifest.ruleset_version == INDUSTRY_RULESET).model_dump(mode="json")
        if manifest.content_ruleset in {REASONS_RULESET, LOCAL_ENTITY_RULESET, ACTION_ADVICE_RULESET}:
            from app.report_v22.comparison_reasons import build_possible_reasons
            from app.report_v22.gbp_comparison import GbpComparison
            from app.report_v22.landing_page_comparison import LandingComparison
            raw["possible_reasons"] = build_possible_reasons(GbpComparison.model_validate_json(canonical_json_bytes(raw["gbp_comparison"])), LandingComparison.model_validate_json(canonical_json_bytes(raw["landing_page_comparison"]))).model_dump(mode="json")
        if manifest.content_ruleset in {LOCAL_ENTITY_RULESET, ACTION_ADVICE_RULESET}:
            from app.report_v22.local_entity_coverage import build_local_entity_coverage
            raw["local_entity_coverage"] = build_local_entity_coverage(
                request, html5_attributes=manifest.ruleset_version == INDUSTRY_RULESET).model_dump(mode="json")
        if narrative_paths is not None:
            from app.report_v22.customer_narrative import build_customer_narrative
            raw["customer_narrative"] = build_customer_narrative(manifest, request, raw, parsed_paths=narrative_paths).model_dump(mode="json")
        return raw
    except (ValueError, TypeError, KeyError, OverflowError):
        raise CapabilityPublicError() from None


def build_public_capability_report(manifest: AnalysisInputManifest | dict, value: PublicFindingsInput | dict) -> CapabilityReport:
    """Pure public generation: specific facts, 0–3 actions, no external calls."""
    try:
        manifest = AnalysisInputManifest.model_validate_json(canonical_json_bytes(manifest))
        request = PublicFindingsInput.model_validate_json(canonical_json_bytes(value))
        if (manifest.mode != "acquisition" or manifest.content_ruleset not in {*PUBLIC_LABELLED_RULESETS, RENDERED_RULESET, RULESET, TITLE_RULESET, REVIEWED_RULESET, BUSINESS_RULESET, PRIORITY_RULESET, LEGACY_RULESET}
                or verified_request_digest(request.model_dump(mode="json")) != manifest.generation_input_checksum):
            raise CapabilityPublicError()
        raw = _public_report_content(manifest, request)
        if manifest.content_ruleset in {*PUBLIC_LABELLED_RULESETS, RENDERED_RULESET, RULESET, TITLE_RULESET, REVIEWED_RULESET, BUSINESS_RULESET, PRIORITY_RULESET}:
            from app.report_v22.capability_priority import apply_priority
            apply_priority(raw, manifest)
        finish_presentation(raw, manifest)
        if manifest.ruleset_version in {NARRATIVE_RULESET, INDUSTRY_RULESET}:
            from app.report_v22.public_presentation import bounded_limits
            raw["limitations"] = bounded_limits(raw["limitations"])
        if manifest.content_ruleset == ACTION_ADVICE_RULESET:
            raw["action_advice"] = build_action_advice(raw, request)
        if manifest.ruleset_version in CUSTOMER_VERSIONS:
            raw["schema_version"] = CUSTOMER_VERSIONS[manifest.ruleset_version][1]
            raw["title"] = f"{request.business_identity.business_name} · Local SEO report"
        elif manifest.identity_inheritance:
            from app.report_v22.identity_inheritance_contract import REPORT_SCHEMA
            raw["schema_version"] = REVIEWS_REPORT if manifest.ruleset_version == REVIEWS_RULESET else REPORT_SCHEMA
        report = CapabilityReport.model_validate_json(canonical_json_bytes(raw))
        if len(canonical_json_bytes(report)) > 2_000_000:
            raise CapabilityPublicError()
        return report
    except (ValueError, TypeError, KeyError, OverflowError):
        raise CapabilityPublicError() from None
