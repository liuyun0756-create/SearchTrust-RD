"""Metric-level checks with no review content, web or clock dependency."""

from datetime import timedelta
from types import SimpleNamespace
from uuid import UUID

import pytest

from app.collectors.site_inventory_models import InventoryPageRecordV2
from app.competitors_v22.models import PublicReviewRecord
from app.local_rank_grid.comparison_metrics import (
    categories, compare, compare_categories, daily_hours, numeric, observed, profile_link,
    review_observations, review_order, service_page,
)
from app.local_rank_grid.comparison_models import ReviewWindow
from app.local_rank_grid.provenance import Source
from app.local_rank_grid.rivals import _SIGNALS
from app.report_v22.customer_review_sample import CustomerReviewSample
from app.report_v22.opening_hours import DAYS
from test_v22_competitor_models import NOW


def source(kind="grid", shift=timedelta()):
    return Source(source=kind, snapshot_id=UUID(int=12), path="/payload", collected_at=NOW + shift)


def test_category_sets_are_unordered_case_insensitive_and_line_specific():
    a = observed(categories(["HVAC Contractor", "Plumber", "PLUMBER"]), source())
    b = observed(categories(["plumber", "hvac contractor"]), source())
    result = compare_categories(a, b, _SIGNALS["hvac"])
    assert result.result == "equal" and result.rival_only == []
    extra = observed(categories(["Bathroom remodeler", "plumber", "Heating contractor"]), source())
    pair = compare_categories(a, extra, _SIGNALS["hvac"])
    assert [(m.category, m.relevance) for m in pair.rival_only] == [
        ("Bathroom remodeler", "other"), ("Heating contractor", "relevant")]
    assert all(m.relevance == "other" for m in compare_categories(a, extra, _SIGNALS["plumbing"]).rival_only)
    for left, right in [(a, []), ([], b)]:
        missing = observed(categories([]), source())
        pair = compare_categories(left or missing, right or missing, _SIGNALS["hvac"])
        assert pair.result == "not_checked" and pair.rival_only is None


@pytest.mark.parametrize("shift,expected", [
    (timedelta(hours=24), "rival_higher"), (-timedelta(hours=24), "rival_higher"),
    (timedelta(hours=24, microseconds=1), "comparison_time_gap"),
    (-timedelta(hours=24, microseconds=1), "comparison_time_gap"),
])
def test_per_item_gap_threshold(shift, expected):
    other = source("competitor", shift)
    pair = compare(observed(0, source()), observed(1, other), numeric)
    assert pair.result == expected and pair.rival.source == other
    a, b = observed(["Plumber"], source()), observed(["HVAC"], other)
    if expected == "comparison_time_gap":
        assert compare_categories(a, b, ["hvac"]).rival_only is None


@pytest.mark.parametrize("value,expected", [
    ("Open 24 hours (New Year's Eve might affect these hours)", "open_24_hours"),
    ("Closed (New Year's Day hours)", None), ("8 AM-6 PM (New Year's Eve hours)", None),
    ("Closed", "closed"), ("24/7", "open_24_hours"), ("00:00–24:00", "open_24_hours"),
    ("8 AM–5 PM", "08:00-17:00"), ("08:00 - 17:00", "08:00-17:00"),
    ("8 a.m. to 5 p.m.", "08:00-17:00"), ("8 AM–12 AM", "08:00-24:00"),
    ("09:00–12:00, 1 PM–5 PM", "09:00-12:00, 13:00-17:00"),
    ("9 AM–10 AM (by appointment)", None), ("25:00-28:00", None),
])
def test_weekly_hours_are_conservative_and_format_neutral(value, expected):
    days = daily_hours(observed([{"friday": value}], source()))
    assert list(days) == list(DAYS)
    assert days["friday"].value == expected
    assert days["friday"].status == ("observed" if expected else "not_checked")
    assert all(days[d].status == "not_checked" for d in DAYS if d != "friday")


def test_all_day_one_missing_and_conflicting_days():
    left = daily_hours(observed({day: "Open 24 hours" for day in DAYS}, source()))
    right = daily_hours(observed([{day: "24/7"} for day in DAYS[:-1]], source()))
    assert all(left[d].value == right[d].value == "open_24_hours" for d in DAYS[:-1])
    assert compare(left["sunday"], right["sunday"]).result == "not_checked"
    conflict = observed([{"sunday": "Closed"}, {"sunday": "24 hours"}], source())
    assert daily_hours(conflict)["sunday"].status == "not_checked"


def customer_sample(exact=True):
    return CustomerReviewSample(
        branch_ref="fixture", data_id="0x1:0x2", completed_at=NOW, sampled_at=NOW,
        pages=[dict(sampled_at=NOW, response_checksum="sha256:" + "f" * 64,
                    sort_verified=True, has_next=False, returned=3)],
        reviews=[dict(id=f"{i:064x}", provider_id=True, iso_date=NOW - timedelta(days=d),
                      reply_state=reply) for i, (d, reply) in enumerate([
                          (1, "visible"), (90, "not_visible"), (91, "unknown")])],
        invalid_records=0, discarded_recent_or_invalid=not exact, stop="natural_end",
    )


