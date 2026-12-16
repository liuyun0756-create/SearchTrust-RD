from types import SimpleNamespace
from unittest.mock import patch

import pytest

from app.report_v22.capability_public import build_public_capability_report
from app.report_v22.customer_narrative import ProfileObservation, build_profile, compare_profile_metric, coverage_for
from app.report_v22.customer_report_version import promote_public_manifest
from app.report_v22.keyword_visibility import assess_bound_profile
from test_p1_08_local_entity_coverage import local_entity_input


def test_v24_can_replay_without_providers_and_does_not_upgrade_old_report_bytes():
    manifest, request = local_entity_input()
    legacy = promote_public_manifest(manifest)
    before = build_public_capability_report(legacy, request).model_dump_json()
    upgraded = promote_public_manifest(legacy, narrative=True)
    with patch("httpx.AsyncClient.send", side_effect=AssertionError("external provider called")) as provider:
        report = build_public_capability_report(upgraded, request)
    provider.assert_not_called()
    assert (report.schema_version, report.input_manifest.schema_version) == ("2.2.19", "v22_analysis_input_v14")
    assert report.customer_narrative
    assert report.customer_narrative.search_rows[0].maps.evidence_refs
    assert "address_guidance" not in report.customer_narrative.model_dump()
    assert build_public_capability_report(legacy, request).model_dump_json() == before


@pytest.mark.parametrize("extra_phone_state", [None, False])
def test_v24_uses_typed_website_for_branch_match_but_does_not_ignore_conflict(extra_phone_state):
    _, request = local_entity_input()
    from app.preflight_v22.gbp_identity import assess_candidate

    def inspect(request, record):
        assert isinstance(record.website_url, str)
        return assess_candidate(request, record).model_copy(update={"phone_match": extra_phone_state})

    with patch("app.preflight_v22.gbp_identity.assess_candidate", side_effect=inspect):
        result = assess_bound_profile(request, include_observed_url=True, strict_branch=True)
    assert bool(result) == (extra_phone_state is None)


@pytest.mark.parametrize("conflict", ["none", "keys", "values"])
def test_maps_profile_fallback_requires_the_same_branch_and_a_consistent_pair(conflict):
    manifest, request = local_entity_input()
    sources = {source.kind: source for source in request.evidence_input.sources}
    gbp = sources["public_gbp"].model_copy(deep=True)
    fields = gbp.payload.record.fields
    for name in ("rating", "review_count"):
        setattr(fields, name, getattr(fields, name).model_copy(update={"state": "not_returned", "value": None}))
    serp = sources["serp"].model_copy(deep=True)
    run = serp.payload.query_runs[0]
    keys = {key.kind: key.value for key in gbp.payload.record.observed_entity_keys}
    original = next(record for record in run.results if record.result_type == "maps")
    sample = original.model_copy(update={"rating": 5.0, "review_count": 10,
        **{f"provider_{kind}": value for kind, value in keys.items()}})
    if conflict == "keys":
        sample = sample.model_copy(update={"provider_cid": "999"})
    run.results = [sample]
    if conflict == "values":
        run.results.append(sample.model_copy(update={"review_count": 11}))
    for other in serp.payload.query_runs[1:]:
        other.results = []
    result = build_profile(manifest, gbp, serp, keys)
    if conflict == "none":
        assert (result.rating.value, result.review_count.value) == (5.0, 10)
        assert result.rating.value_source == "maps"
    else:
        assert result.rating is None and result.review_count is None


@pytest.mark.parametrize("count,missing_role,complete", [(4, False, False), (5, True, False), (5, False, True)])
def test_coverage_requires_five_successful_pages_and_each_applicable_type(count, missing_role, complete):
    pages = [
        SimpleNamespace(page_type="home" if index == 0 and not missing_role else "service_detail",
            deep_snapshot=SimpleNamespace(final_url=f"https://example.test/{index}"))
        for index in range(count)
    ]
    inventory = SimpleNamespace(pages=[], selected_pages=pages)
    paths = {f"/payload/selected_pages/{index}/deep_snapshot" for index in range(count)}
    result = coverage_for("discount", inventory, "/payload", paths)
    assert result.pages_checked == result.eligible_sample_pages == count
    assert result.scope_complete is complete


def test_page_one_names_require_a_bound_competitor_or_a_single_corroborated_maps_branch():
    from app.report_v22.customer_narrative import search_rows

    def result(kind, url, name, position, cid=None):
        return SimpleNamespace(result_type=kind, url=url, display_name=name, position=position,
                               provider_cid=cid, provider_place_id=None)

    absent = SimpleNamespace(status="not_detected", position=None, reason="first_page_absent", evidence_paths=[])
    visibility = SimpleNamespace(rows=[SimpleNamespace(query="Plumber Fresno", organic=absent, maps=absent, local_pack=absent)])
    records = [
        result("organic", "https://m.yelp.com/", "Yelp page", 1),
        result("organic", "https://peer.test/", "Peer title", 2),
        result("organic", "https://unknown.test/", "Unknown plumber", 3),
        result("organic", "https://thumbtack.com/", "Thumbtack results", 4),
        result("organic", "https://other.test/", "Ambiguous peer", 5),
        result("maps", "https://peer.test/", "Peer Plumbing", 2, "10"),
        result("maps", "https://other.test/", "First branch", 3, "11"),
        result("maps", "https://other.test/", "Second branch", 4, "12"),
    ]
    run = SimpleNamespace(results=records, maps_call=SimpleNamespace(status="succeeded"))
    serp = SimpleNamespace(payload=SimpleNamespace(query_runs=[run]), binding=SimpleNamespace(snapshot_id="snapshot"))
    row = search_rows(visibility, serp, [])[0]
    assert row.page_one_directories == ["Yelp", "Thumbtack"]
    assert row.page_one_peers == ["Peer Plumbing"]
    assert row.organic.evidence_refs == ["snapshot:/payload/query_runs/0/results/5/url"]


@pytest.mark.parametrize(
    "first_time, second_time, lower_bound, expected",
    [
        ("2026-12-15T00:00:00Z", "2026-12-15T23:59:59Z", False, [29, 569]),
        ("2026-12-15T00:00:00Z", "2026-12-16T00:00:00Z", False, [29, 569]),
        ("2026-12-15T00:00:00Z", "2026-12-16T00:00:01Z", False, []),
        ("2026-12-14T23:00:00Z", "2026-12-15T23:00:01Z", False, []),
        ("2026-12-15T00:00:00Z", "2026-12-15T00:00:01Z", True, []),
    ],
)
def test_maps_review_gap_requires_two_exact_profile_totals_within_one_24_hour_window(
    first_time, second_time, lower_bound, expected,
):
    profile = ProfileObservation(
        value=10, value_source="maps", observed_at="2026-12-15T00:00:00Z", evidence_ref="saved-maps:count",
    )

    def row(value, sampled_at, *, lower_bound=False):
        return {"metrics": {"review_count": {
            "status": "observed", "lower_bound": lower_bound, "value": value,
            "sampled_at": sampled_at, "source_refs": ["saved-profile:count"],
        }}}

    assert compare_profile_metric(
        profile, [row(29, first_time), row(569, second_time, lower_bound=lower_bound)], "review_count",
    ) == (expected, None)
