from dataclasses import replace
from datetime import date
import json

import pytest

from app.collectors.site_inventory_urls import SiteScope
from app.collectors.site_page_scope import SYSTEM_PAGE_EXCLUSION, is_system_page
from app.jobs_v22.capability_inputs import generation_recipe
from app.jobs_v22.digest import canonical_json_bytes
from app.report_v22.capability_public import build_public_capability_report
from app.report_v22.action_models import PublicActionPlanInput
from app.report_v22.actions import build_public_action_plan
from app.report_v22.customer_report_version import RULESET, promote_public_manifest
from app.report_v22.keyword_visibility import build_keyword_visibility
from app.report_v22.findings import build_public_findings
from app.report_v22.site_business_facts import build_site_business_facts
from app.report_v22.site_business_html import ParseBudget, parse_html
from app.report_v22.site_business_jsonld import jsonld_candidates
from app.report_v22.site_business_models import SiteBusinessLimits
from site_business_helpers import request
from test_p1_01_keyword_visibility import keyword_input
from test_p1_02_customer_gbp_reviews import output_fixture as review_fixture
from test_v22_site_inventory_collector import FakeFetcher, collector, html_response
from test_v22_site_inventory_selection import checked_page, structure
from app.collectors.site_inventory_selection import classify_page, select_key_pages
from findings_helpers import collection, market, request as findings_request, site


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.mark.parametrize("context", [
    "https://schema.org",
    ["https://schema.org/", "http://schema.org"],
    {"@vocab":"http://schema.org/"},
    ["https://schema.org", {"@vocab":"https://schema.org/"}],
])
def test_v23_schema_vocab_preserves_bound_business_fields_and_geo(context):
    record = {
        "@context": context, "@type": "Plumber", "name": "Example Plumbing",
        "telephone": "+1 512 555 0100",
        "address": {"@type": "PostalAddress", "streetAddress": "123 Fixture St"},
        "geo": {"@type": "GeoCoordinates", "latitude": 30.2672, "longitude": -97.7431},
    }
    html = '<script type="application/ld+json">'+json.dumps(record)+'</script>'
    scope = SiteScope.from_root("https://example.com/")
    parsed = parse_html(html, "/html", ParseBudget(SiteBusinessLimits()), ruleset_version=RULESET)
    drafts, diagnostics, documents = jsonld_candidates(parsed,scope.root_url,scope.root_url,scope,schema_vocab=True)
    assert not diagnostics
    assert {d.field for d in drafts} == {"business_name","phone","address"}
    assert next(iter(documents.values()))["geo"] == record["geo"]
    result = build_site_business_facts(request(html), ruleset_version=RULESET)
    assert next(c for c in result.candidates if c.field == "business_name").scalar_value == record["name"]
    assert next(c for c in result.candidates if c.field == "address").components["streetAddress"] == "123 Fixture St"
    assert next(c for c in result.candidates if c.field == "phone").scalar_value == record["telephone"]
    if isinstance(context,dict) or any(isinstance(item,dict) for item in context):
        assert not build_site_business_facts(request(html),ruleset_version="v22_capability_public_v20").candidates


@pytest.mark.parametrize("context", [
    {"@vocab":"https://example.com/"},
    {"@vocab":"https://schema.org/","telephone":"https://example.com/phone"},
    {"@vocab":["https://schema.org/"]},
    ["https://schema.org/",{"@vocab":"https://example.com/"}],
    None,
])
def test_v23_rejects_remote_contexts_and_redefined_terms(context):
    html = '<script type="application/ld+json">'+json.dumps({
        "@context":context,"@type":"Plumber","name":"Ignored"})+'</script>'
    result = build_site_business_facts(request(html),ruleset_version=RULESET)
    assert not result.candidates
    assert result.pages[0].diagnostics[0].code == "unsupported_context"


@pytest.mark.parametrize("path", [
    "/_dm/s/rt/actions/emailshare", "/%5Fdm/share", "/sign-up", "/signup", "/注册",
    "/dmPageNotFound", "/email-share", "/store/checkout", "/cart", "/search-results",
    "/blog/page/2", "/feed", "/articles?page=2",
])
def test_system_paths_and_redirect_targets_share_classification(path):
    assert is_system_page(path)
    assert is_system_page("https://example.com/repiping", path)
    assert not is_system_page("/repiping", "/services/search-engine-optimization")