def review(index, when=NOW):
    return PublicReviewRecord(
        review_record_id=f"rv_{index:016d}", provider_review_id=str(index), rating=4.5, iso_date=when,
        owner_response_text="not for output" if index % 2 else None, text="private review",
        source="google_maps_reviews", collected_at=when, request_record_id=f"req_{index:016d}",
    )


@pytest.mark.parametrize("exact", [True, False])
def test_window_bounds_are_not_counts_or_overall_reply_rates(exact):
    ours, replies = review_observations(customer_sample(exact), source("public_gbp"), customer=True)
    assert (ours.value.count, ours.value.lower_bound) == (2, not exact)
    assert replies.value.model_dump() == dict(visible_replies=1, sample_size=3, unknown=1)
    rows = [review(i) for i in range(24)] + [review(0)]
    theirs, responses = review_observations(rows, source("competitor"), customer=False)
    assert theirs.value.display == "at least 24" and theirs.value.lower_bound
    assert responses.value.model_dump() == dict(visible_replies=12, sample_size=24, unknown=0)
    assert "private review" not in responses.model_dump_json() and "rate" not in responses.model_dump_json()
    assert compare(ours, theirs, review_order).result == ("rival_higher" if exact else "inconclusive")
    late, late_replies = review_observations([review(1, NOW + timedelta(hours=25))], source("competitor"), customer=False)
    assert compare(ours, late, review_order).result == compare(replies, late_replies).result == "comparison_time_gap"


@pytest.mark.parametrize("left,bound_a,right,bound_b,result", [
    (1, True, 30, True, "inconclusive"), (25, False, 24, True, "inconclusive"),
    (24, False, 24, True, "inconclusive"), (24, True, 25, False, "inconclusive"),
    (24, True, 23, False, "rival_lower"), (23, False, 24, True, "rival_higher"),
    (24, False, 24, False, "equal"),
])
def test_only_provable_order(left, bound_a, right, bound_b, result):
    def count(n, bound):
        return ReviewWindow(count=n, lower_bound=bound, display=("at least " if bound else "") + str(n))
    assert review_order(count(left, bound_a), count(right, bound_b)) == result


@pytest.mark.parametrize("customer", [True, False])
def test_missing_reviews_are_not_zero(customer):
    counts, replies = review_observations(None, source(), customer=customer)
    assert counts.value is replies.value is None and counts.status == replies.status == "not_collected"


def page(path, title=None, heading=None, kind="other", **changes):
    url = "https://test.invalid" + path
    return InventoryPageRecordV2.model_validate(dict(
        url=url, final_url=url, title=title, h1=heading, page_type=kind, discovery_sources=["seed"], crawl_depth=0,
        status_code=200, check_status="checked", content_type="text/html; charset=utf-8",
    ) | changes)


def choose(*pages):
    inventory = SimpleNamespace(pages=pages, completed_at=NOW, discovery_limit=500)
    return service_page(inventory, source("site"), _SIGNALS["plumbing"])


def test_profile_link_never_carries_domain_parameters_or_fragment():
    assert profile_link("https://test.invalid?cid=1234").model_dump() == dict(page="homepage", path="/")
    assert profile_link("https://test.invalid/plumbing/?id=1#here").model_dump() == dict(
        page="inner_page", path="/plumbing/")
    assert profile_link(None) is None


def test_unavailable_and_partial_inventory_are_distinct():
    assert service_page(None, source("competitor"), ["plumbing"]).status == "not_collected"
    checked = choose(page("/", "Plumber", kind="home"), page("/about"), page("/index.html", "Plumbing"),
                     page("/plumbing-hidden", meta_robots=["follow, NOINDEX"]),
                     page("/plumbing-pdf", content_type="application/pdf"),
                     page("/plumbing-redirect", status_code=301), page("/plumbing-error", status_code=404),
                     page("/plumbing-truncated", structural_truncated=True),
                     page("/plumbing", check_status="failed", error_code="page_timeout"))
    assert checked.value.status == "not_found_in_checked_pages" and checked.value.checked_pages == 3
    assert checked.value.path is checked.value.title is checked.value.h1 is None


def test_service_type_then_match_count_then_url_is_stable():
    pages = [page("/plumbing", "Plumbing", "Plumber"), page("/aaa", "Plumber", kind="service_index"),
             page("/plumbing-2", heading="Plumber", kind="service_detail"),
             page("/plumbing-1?tracking=removed", heading="Plumber", kind="service_detail")]
    for ordered in [pages, list(reversed(pages))]:
        result = choose(*ordered)
        assert result.value.path == "/plumbing-1" and result.value.h1 == "Plumber"
        assert ordered[int(result.source.path.split("/")[-1])].h1 == "Plumber"
    assert choose(page("/drain-cleaning")).value.status == "found"
    assert choose(page("/other", "Local plumbing")).value.title == "Local plumbing"


def test_an_archive_or_repeated_brand_suffix_is_not_a_service_offer():
    result = choose(page("/careers", "Join the team - Sample Plumbing"),
                    page("/apply", "Apply now - Sample Plumbing"),
                    page("/category/plumbing/", "Plumbing Archives | Example", kind="service_detail"))
    assert result.value.status == "not_found_in_checked_pages" and result.value.checked_pages == 3
