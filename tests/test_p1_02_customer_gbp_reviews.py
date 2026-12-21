"""The v22 additions collect only a retained branch and leave history replayable."""
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID

import fakeredis.aioredis
import pytest

from app.core.config import Settings
from app.jobs_v22.capability_inputs import generation_recipe
from app.jobs_v22.checkpoints import JobCheckpoints
from app.jobs_v22.cost_ledger import JobCostLedger
from app.jobs_v22.cost_models import PricingCatalog
from app.jobs_v22.customer_gbp_review_binding import bind_customer_review_sample, eligible_profile
from app.jobs_v22.customer_gbp_reviews import CustomerGbpReviewsStage, LOOKUP_OPERATION, OPERATION
from app.jobs_v22.digest import canonical_json_bytes
from app.report_v22.capability_public import build_public_capability_report
from app.report_v22.comparison_reasons import prepare_reasons_input
from app.report_v22.customer_review_sample import CustomerReview, CustomerReviewPage, CustomerReviewSample
from app.report_v22.gbp_comparison import compare_rows, customer_review_metrics
from app.report_v22.identity_inheritance import _bind_inheritance
from test_p1_02_gbp_comparison import comparison_input

NOW = datetime(2026, 8, 30, tzinfo=timezone.utc)
DATA_ID = "0x1:0x3039"
CONFIRMATION = UUID("11111111-1111-4111-8111-111111111116")


def review(index, t=NOW):
    days = 10 + index * 4 if index < 2 else 91 + index
    return CustomerReview(id=sha256(str(index).encode()).hexdigest(), provider_id=True,
                          iso_date=t - timedelta(days=days), reply_state="visible" if index < 20 else "not_visible")


def sample(branch, t=NOW, *, bound=False):
    return CustomerReviewSample(branch_ref=branch, data_id=DATA_ID,
        pages=[CustomerReviewPage(sampled_at=t, response_checksum="sha256:"+"a"*64, sort_verified=True,
                                  has_next=True, returned=10)]*3,
        reviews=[review(i, t) for i in range(30)], sampled_at=t, completed_at=t,
        stop="sample_cap", invalid_records=int(bound), discarded_recent_or_invalid=False)


def inputs():
    base, request = prepare_reasons_input(*comparison_input())
    manifest, request = _bind_inheritance(base, request, CONFIRMATION, "sha256:"+"b"*64, 4,
        (NOW - timedelta(days=1)).isoformat().replace("+00:00","Z"), True, False, False, False)
    return manifest, request


def output_fixture():
    old, request = inputs()
    branch = request.business_identity.selected_branch_ref
    m, q = bind_customer_review_sample(old, request, sample(branch))
    _, _, recipe = generation_recipe(m, q)
    report = build_public_capability_report(m, q)
    return {"manifest": m, "request": q, "recipe": recipe}, report


def test_frozen_review_sample_metrics_and_inference_are_bound_to_v22(monkeypatch):
    monkeypatch.setattr("httpx.AsyncClient.send", lambda *a, **kw: pytest.fail("network forbidden"))
    old, original = inputs()
    old_report = canonical_json_bytes(build_public_capability_report(old, original))
    bound, report = output_fixture()
    m, request = bound["manifest"], bound["request"]
    assert (m.schema_version, m.ruleset_version, report.schema_version) == (
        "v22_analysis_input_v12", "v22_capability_public_v22", "2.2.17")
    client = report.gbp_comparison.rows[0].metrics
    assert client["reviews_90d"].value == 2 and not client["reviews_90d"].lower_bound
    assert client["latest_review"].value == (NOW - timedelta(days=10)).isoformat()
    assert (client["visible_replies"].numerator, client["visible_replies"].denominator) == (20, 30)
    assert [d.status for d in report.gbp_comparison.differences[3:]] == ["observed", "observed", "not_checked"]
    assert report.possible_reasons.items[-1].metric == "recent_review_activity"
    assert canonical_json_bytes(build_public_capability_report(old, original)) == old_report
    assert not Settings(_env_file=None).V22_CUSTOMER_GBP_REVIEWS_ENABLED
    assert canonical_json_bytes(build_public_capability_report(m, request)) == canonical_json_bytes(report)


