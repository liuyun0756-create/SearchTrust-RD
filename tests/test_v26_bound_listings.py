"""Synthetic shapes from round two. No customer inputs or provider calls."""
from types import SimpleNamespace
from unittest.mock import patch

from app.jobs_v22.acquisition_input_budget import bound_customer_html, SIZE_LIMIT_NOTE
from app.jobs_v22.digest import canonical_json_bytes
from app.report_v22.capability_public import build_public_capability_report
from app.report_v22.customer_report_version import RULESET, promote_public_manifest
from app.report_v22.findings import build_public_findings
from app.report_v22.keyword_visibility import bound_listing_ids, build_keyword_visibility, _branch_match
from findings_helpers import collection, market, request, site
from site_business_helpers import two_pages
from test_p1_08_local_entity_coverage import local_entity_input
from test_v22_acquisition_input_budget import Sources, v3


def test_bound_profile_shared_by_advisor_and_customer_without_phone_requalification():
    m, q = local_entity_input()
    m = promote_public_manifest(m, narrative=True, industry=True)
    with patch('app.report_v22.keyword_visibility.assess_bound_profile', return_value=None):
        report = build_public_capability_report(m, q)
    narrative = report.customer_narrative
    assert narrative.customer_profile.match_kind == 'machine_matched'
    assert [x.maps.position for x in narrative.search_rows] == [x.maps.position for x in report.keyword_visibility.rows]
    assert [x.local_pack.position for x in narrative.search_rows] == [x.local_pack.position for x in report.keyword_visibility.rows]
    assert bound_listing_ids(q)['cid'] == '12345'
    q.business_identity.selected_branch_ref = "other"
    assert not bound_listing_ids(q)
    assert all(x.maps.status == 'not_checked' for x in build_keyword_visibility(q, industry=True).rows)


def test_strong_key_must_be_comparable_at_the_selected_position():
    row = SimpleNamespace(provider_cid=None, provider_place_id="place")
    keys = {"cid": "1", "place_id": "place"}
    assert _branch_match(row, keys, "place") is True
    assert _branch_match(row, keys, "1") is None
    row.provider_cid = "2"
    assert _branch_match(row, keys, "place") is False
    row.provider_cid = row.provider_place_id = None
    assert _branch_match(row, keys, "1") is None


def test_rate_limit_is_not_76_broken_pages_and_404_is_still_reported():
    root = "https://example.test/"
    pages = [{}] + [dict(url=root+str(i), final_url=root+str(i), status_code=429 if i else 404)
                    for i in range(77)]
    serp = market()
    sample = request(site(pages), serp, collection(serp))
    result = build_public_findings(sample, ruleset_version=RULESET, industry_report=True)
    http = "v22_public.site_http_error"
    assert [str(url) for f in result.findings if f.rule_id == http for url in f.affected_urls] == [root+"0"]
    assert sum(r.rule_id == http and r.reason == "insufficient_sample" for r in result.rule_evaluations) == 76
    before = build_public_findings(sample, ruleset_version=RULESET)
    assert sum(f.rule_id == http for f in before.findings) == 77
    for item in before.evidence_result.evidence_index:
        same = next(i for i in result.evidence_result.evidence_index if i.evidence_id == item.evidence_id)
        assert result._inherited_notes.get(item.evidence_id, same.limitations) == item.limitations


def test_optional_html_headroom_never_mutates_or_drops_protected_pages():
    original = Sources(v3(two_pages("<p>Business hours</p>").source.payload))
    before = canonical_json_bytes(original.site_inventory)
    limited = bound_customer_html(original, max_html_bytes=10_000_000, trim_optional_bytes=20_000_000)
    assert limited.site_inventory.selected_pages[0].deep_snapshot == original.site_inventory.selected_pages[0].deep_snapshot
    assert limited.site_inventory.deep_analyzed_count == 1
    assert SIZE_LIMIT_NOTE in limited.site_inventory.limitations
    assert canonical_json_bytes(original.site_inventory) == before


def test_comparable_review_count_breaks_ties_but_cannot_outrank_more_wins():
    from app.competitors_v22.map_panel import panel_order

    class Row(SimpleNamespace):
        def model_copy(self, update):
            return Row(**{**vars(self), **update})

    def result(cid, count, rank, query="a"):
        return Row(query=query, result_type="maps", provider_cid=cid, provider_place_id=None,
                   categories=["Plumber"] if cid != "2" else ["Plumber", "Drainage service"],
                   review_count=count, position=rank)

    def peer(cid):
        return Row(candidate=Row(public_gbp_url="https://google.com/maps?cid="+cid, best_position=1,
                                 query_appearance_count=2), identity=Row(normalized_domain=cid))

    rows = [result("9", 470, 4), result("9", 470, 2, "b"), result("1", 12, 1),
            result("2", 373, 2), result("3", 82, 3), result("3", 82, 1, "b")]
    ranked = panel_order([peer(c) for c in "123"], Row(query_runs=[Row(results=rows)], queries=["a","b"]),
                         peer("9").candidate, "Plumber", Row(country_code="US"))
    assert [p.identity.normalized_domain for p in ranked] == ["3", "2", "1"]
