"""F: do not reinterpret phone numbers or schedules."""

import pytest

from app.local_rank_grid.action_contacts import contact_edits
from app.local_rank_grid.action_models import GridAction, Omission
from app.report_v22.opening_hours import inspect_hours
from app.report_v22.site_gbp_comparators import compare_phones
from grid_actions_helpers import PROFILE, ROOT, public_inputs


HOLIDAY = "Closed (New Year's Day hours)"


def contacts(**overrides):
    _, _, request = public_inputs(**overrides)
    sources = {s.kind: s for s in request.evidence_input.sources}
    return request, list(contact_edits(request, ["hvac", "plumbing"], sources["site"], sources["public_gbp"]))


def test_mismatches_are_two_sided_anchored_and_neutral():
    _, (phone, hours) = contacts()
    assert phone.kind == "phone_mismatch" and hours.kind == "hours_mismatch"
    assert "(512) 555-0101" in phone.current and "+1 512 555 0100" in phone.current
    assert "Monday-Friday 8 AM-5 PM" in hours.current and "friday: 9 AM-6 PM" in hours.current
    for item in (phone, hours):
        assert item.change_to == "Confirm which value is correct, then use it in both places."
        assert item.readiness == "needs_confirmation" and item.business_lines == ["hvac", "plumbing"]
        assert ROOT in item.current and PROFILE in item.current and "?cid=" not in item.current
        refs = item.basis[0].sources
        assert {s.source for s in refs} == {"site", "public_gbp"}
        assert all(s.collected_at.tzinfo for s in refs)
        assert any(s.path == "/payload/selected_pages/0/deep_snapshot/html" for s in refs)


@pytest.mark.parametrize("options", [
    dict(phone=["(512) 555-0111", "512-555-0100"]), dict(phone="512.555.0100"),
    dict(phone="(512) 555-0100 ext. 4"), dict(phone="(512) 555-0100 ext. 4", google_phone="+1 512 555 0100 x4"),
    dict(extra='<a href="tel:+15125550100">Office</a>'),
])
def test_one_match_including_dial_links_formatting_and_extensions_vetoes_change(options):
    _, (phone, _) = contacts(**options)
    assert isinstance(phone, Omission) and phone.reason == "no_gap"


def test_different_known_extensions_follow_the_existing_comparator():
    left, right = "(512) 555-0100 ext. 4", "+1 512 555 0100 x3"
    assert compare_phones(left, right, "US").state == "mismatch"
    _, (phone, _) = contacts(phone=left, google_phone=right)
    assert isinstance(phone, GridAction) and left in phone.current and right in phone.current


@pytest.mark.parametrize("options", [dict(phone=None), dict(google_phone=None)])
def test_missing_phone_number_is_not_a_mismatch(options):
    _, (phone, _) = contacts(**options)
    assert phone.reason == "not_checked"


@pytest.mark.parametrize("options", [
    dict(google_hours={"friday": HOLIDAY}), dict(google_hours={"friday": HOLIDAY, "monday": "9 AM-6 PM"}),
    dict(hours=f"Friday: {HOLIDAY}"),
])
def test_existing_report_and_projection_do_not_misread_new_year_hours(options):
    request, (_, hours) = contacts(**options)
    existing = inspect_hours(request, schema_vocab=True, html5_attributes=True)
    assert existing["state"] == "not_checked" and existing["compared_days"] == []
    assert isinstance(hours, Omission) and hours.reason == "not_checked"


def test_matching_hours_on_compared_days_and_cid_only_profile_url():
    _, (phone, hours) = contacts(profile="https://maps.google.com/", hours="Monday-Friday 9 AM-6 PM")
    assert hours.reason == "no_gap"
    assert "https://maps.google.com/ (profile ID omitted)" in phone.current
    assert "12345" not in phone.current