def test_full_sample_inside_window_is_a_lower_bound_even_on_final_page():
    data = sample("12345")
    data.reviews = [review(i).model_copy(update={"iso_date": NOW - timedelta(days=i)}) for i in range(30)]
    data.stop = "natural_end"
    data.pages[-1] = data.pages[-1].model_copy(update={"has_next": False})
    assert not data.exact_window


def test_review_collection_refuses_unretained_and_overlapping_bounds_do_not_compare():
    m, q = inputs()
    m2 = m.model_copy(update={"identity_inheritance":m.identity_inheritance.model_copy(update={"branch":"needs_confirmation"})})
    assert eligible_profile(m2, q) is None
    with pytest.raises(ValueError, match="not for the retained branch"):
        bind_customer_review_sample(m, q, sample("wrong"))
    manifest, request = bind_customer_review_sample(m, q, sample(q.business_identity.selected_branch_ref, bound=True))
    report = build_public_capability_report(manifest, request)
    assert report.gbp_comparison.rows[0].metrics["reviews_90d"].lower_bound
    assert report.gbp_comparison.differences[3].status == "not_checked"
    assert all(r.metric != "recent_review_activity" for r in report.possible_reasons.items)


@pytest.mark.parametrize("hours,count,expected", [(24, 2, "observed"), (24.001, 2, "not_checked"), (0, 1, "not_checked"), (24.001, 3, "observed")])
def test_reviews_differences_use_original_times_and_two_eligible_competitors(hours, count, expected):
    _, report = output_fixture()
    rows = report.gbp_comparison.rows[:count+1]
    for row in rows[1:1+(1 if count==3 else count)]:
        for key in ("reviews_90d", "latest_review"):
            row.metrics[key].sampled_at = (NOW + timedelta(hours=hours)).isoformat()
    results = {d.metric: d for d in compare_rows(rows, review_metrics=True)}
    assert results["reviews_90d"].status == results["latest_review"].status == expected
    if count == 3:
        assert results["reviews_90d"].competitor_indices == [2,3]
    assert results["visible_replies"].status == "not_checked"


