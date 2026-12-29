"""B: count leading branches independently of the selected competitor panel."""

from collections import Counter
import json
from pathlib import Path
from types import SimpleNamespace as View

import pytest

from app.core.config import settings
from app.local_rank_grid.action_categories import (
    COOLING, HEATING, PLUMBING, allowed_categories, category_actions, support,
)
from app.local_rank_grid.action_models import GridAction, Omission
from app.local_rank_grid.comparison_metrics import observed
from app.local_rank_grid.identity import google_ids
from app.local_rank_grid.provenance import grid_source
from test_v22_grid_comparison import compute
from test_v22_grid_distance import CENTER, CUSTOMER, make_grid
from test_v22_grid_metrics import source


def test_patriot_all_leaders_not_only_the_main_or_selected_rivals(monkeypatch):
    monkeypatch.setattr(settings, "V22_LOCAL_GRID_ENABLED", True)
    # Only allow-listed memberships, keyed to previously anonymized branch aliases.
    aliases = json.loads((Path(__file__).parent / "fixtures/local_rank_grid/patriot-category-aliases.json").read_text())

    def populate(data, _):
        for row in data:
            number = 3 if row["cid"] == CENTER.customer.cid else int(row["cid"]) - 100000
            row["types"] = [k for k, ids in aliases.items() if number in ids] or [row["type"]]

    grid = make_grid("P", "H", change=populate)
    comparison = compute(grid)
    results = {}
    for i, line in enumerate(grid.businesses):
        saved = next(b for b in comparison.businesses if b.business_line_id == line.business_line_id)
        current = saved.main_rival.categories.customer
        assert current.value == ["HVAC contractor", "Plumber"]
        results[line.business_line_id] = category_actions(line, saved, current, CUSTOMER["title"],
                                                          grid_source(grid).at(f"/businesses/{i}"))
    for action, (label, count) in zip(results["hvac"], [("Furnace repair service", 13),
                                                       ("Heating contractor", 20)], strict=True):
        assert action.readiness == "needs_confirmation"
        assert action.change_to == f'Add "{label}" as an additional category. Leave the primary category as it is.'
        assert action.basis[0].fact == (
            f"{count} of the 34 local businesses ahead of {CUSTOMER['title']} list it. "
            "National Furnace & Air Conditioning, the main rival, does not.")
        assert "primary" not in action.current and "what the business is" in action.confirm_first
    skipped, = results["plumbing"]
    assert isinstance(skipped, Omission) and skipped.reason == "insufficient_support"
    assert any(f.fact.startswith("Drainage service: 3 of the 29 ") for f in skipped.basis)


@pytest.mark.parametrize("query,allowed", [
    ("plumbing company", PLUMBING), ("drain cleaning", PLUMBING), ("water heater repair", PLUMBING),
    ("FURNACE repair", HEATING), ("boiler maintenance", HEATING), ("heat-pump repairs", HEATING),
    ("Heating", HEATING), ("ac repairs", COOLING), ("air conditioning", COOLING), ("cooling", COOLING),
    ("HVAC contractor", HEATING + COOLING[:2]), ("heating & AC", HEATING + COOLING[:2]),
    ("heating and cooling", HEATING + COOLING[:2]), ("duct cleaning", ()), ("vacuum repair", ()),
    ("ACme renovations", ()), ("contractor", ()),
])
def test_query_scoping_does_not_use_catalog_signals_or_ac_substrings(query, allowed):
    assert allowed_categories(query) == allowed


def listing(index, *categories, locality="local", **ids):
    identity = google_ids(ids or {"cid": str(index)})
    return View(**identity.model_dump(), tokens=identity.tokens, rank=index, name="Same name",
                locality=locality, categories=list(categories))


def point(rows, rank=None, qualified=True):
    return View(listings=rows, local_rank=rank, qualified=qualified)


def line(*points, query="furnace repair"):
    return View(business_line_id="hvac", query=query, points=points, qualified_points=sum(p.qualified for p in points))


def proposals(service, current=("HVAC contractor",)):
    return category_actions(service, View(main_rival=None), observed(list(current) or None, source("grid")),
                            "Fictional", source("grid"))


def test_id_union_and_qualification_not_raw_appearance_count():
    heat, repair, _ = HEATING
    repeated = listing(1, heat, repair, cid="9", place_id="fake-one")
    outside = listing(2, heat, locality="remote")
    other = listing(3, heat, locality="unknown")
    second = [listing(1, heat, place_id="fake-one"), listing(2, heat, data_id="0x1:0x9"),
              listing(3, repair, cid="12"), listing(4, repair, cid="13", data_id="0xa:0xe"),
              listing(5, repair, cid=None)]
    test = line(point([repeated, outside, other, listing(4, repair)], 3),
                point([repeated], 2), point(second), point([listing(5, heat)], 1),
                point([listing(6, heat)], qualified=False))
    # Unknown coordinates are non-remote. No IDs, conflicting IDs and non-leaders cannot add votes.
    assert support(test) == (3, Counter({"heating contractor": 2, "furnace repair service": 2}))


@pytest.mark.parametrize("count,total,passes", [(3, 9, True), (3, 4, True), (3, 10, False), (2, 3, False)])
def test_both_minimums_even_when_the_same_branches_repeat(count, total, passes):
    rows = [listing(i, HEATING[0] if i <= count else "Furnace store") for i in range(1, total + 1)]
    action, = proposals(line(*[point(rows) for _ in range(9)]))
    if passes:
        assert isinstance(action, GridAction)
        assert action.basis[0].fact.startswith(f"{count} of the {total} ")
    else:
        assert action.reason == "insufficient_support"


def test_whitelist_missing_categories_and_no_eligible_points():
    rows = [listing(i, "Heating equipment supplier", "Furnace store") for i in range(1, 8)]
    assert proposals(line(point(rows)))[0].reason == "insufficient_support"
    assert proposals(line(point(rows)), ())[0].reason == "not_checked"
    assert proposals(line(point(rows)), HEATING)[0].reason == "no_gap"
    assert proposals(line(point(rows, 1)))[0].reason == "no_gap"
    assert proposals(line(point(rows, qualified=False)))[0].reason == "not_checked"
    assert proposals(line(point(rows), query="duct cleaning"))[0].reason == "not_applicable"


def test_term_overlap_beats_support_then_alphabetical_limit_two():
    rows = [listing(i, *HEATING, *COOLING[:2]) for i in range(1, 5)]
    rows.append(listing(5, HEATING[0]))
    actions = proposals(line(point(rows), query="HVAC contractor"), current=["Plumber"])
    assert [a.change_to.split('"')[1] for a in actions] == ["Heating contractor", "Air conditioning contractor"]
    actions = proposals(line(point(rows), query="Furnace repairs"), current=["Plumber"])
    assert [a.change_to.split('"')[1] for a in actions] == ["Furnace repair service", "Heating contractor"]
