"""Identifiers for the customer-first public report."""

RULESET = "v22_capability_public_v23"
MANIFEST_SCHEMA = "v22_analysis_input_v13"
REPORT_SCHEMA = "2.2.18"
NARRATIVE_RULESET = "v22_capability_public_v24"
NARRATIVE_MANIFEST = "v22_analysis_input_v14"
NARRATIVE_REPORT = "2.2.19"
INDUSTRY_RULESET = "v22_capability_public_v26"
INDUSTRY_MANIFEST = "v22_analysis_input_v15"
INDUSTRY_REPORT = "2.2.20"
CONTRACT_VERSION = "2.2.25"
CUSTOMER_VERSIONS = {INDUSTRY_RULESET: (INDUSTRY_MANIFEST, INDUSTRY_REPORT), RULESET: (MANIFEST_SCHEMA, REPORT_SCHEMA), NARRATIVE_RULESET: (NARRATIVE_MANIFEST, NARRATIVE_REPORT)}


def promote_public_manifest(manifest, *, narrative=False, industry=False, receipt_source=None):
    """Change the envelope while preserving the selected feature set and sources."""
    from app.jobs_v22.digest import canonical_json_bytes, verified_request_digest
    from app.report_v22.capability import AnalysisInputManifest
    from app.report_v22.customer_review_sample import BASE_RULESETS

    ruleset = INDUSTRY_RULESET if industry else NARRATIVE_RULESET if narrative else RULESET
    if manifest.ruleset_version in {ruleset, INDUSTRY_RULESET} or (not industry and manifest.ruleset_version == NARRATIVE_RULESET) or manifest.content_ruleset not in BASE_RULESETS:
        return manifest
    raw = manifest.model_dump(mode="json", exclude={"input_checksum"})
    raw.update(schema_version=CUSTOMER_VERSIONS[ruleset][0], ruleset_version=ruleset,
               customer_report_base_ruleset=manifest.content_ruleset)
    if industry and receipt_source is not None:
        raw["branch_receipt_source"] = receipt_source
    raw["input_checksum"] = verified_request_digest(raw)
    return AnalysisInputManifest.model_validate_json(canonical_json_bytes(raw))