def test_unknown_review_date_and_response_do_not_count_as_zero():
    old, request = inputs()
    branch = request.business_identity.selected_branch_ref
    partial = sample(branch)
    partial.reviews[0] = partial.reviews[0].model_copy(update={"iso_date":None,"reply_state":"unknown"})
    _, new = bind_customer_review_sample(old, request, partial)
    source = next(item for item in new.evidence_input.sources if item.kind == "public_gbp")
    metrics = customer_review_metrics(source)
    assert metrics["reviews_90d"].reason == metrics["latest_review"].reason == "date_unavailable"
    assert metrics["reviews_90d"].value is None
    assert (metrics["visible_replies"].numerator, metrics["visible_replies"].denominator) == (19,29)


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.mark.anyio
@pytest.mark.parametrize("case,expected_attempts,stop", [
    ("bound", 4, "sample_cap"), ("mismatch", 2, "branch_unavailable"),
    ("empty", 2, "natural_end"), ("retries", 5, "budget"),
])
async def test_customer_review_provider_attempts_are_bounded_and_checkpointed(case, expected_attempts, stop):
    manifest, q = inputs()
    snapshot = eligible_profile(manifest, q).payload
    calls = []

    class Provider:
        async def request(self, params, *, before_attempt, after_attempt):
            if params["engine"] == "google_maps":
                await before_attempt(0,"fixture0")
                calls.append(params)
                await after_attempt(0,"fixture0",None)
                return SimpleNamespace(payload={"place_results":{"cid":"12345","data_id":DATA_ID}})
            assert params["engine"] == "google_maps_reviews" and params["data_id"] == DATA_ID
            assert params["sort_by"] == "newestFirst"
            if case == "retries":
                for i in range(9):
                    await before_attempt(i,"retry")
                    calls.append(params)
                    await after_attempt(i,"retry","http")
                pytest.fail("budget should deny before further requests")
            await before_attempt(0,"fixture0")
            calls.append(params)
            await after_attempt(0,"fixture0",None)
            page = len(calls)-2
            return SimpleNamespace(response_checksum="sha256:"+"a"*64, payload={
                "search_parameters":{"data_id": DATA_ID if case != "mismatch" else "0x1:0x4", "sort_by":"newestFirst"},
                "search_metadata":{"status":"Success", "created_at":NOW.isoformat()},
                "reviews":[] if case == "empty" else [
                    {"review_id":str(i), "rating":5, "iso_date":review(i).iso_date.isoformat(),
                     "response":{"snippet":"A reply that cannot be exported"}}
                    for i in range(page*10,page*10+10)],
                "serpapi_pagination": None if case == "empty" else {"next_page_token":str(len(calls))},
            })

    async with fakeredis.aioredis.FakeRedis() as redis:
        checkpoints = JobCheckpoints(redis,prefix="customer-reviews",ttl_seconds=600)
        ledger = JobCostLedger(redis,prefix="customer-reviews",job_id=manifest.job_id,
            ttl_seconds=600,pricing=PricingCatalog(),job_created_at=NOW,clock=lambda:NOW)
        stage = CustomerGbpReviewsStage(Provider(), clock=lambda:NOW)
        kwargs = dict(job_id=manifest.job_id,snapshot=snapshot,branch_ref="12345",checkpoints=checkpoints,
                      cost_ledger=ledger,deadline_at=NOW+timedelta(minutes=10))
        result = await stage.collect(**kwargs)
        assert result.stop == stop
        assert len(calls) == expected_attempts
        assert result == await stage.collect(**kwargs)
        assert len(calls) == expected_attempts
        assert sum(c.operation in {LOOKUP_OPERATION, OPERATION} for c in (await ledger.ensure()).claims) == expected_attempts
        assert b"A reply that cannot be exported" not in canonical_json_bytes(result)
        assert len(result.reviews) == (30 if case=="bound" else 0)


