"""C–E: only saved pages, including negative and incomplete evidence."""

from types import SimpleNamespace as View

from pydantic import HttpUrl
import pytest

from app.local_rank_grid.action_models import GridAction, Omission, combine
from app.local_rank_grid.action_pages import SavedSite
from app.local_rank_grid.comparison_metrics import service_page
from app.local_rank_grid.comparison_profiles import source_of
from app.local_rank_grid.rivals import _SIGNALS
from grid_actions_helpers import LINK, NAME, ROOT, public_inputs
from test_v22_grid_metrics import source


@pytest.fixture
def saved():
    _, _, request = public_inputs()
    return next(s for s in request.evidence_input.sources if s.kind == "site"), request.evidence_input.context.target_market


def site(saved, targets=(), name=NAME):
    return SavedSite(saved[0], name=name, market=saved[1], target_pages=targets, confirmation=source("confirmation"))


def line(saved, query, key="plumbing"):
    observed = service_page(saved[0].payload, source_of(saved[0]), _SIGNALS[key])
    return View(query=query, business_line_id=key, selection_sources=[source()],
                main_rival=View(service_page=View(customer=observed)), closer_target=None)


def both(saved):
    return [line(saved, "drain cleaning"), line(saved, "furnace repair", "hvac")]


def detail(saved):
    return saved[0].payload.pages[1]


@pytest.mark.parametrize("query", ["plumber", "Plumbing", "Plumbing company", "HVAC company", "HVAC contractor"])
def test_industry_prefers_home_when_neither_describes_the_service(saved, query):
    title, heading, new = site(saved).edits(line(saved, query, "hvac" if "HVAC" in query else "plumbing"))
    assert title.where == ROOT + " → title" and heading.where == ROOT + " → H1"
    assert title.change_to == query.title().replace("Hvac", "HVAC") + " in Austin, TX | " + NAME
    assert new.reason == "not_applicable"


def test_industry_prefers_service_page_already_mentioning_the_term_or_unique_confirmed_page(saved):
    detail(saved).h1 = "Our PLUMBING team"
    query = line(saved, "plumber")
    title, h1, _ = site(saved).edits(query)
    assert title.where == LINK + " → title" and h1.reason == "no_gap"
    saved[0].payload.pages[0].title = "Plumbers"
    assert site(saved).edits(query)[1].where == ROOT + " → H1"
    assert site(saved, [LINK]).edits(query)[0].where == LINK + " → title"


def test_confirmed_single_matching_target_overrides_selected_service_page(saved):
    page = saved[0].payload.pages[2]
    page.h1 = "Drain Cleaning"
    query = line(saved, "drain cleaning")
    assert site(saved).edits(query)[0].where == LINK + " → title"
    assert site(saved, [ROOT, page.url]).edits(query)[0].where == str(page.url) + " → title"
    assert site(saved, [LINK, page.url]).edits(query)[0].where == LINK + " → title"
    assert site(saved, [ROOT + "drain-cleaning-special/"]).edits(query)[0].reason == "not_checked"


def test_specific_query_never_rewrites_the_homepage_and_new_page_is_scoped(saved):
    saved[0].payload.pages[0].h1 = "Furnace repair"
    title, heading, new = site(saved, [ROOT]).edits(both(saved)[1])
    assert title.reason == heading.reason == "not_checked"
    assert new.kind == "new_service_page" and new.readiness == "needs_confirmation"
    assert new.current == "No page for furnace repair was found among the 6 pages checked."
    for phrase in ("Title: Furnace Repair in Austin, TX | " + NAME, "H1: Furnace Repair in Austin, TX",
                   "what the service includes", "areas served", "how to book", "genuine photos"):
        assert phrase in new.change_to
    assert not any(word in new.change_to.lower() for word in ("warranty", "price", "certified", "response time"))


@pytest.mark.parametrize("title,heading,missing", [
    ("HEATING REPAIRS", "Furnace Repair", None), ("Furnaces repaired", "heating repairs", "page_title"),
    ("Furnace repairs", "Service center", "page_h1"), ("Experts in Heating Repair", "Furnace Repairs", None),
])
def test_service_alias_plurals_and_absent_city_alone_are_not_gaps(saved, title, heading, missing):
    p = detail(saved)
    p.title, p.h1 = title, heading
    edits = site(saved).edits(both(saved)[1])
    assert [e.kind for e in edits if isinstance(e, GridAction)] == ([missing] if missing else [])
    assert all(e.reason == "no_gap" for e in edits if isinstance(e, Omission))


@pytest.mark.parametrize("city", ["Solutions in Round Rock", "Dallas, TX | Services", "Solutions in Austin, MN"])
def test_protect_other_city_landing_pages(saved, city):
    detail(saved).title = city
    title, h1, _ = site(saved).edits(both(saved)[0])
    assert title.reason == h1.reason == "other_location_page"


@pytest.mark.parametrize("title", ["Solutions in Austin TX", "Solutions in Austin, TX", "Austin, TX | Services"])
def test_same_market_is_not_another_location(saved, title):
    detail(saved).title = title
    assert site(saved).edits(both(saved)[0])[0].current == title


