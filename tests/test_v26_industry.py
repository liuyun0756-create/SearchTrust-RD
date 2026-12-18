from types import SimpleNamespace as Obj

from app.collectors.serp_market_requests import build_serp_search_plan
from app.competitors_v22.map_panel import panel_order
from app.competitors_v22.public_profile_stage import _matching_records
from app.industry_profiles.catalog import profile_id
from app.preflight_v22.gbp import _market_from_result
from app.report_v22.capability_public import build_public_capability_report
from app.report_v22.customer_report_version import promote_public_manifest
from test_p1_08_local_entity_coverage import local_entity_input
from test_v22_serp_market_requests import point


def test_industry_version_is_explicit_and_replayable():
    manifest, request = local_entity_input()
    old = promote_public_manifest(manifest, narrative=True)
    before = build_public_capability_report(old, request)
    assert "industry" not in before.customer_narrative.model_dump()
    latest = promote_public_manifest(old, narrative=True, industry=True)
    report = build_public_capability_report(latest, request)
    assert report.schema_version == "2.2.20"
    assert latest.schema_version == "v22_analysis_input_v15"
    assert report.customer_narrative.industry.revision == 1
    assert before.model_dump_json() == build_public_capability_report(old, request).model_dump_json()


def test_extended_budget_and_canadian_market():
    assert len(build_serp_search_plan(queries=[f"repair {i}" for i in range(9)], target_point=point(), extended=True).calls) == 18
    market = _market_from_result({"address": "12 King St, Toronto, ON M5V 1J2, Canada"})
    assert market.country_code == "CA" and market.city == "Toronto"
    assert profile_id("CA", ["plombier"]) == "plumbing_hvac"
    assert profile_id("US", ["hiking guides"]) == "generic"


def test_shared_domain_cannot_cross_bind_branch_reviews():
    records = [Obj(normalized_domain="allbritten.com", provider_cid=c, display_name=n)
               for c, n in [("14712879357149848435", "Allbritten"), ("11343939520300664434", "ABC Cooling")]]
    snapshot = Obj(query_runs=[Obj(results=records)])
    for row in records:
        candidate = Obj(website_url="https://allbritten.com", public_gbp_url=f"https://google.com/maps?cid={row.provider_cid}")
        assert _matching_records(candidate, snapshot) == [row]
    candidate.public_gbp_url = None
    assert not _matching_records(candidate, snapshot)


def test_ahead_keywords_not_directory_or_occurrence_count():
    class Item(Obj):
        def model_copy(self, update):
            return Item(**{**vars(self), **update})
    def record(cid, term, position, count, kind="maps"):
        return Obj(query=term, position=position, result_type=kind, provider_cid=cid, provider_place_id=cid,
                   review_count=count, categories=["Plumber"])
    def peer(cid):
        return Item(candidate=Item(public_gbp_url="https://google.com/maps?cid="+cid, best_position=1,
                                    query_appearance_count=2), identity=Obj(normalized_domain=cid))
    own = peer("9").candidate
    rows = [record("9", q, 3, 500) for q in ["a","b"]]
    rows += [record("1","a",1,30),record("1","b",2,30),record("2","b",1,490),
             record("3","b",5,500),record("4","b",1,490,"organic")]
    result = panel_order([peer(c) for c in "4321"], Obj(query_runs=[Obj(results=rows)],queries=["a","b"]),
                         own, "Plumber", Obj(country_code="US"))
    assert [p.identity.normalized_domain for p in result] == ["1","2","3"]


def test_only_site_links_contribute_navigation_service_hints():
    from app.preflight_v22.keyword_suggestions import saved_keyword_suggestions
    values = saved_keyword_suggestions(
        '<a href="/water-heater-repair">One</a><a href="https://unrelated.org/hvac/">Two</a>',
        Obj(services=[]), Obj(candidates=[]), 'https://example.org',
    )
    assert [v["text"] for v in values["items"]] == ["water heater repair"]


def test_allowlist_empty_by_default_and_exact_accounts_only():
    from app.jobs_v22.capability_acquisition_preparation import CapabilityAcquisitionPreparer
    args = dict(repository=None, collector=None, discovery_verifier=None)
    assert not CapabilityAcquisitionPreparer(**args).industry_accounts
    assert CapabilityAcquisitionPreparer(**args, industry_accounts=" a,b, ").industry_accounts == {"a", "b"}


def test_industry_global_mode_is_standalone_and_reversible():
    from uuid import UUID

    from app.jobs_v22.capability_acquisition_preparation import CapabilityAcquisitionPreparer

    pilot, other = UUID(int=1), UUID(int=2)

    def gate(value):
        return CapabilityAcquisitionPreparer(
            repository=None, collector=None, discovery_verifier=None, industry_accounts=value
        ).industry_account_enabled

    enabled = gate(" all ")
    assert enabled(pilot) and enabled(other)
    assert not enabled(None)
    for setting in ("", "ALL", "*", "all,", f"all,{pilot}", f"{pilot},all", str(pilot)):
        assert not gate(setting)(other)
    assert gate(str(pilot))(pilot)
    assert gate(f"{pilot}, {other}")(other)
    assert not gate("")(pilot)


def test_nine_queries_reach_the_frozen_market_budget_without_live_requests():
    import asyncio
    from test_v22_serp_market_collector import FixtureProvider, JOB_ID, NOW, SerpMarketCollector
    provider = FixtureProvider()
    plan = build_serp_search_plan(queries=[f"repair {i}" for i in range(9)], target_point=point(), extended=True)
    snapshot = asyncio.run(SerpMarketCollector(provider=provider, clock=lambda: NOW).collect(
        job_id=JOB_ID, plan=plan, location_resolution_calls=0))
    assert len(provider.calls) == snapshot.budget.logical_calls_used == 18
    assert snapshot.budget.logical_call_limit == 20
    assert len(snapshot.query_runs) == 9


def test_map_winner_without_site_is_query_only_not_a_profile():
    from app.report_v22.industry import map_only
    def row(cid, rank):
        return Obj(result_type="maps", provider_cid=cid, display_name="Plumbing "+cid, position=rank,
                   categories=["Plumber"], url=None)
    winner = row("123", 1)
    run = Obj(query="best Plumber Fresno", maps_call=Obj(status="succeeded"), results=[winner, row("456",2)])
    sources = {"serp": Obj(binding=Obj(snapshot_id="s"), payload=Obj(query_runs=[run]))}
    rows = [Obj(maps=Obj(status="observed", position=2))]
    observed, = map_only(sources, rows, [], "plumbing_hvac")
    assert (observed.display_name, observed.query, observed.customer) == ("Plumbing 123", run.query, 2)
    assert observed.evidence_ref == "s:/payload/query_runs/0/results/0"
    assert not map_only(sources, rows, [Obj(channel="maps",query=run.query)], "plumbing_hvac")
    winner.provider_cid = "456"
    assert not map_only(sources, rows, [], "plumbing_hvac")