@pytest.mark.anyio
@pytest.mark.parametrize("collection_minutes", [0, 30])
async def test_automatic_pin_to_observed_customer_metrics(monkeypatch, collection_minutes):
    import base64
    import json
    from findings_helpers import seal
    from app.preflight_v22.branch_confirmation import branch_options
    from app.report_v22.identity_inheritance import PinnedPreflightBranch, inherit_preflight_branch
    from app.report_v22.public_gbp_models import CustomerPublicGbpSnapshotV2
    from test_p1_01_keyword_visibility import reseal
    from app.report_v22.gbp_comparison import prepare_comparison_input

    monkeypatch.setattr("httpx.AsyncClient.send", lambda *a, **kw: pytest.fail("network forbidden"))
    base,q=comparison_input()
    identity=q.business_identity
    site="https://"+identity.normalized_domain+"/"
    source=next(s for s in q.evidence_input.sources if s.kind=="public_gbp")
    raw=source.payload.model_dump(mode="json")
    raw["record"]["fields"]["website_url"]={"state":"observed","value":site}
    source.payload=CustomerPublicGbpSnapshotV2.model_validate_json(canonical_json_bytes(raw))
    q.evidence_input.sources[q.evidence_input.sources.index(source)]=seal(source)
    base,q=prepare_reasons_input(*prepare_comparison_input(*reseal(base,q)))
    candidate=SimpleNamespace(website_url=site, public_gbp_url=str(identity.public_gbp_url), market=SimpleNamespace(country_code="US", display_name="Austin"),
        address=None, phone=source.payload.record.fields.phone.value, business_name="Demo")
    reserved = NOW - timedelta(minutes=collection_minutes)
    option,=branch_options(preflight_id=UUID(int=5),snapshot=SimpleNamespace(normalized_site_url=site,html="<html></html>"),
        signals=SimpleNamespace(phones=[]),candidates=[candidate],key="fixture",ttl_seconds=900,now=reserved,automatic=True)
    evidence=json.loads(base64.urlsafe_b64decode(option.evidence_token.split(".")[0]+"=="))
    assert evidence["auto_policy"]=="unique_cid_domain_v1"
    evidence["preflight_id"]=UUID(evidence["preflight_id"])
    evidence["receipt_source"]="automatic"
    data=dict(id=CONFIRMATION,revision=1,confirmation_checksum="sha256:"+"a"*64,confirmed_by=base.user_id,
        confirmed_at=reserved.isoformat().replace("+00:00","Z"),reason="automatic",operating_mode=None,customers_can_visit=False,evidence=evidence)
    with pytest.raises(ValueError):
        PinnedPreflightBranch(**{**data,"operating_mode":"service_area"})
    pin = PinnedPreflightBranch(**data)
    if collection_minutes:
        assert datetime.fromisoformat(evidence["expires_at"]) < NOW
        assert inherit_preflight_branch(base,q,pin)[0].identity_inheritance.branch == "needs_confirmation"
        for field, value in [("gbp_website_url","https://elsewhere.test/"), ("branch_ref","54321")]:
            stale = pin.model_copy(update={"evidence":pin.evidence.model_copy(update={field:value})})
            changed, _ = inherit_preflight_branch(base,q,stale,reservation_bound=True)
            assert changed.identity_inheritance.branch == "needs_confirmation"
    m,q=inherit_preflight_branch(base,q,pin,reservation_bound=bool(collection_minutes))
    assert m.identity_inheritance.branch=="retained" and m.identity_inheritance.operating_model!="retained"
    calls=[]
    class Provider:
        async def request(self,params,*,before_attempt,after_attempt):
            await before_attempt(0,"fixture")
            calls.append(params["engine"])
            await after_attempt(0,"fixture",None)
            if params["engine"]=="google_maps":
                return SimpleNamespace(payload={"place_results":{"cid":"12345","data_id":DATA_ID}})
            assert params["data_id"]==DATA_ID and params["sort_by"]=="newestFirst"
            return SimpleNamespace(response_checksum="sha256:"+"a"*64,payload={
                "search_parameters":{"data_id":DATA_ID,"sort_by":"newestFirst"},
                "search_metadata":{"status":"Success","created_at":NOW.isoformat()},
                "reviews":[dict(review_id=str(i),rating=5,iso_date=review(i).iso_date.isoformat(),
                    response={"snippet":"Thanks"}) for i in range(10)]})
    async with fakeredis.aioredis.FakeRedis() as redis:
        args=dict(job_id=m.job_id, snapshot=eligible_profile(m,q).payload,branch_ref=option.ref,
            checkpoints=JobCheckpoints(redis,prefix="auto",ttl_seconds=600),deadline_at=NOW+timedelta(minutes=10),
            cost_ledger=JobCostLedger(redis,prefix="auto",job_id=m.job_id,ttl_seconds=600,
                pricing=PricingCatalog(),job_created_at=NOW,clock=lambda:NOW))
        stage=CustomerGbpReviewsStage(Provider(),clock=lambda:NOW)
        collected=await stage.collect(**args)
        assert await stage.collect(**args)==collected and calls==["google_maps","google_maps_reviews"]
    m,q=bind_customer_review_sample(m,q,collected)
    metrics=build_public_capability_report(m,q).gbp_comparison.rows[0].metrics
    assert metrics["reviews_90d"].value==2
    assert metrics["latest_review"].value==review(0).iso_date.isoformat()
    assert (metrics["visible_replies"].numerator,metrics["visible_replies"].denominator)==(10,10)