@pytest.mark.parametrize("field,value", [
    ("title", None), ("h1", None), ("meta_robots", ["NOINDEX, follow"]), ("meta_robots", ["none"]),
    ("canonical_url", None), ("canonical_url", HttpUrl(ROOT)), ("status_code", 403),
    ("check_status", "failed"), ("content_type", "application/pdf"),
])
def test_page_requires_success_self_canonical_indexable_title_and_h1(saved, field, value):
    setattr(detail(saved), field, value)
    title, h1, _ = site(saved, [LINK]).edits(both(saved)[0])
    assert title.reason == h1.reason == "not_checked"


def test_empty_is_different_from_unobserved_and_special_characters_are_not_templates(saved):
    name = 'Copper <Finch> & Sons "{quote}" | $cash %s *North*'
    detail(saved).title, detail(saved).h1 = "A | B <{data}> & C %s", ""
    title, h1, _ = site(saved, name=name).edits(both(saved)[0])
    assert title.current == "A | B <{data}> & C %s" and h1.current == "empty"
    assert title.change_to == "Drain Cleaning in Austin, TX | " + name
    assert title.internal_notes == ["may be shortened in search results"]
    assert not h1.internal_notes


@pytest.mark.parametrize("field,value,location", [("city", None, ""), ("region", None, ""),
                                                   ("region", "Texas", " in Austin, TX")])
def test_use_only_confirmed_city_and_state(saved, field, value, location):
    setattr(saved[1], field, value)
    title, heading, _ = site(saved).edits(both(saved)[0])
    assert heading.change_to == "Drain Cleaning" + location
    assert title.change_to == heading.change_to + " | " + NAME


def test_two_targets_cannot_overwrite_the_same_title_or_heading(saved):
    first, second = line(saved, "plumber"), line(saved, "HVAC contractor", "hvac")
    pages = site(saved)
    items = [*pages.edits(second), *pages.edits(first)]
    actions, _ = combine(items)
    assert [a.kind for a in actions] == ["page_title", "page_h1"] * 2
    assert all(a.readiness == "internal_only" and a.reason == "conflicting_targets" for a in actions)
    assert items[0].readiness == "needs_confirmation"
    first.query = "HVAC contractor"
    merged, _ = combine([*pages.edits(second), *pages.edits(first)])
    assert len(merged) == 2
    assert all(a.readiness == "needs_confirmation" and a.business_lines == ["hvac", "plumbing"] for a in merged)


@pytest.mark.parametrize("failure", ["too_few", "failed", "http_error", "truncated", "at_limit", "limited_sitemap"])
def test_missing_page_requires_complete_untruncated_discovery(saved, failure):
    inventory = saved[0].payload
    if failure == "too_few":
        inventory.pages = inventory.pages[:4]
        inventory.discovered_url_count = inventory.structurally_checked_count = 4
    elif failure == "failed":
        inventory.pages[-1].check_status = "failed"
        inventory.structurally_checked_count -= 1
    elif failure == "http_error":
        inventory.pages[-1].status_code = 500
    elif failure == "truncated":
        inventory.pages[-1] = inventory.pages[-1].model_copy(update={"structural_truncated": True})
    elif failure == "at_limit":
        inventory.discovery_limit = inventory.discovered_url_count
    else:
        inventory.limitations.append("sitemap_page_limit_reached")
    new = site(saved).edits(both(saved)[1])[-1]
    assert isinstance(new, Omission) and new.reason == "site_not_fully_checked" and new.readiness == "internal_only"


def test_exactly_five_pages_and_no_comparison_result(saved):
    inventory = saved[0].payload
    inventory.pages.pop()
    inventory.discovered_url_count = inventory.structurally_checked_count = 5
    furnace = both(saved)[1]
    assert "5 pages checked" in site(saved).edits(furnace)[-1].current
    furnace.main_rival = None
    assert site(saved).edits(furnace)[-1].reason == "not_checked"


@pytest.mark.parametrize("status", [404, 410])
def test_profile_link_to_an_observed_gone_page(saved, status):
    detail(saved).status_code = status
    action = site(saved).profile_link(both(saved)[:1], LINK, source())
    assert action.current == LINK and action.readiness == "needs_confirmation"
    assert action.change_to == f"Set the website link to the homepage: {ROOT}"
    assert f"HTTP {status}" in action.basis[0].fact


@pytest.mark.parametrize("status", [403, 429, 500, 503, None])
def test_profile_link_not_known_to_be_broken(saved, status):
    page = detail(saved)
    page.status_code = status
    if status is None:
        page.check_status, page.error_code = "failed", "timeout"
    assert site(saved).profile_link(both(saved), LINK, source()).reason == "not_checked"


def test_home_link_single_line_shared_inner_page_and_only_one_service(saved):
    pages, lines = site(saved), both(saved)
    assert pages.profile_link(lines, ROOT, source()).reason == "no_gap"
    assert pages.profile_link(lines, ROOT + "unknown/", source()).reason == "not_checked"
    assert pages.profile_link(lines, LINK + "?different=page", source()).reason == "not_checked"
    assert pages.profile_link(lines[:1], LINK, source()).reason == "no_gap"
    action = pages.profile_link(lines, LINK, source())
    assert action.readiness == "needs_confirmation" and action.current == LINK
    assert ROOT in action.change_to and "what visitors see" in action.change_to
    detail(saved).h1 = "Furnace repair and drain cleaning"
    assert pages.profile_link(lines, LINK, source()).reason == "no_gap"


def test_no_successful_homepage_no_link_suggestion_even_on_404(saved):
    saved[0].payload.pages[0].status_code = 502
    detail(saved).status_code = 404
    assert site(saved).profile_link(both(saved), LINK, source()).reason == "not_checked"