@pytest.mark.anyio
async def test_inventory_excludes_system_pages_but_keeps_a_real_business_404():
    root = "https://example.com/"
    pages = {root:html_response(root,'<a href="/_dm/share">Share</a><a href="/sign-up">Join</a>'
        '<a href="/dmPageNotFound">Template</a><a href="/redirect">Redirect</a>'
        '<a href="/water-heaters">Business page</a>'),
        root+"redirect":replace(html_response(root+"redirect", "Redirected"),final_url=root+"signup"),
        root+"water-heaters":replace(html_response(root+"water-heaters",
            '<title>Water Heater Repair & Installation</title>'
            '<link rel="canonical" href="/dmPageNotFound">'),status_code=404)}
    fetcher = FakeFetcher(pages)
    stage = collector(fetcher)
    stage.customer_page_scope = True
    result = await stage.collect(site_url=root,discovery_limit=10,deep_analysis_limit=10)
    assert any(str(p.url) == root+"water-heaters" and p.status_code == 404 for p in result.pages)
    assert len(result.pages) == 2
    assert SYSTEM_PAGE_EXCLUSION in result.limitations
    assert all(root+p not in fetcher.calls for p in ("_dm/share","sign-up","dmPageNotFound"))


def test_frozen_system_pages_do_not_supply_action_targets_or_hide_business_404():
    root = "https://example.test/"
    rows = [{}]
    for path, status, final in [
        ("_dm/emailshare", 200, "_dm/emailshare"),
        ("sign-up", 200, "sign-up"),
        ("dmPageNotFound", 404, "dmPageNotFound"),
        ("redirect", 200, "signup"),
        ("water-heaters", 404, "water-heaters"),
    ]:
        rows.append({"url":root+path, "final_url":root+final, "status_code":status,
                     "title":path, "meta_robots":["noindex"] if status == 200 else []})
    serp = market()
    request_value = findings_request(site(rows), serp, collection(serp))
    old = build_public_findings(request_value)
    current = build_public_findings(request_value, ruleset_version=RULESET)
    rules = {"v22_public.site_http_error", "v22_public.site_explicit_noindex"}
    assert sum(f.rule_id in rules for f in old.findings) == 5
    assert [str(url) for f in current.findings if f.rule_id in rules for url in f.affected_urls] == [root+"water-heaters"]
    plan = build_public_action_plan(PublicActionPlanInput(findings_result=current,planning_date=date(2026,9,2)))
    findings = {f.finding_id:f for f in current.findings}
    assert any(action.template_key == "restore_site_access_indexing" for action in plan.actions)
    assert all(not is_system_page(*findings[key].affected_urls)
               for action in plan.actions for key in action.finding_ids)


def test_flat_service_subjects_and_actual_deep_sample_quota():
    root = "https://example.com/"
    for slug,title in [("repiping","Whole-House Repiping by Licensed Plumbers"),
                       ("water-heaters","Water Heater Repair & Installation")]:
        assert classify_page(url=root+slug,root_url=root,structure=structure(title=title),
                             flat_service_subjects=True).page_type == "service_detail"
    assert classify_page(url=root+"water-heaters",root_url=root,structure=structure(title="Water heater advice"),
                         flat_service_subjects=True).page_type == "other"
    pages = [checked_page(root,"home"), *(checked_page(root+f"blog/{i}","blog_post") for i in range(89))]
    ranked = select_key_pages(pages,limit=len(pages),quota_budget=50,primary_service="plumber",
                              target_market="Austin",gsc_priorities=[])
    assert sum(p.page.page_type == "blog_post" for p in ranked) == 10


def test_unread_competitors_never_displace_a_positive_position():
    _, request_value = keyword_input((True,False,True))
    source = next(s for s in request_value.evidence_input.sources if s.kind == "serp")
    for run in source.payload.query_runs[:2]:
        run.limitations = ["SERP_ORGANIC_RESULT_SKIPPED","SERP_LOCAL_PACK_RESULT_SKIPPED"]
    result = build_keyword_visibility(request_value, record_read_limits=True)
    for channel in ("organic","local_pack"):
        found, absent = [getattr(row,channel) for row in result.rows[:2]]
        assert (found.status,found.position,found.unread_results_at_least) == ("observed",2,1)
        assert (absent.status,absent.reason,absent.unread_results_at_least) == ("not_checked","parse_incomplete",1)
    assert "unread_results_at_least" not in build_keyword_visibility(request_value).rows[0].organic.model_dump()


def test_v23_report_retains_review_data_and_adds_versioned_contact_reasons():
    bound, original = review_fixture()
    manifest = promote_public_manifest(bound["manifest"])
    request_value = bound["request"]
    generation_recipe(manifest,request_value)
    report = build_public_capability_report(manifest,request_value)
    assert (report.schema_version,manifest.ruleset_version,manifest.schema_version) == ("2.2.18",RULESET,"v22_analysis_input_v13")
    assert report.title == f"{request_value.business_identity.business_name} · Local SEO report"
    assert report.gbp_comparison == original.gbp_comparison
    assert any(check.not_checked_reason for check in report.contact_checks)
    assert all(bool(check.not_checked_reason) == (check.status == "not_checked") for check in report.contact_checks)
    assert b'"not_checked_reason"' not in canonical_json_bytes(original)
