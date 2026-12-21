"""A source is evidence, not a synonym for retention."""
from types import SimpleNamespace

import pytest

from app.report_v22.capability_public import build_public_capability_report
from app.report_v22.customer_narrative import build_profile
from app.report_v22.customer_report_version import promote_public_manifest
from app.report_v22.site_findings import title_page_key
from test_p1_08_local_entity_coverage import local_entity_input


@pytest.mark.parametrize(("source", "state", "expected"), [
    ("automatic", "retained", "automatic"),
    ("manual", "retained", "human_confirmed"),
    ("automatic", "needs_confirmation", "machine_matched"),
    (None, "retained", "human_confirmed"),  # historical projection only
])
def test_retention_is_not_manual_confirmation(source, state, expected):
    manifest, request = local_entity_input()
    gbp = next(s for s in request.evidence_input.sources if s.kind == "public_gbp")
    keys = {key.kind: key.value for key in gbp.payload.record.observed_entity_keys}
    proof = SimpleNamespace(branch=state)
    m = manifest.model_copy(update={"identity_inheritance": proof, "branch_receipt_source": source})
    assert build_profile(m, gbp, None, keys).match_kind == expected
    assert build_profile(m, gbp, None, {}).match_kind == "unresolved"
    reviewed = m.model_copy(update={"execution_type": "public_reassessment"})
    assert build_profile(reviewed, gbp, None, keys).match_kind == "human_confirmed"


def test_receipt_source_is_frozen_only_for_new_industry_inputs():
    base, request = local_entity_input()
    historical = promote_public_manifest(base, industry=True)
    assert "branch_receipt_source" not in historical.model_dump()
    latest = promote_public_manifest(base, industry=True, receipt_source="none")
    assert latest.input_checksum != historical.input_checksum
    report = build_public_capability_report(latest, request)
    assert report.input_manifest.branch_receipt_source == "none"
    with pytest.raises(ValueError, match="receipt provenance mismatch"):
        promote_public_manifest(base, industry=True, receipt_source="automatic")


def test_title_key_removes_only_archive_filters():
    base = "https://example.org/information"
    assert title_page_key(base + "?author=123#first") == base
    assert title_page_key(base + "?%61uthor=a&tag=repair&sort=date") == base
    assert title_page_key(base + "?author=123&id=1") == base + "?id=1"
    assert title_page_key(base + "?id=2") != title_page_key(base + "?id=1")
    assert title_page_key(base + "/repair") != base


def test_only_title_comparison_collapses_filter_aliases_and_keeps_real_pages():
    from app.report_v22.findings import build_public_findings
    from app.report_v22.public_rule_catalog import HTTP, TITLE
    from findings_helpers import request, site

    base = "https://example.test/information"
    pages = [
        {"title": "Information", "url": url, "final_url": url}
        for url in [base, base + "?author=123", "https://example.test/repiping"]
    ]

    def titles(records, enabled):
        result = build_public_findings(request(site(records)), industry_report=True, deduplicate_filters=enabled)
        return [[str(url) for url in f.affected_urls] for f in result.findings if f.rule_id == TITLE]

    assert len(titles(pages[:2], False)[0]) == 2
    assert not titles(pages[:2], True)
    assert titles(pages, True) == [[base, "https://example.test/repiping"]]
    pages[1]["status_code"] = 404
    result = build_public_findings(request(site(pages)), industry_report=True, deduplicate_filters=True)
    assert any(f.rule_id == HTTP for f in result.findings)
