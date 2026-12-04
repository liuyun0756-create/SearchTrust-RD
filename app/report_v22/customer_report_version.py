"""Identifiers for the customer-first public report."""

RULESET = "v22_capability_public_v23"
MANIFEST_SCHEMA = "v22_analysis_input_v13"
REPORT_SCHEMA = "2.2.18"
CONTRACT_VERSION = "2.2.23"


def promote_public_manifest(manifest):
    """Change the envelope while preserving the selected feature set and sources."""
    from app.jobs_v22.digest import canonical_json_bytes, verified_request_digest
    from app.report_v22.capability import AnalysisInputManifest
    from app.report_v22.customer_review_sample import BASE_RULESETS

    if manifest.ruleset_version == RULESET or manifest.content_ruleset not in BASE_RULESETS:
        return manifest
    raw = manifest.model_dump(mode="json", exclude={"input_checksum"})
    raw.update(schema_version=MANIFEST_SCHEMA, ruleset_version=RULESET,
               customer_report_base_ruleset=manifest.content_ruleset)
    raw["input_checksum"] = verified_request_digest(raw)
    return AnalysisInputManifest.model_validate_json(canonical_json_bytes(raw))
