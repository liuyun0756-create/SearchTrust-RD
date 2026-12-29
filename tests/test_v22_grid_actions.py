"""Private end-to-end plan, comparison receipts, coverage and review policy."""

from copy import deepcopy
from datetime import timedelta
import re
from typing import get_args
from uuid import UUID

from pydantic import ValidationError
import pytest

from app.core.config import settings
from app.jobs_v22.digest import canonical_json_bytes, request_digest
from app.local_rank_grid.action_content import display_url, safe_text
from app.local_rank_grid.action_models import GridAction, Kind, LocalGridActions, Omission
from app.local_rank_grid.action_reviews import review_program
from app.local_rank_grid.actions import build_local_grid_actions
from app.local_rank_grid.comparison_metrics import compare, observed, review_order
from app.local_rank_grid.comparison_models import ReviewWindow
from app.local_rank_grid.manifest import archive_grid
from grid_actions_helpers import NAME, fictional_plan, frozen
from test_v22_grid_metrics import source


@pytest.fixture(scope="module")
def inputs():
    return frozen()


def test_fictional_full_plan_is_repeatable_ordered_and_has_only_frozen_evidence(inputs):
    before = [canonical_json_bytes(v) for v in inputs.values()]
    plan = build_local_grid_actions(**inputs)
    assert plan.schema_version == "local_grid_actions_v1"
    raw = canonical_json_bytes(plan)
    assert raw == canonical_json_bytes(build_local_grid_actions(**inputs))
    assert before == [canonical_json_bytes(v) for v in inputs.values()]
    assert plan == LocalGridActions.model_validate_json(raw)
    assert plan.comparison_checksum == request_digest(inputs["comparison"])
    assert plan.report_input_checksum == inputs["manifest"].input_checksum
    assert plan.local_rank_grid_snapshot == inputs["grid"].reference()
    assert [a.kind for a in plan.actions] == list(get_args(Kind))
    assert all(a.readiness == "needs_confirmation" for a in plan.actions[:-1])
    assert all(a.business_lines == ["hvac", "plumbing"] for a in [*plan.actions[:3], plan.actions[-1]])
    assert [b.lost_points for b in plan.businesses] == [9, 9]
    for item in plan.actions:
        assert all([item.where, item.current, item.change_to, item.check_after, item.basis])
        for fact in item.basis:
            assert fact.fact and fact.sources and all(s.collected_at.tzinfo and s.path for s in fact.sources)
    assert all(o.reason and o.readiness == "internal_only" for o in plan.omissions)
    assert set(p.source_kind for p in plan.source_snapshots) == {"serp", "site", "competitor", "public_gbp"}
    assert "the main rival, does." in plan.actions[3].basis[0].fact
    assert NAME in raw.decode() and "Example hvac" not in raw.decode()
    assert not re.search(rb'\byou\b|"(?:cid|coordinates|listings|raw|latitude|longitude|data_id|place_id)"'
                         rb'|12345\b|fixture-customer-place|30\.2672|97\.7431|expected rank|revenue|guarantee'
                         rb'|phone volume|ranking|gsc|ga4', raw, re.I)


def test_more_lost_points_first_then_line_id_even_for_shared_edits():
    plan = fictional_plan(first_on="hvac")
    assert [(b.business_line_id, b.lost_points) for b in plan.businesses] == [("plumbing", 9), ("hvac", 8)]
    assert plan.actions[0].business_lines == plan.actions[-1].business_lines == ["plumbing", "hvac"]
    assert plan.actions[-1].basis[0].business_line_id == "plumbing"


@pytest.mark.parametrize("field", ["comparison", "comparison_receipt", "comparison_pin", "snapshot",
                                   "snapshot_id", "body", "source_receipt", "source_time", "source_match",
                                   "manifest", "business", "query", "customer_id", "duplicate_source"])
def test_unbound_inputs_do_not_emit_even_a_partial_plan(inputs, field):
    data = deepcopy(inputs)
    comparison, grid = data["comparison"], data["grid"]
    manifest, public = data["manifest"], data["public_input"]
    saved = public.evidence_input.sources[0]
    wrong = "sha256:" + "a" * 64
    if field == "comparison":
        comparison.businesses[0].main_rival.name = "Unverified replacement"
    elif field == "comparison_receipt":
        data["comparison_checksum"] = wrong
    elif field == "comparison_pin":
        comparison.businesses[0].main_rival.rating.customer.source.snapshot_id = UUID(int=7)
        data["comparison_checksum"] = request_digest(comparison)
    elif field == "snapshot":
        grid.businesses[0].points[0].listings[0].categories = []
    elif field == "snapshot_id":
        grid.snapshot_id = UUID(int=1)
    elif field == "body":
        saved.payload.pages[0].title = "Unbound"
    elif field == "source_receipt":
        saved.binding.payload_checksum = wrong
    elif field == "source_time":
        saved.binding.fetched_at += timedelta(minutes=1)
    elif field == "source_match":
        saved.binding.identity_match_status = "mismatched"
    elif field == "manifest":
        manifest.snapshots[0].payload_checksum = wrong
    elif field == "business":
        public.business_identity.business_name = "Substituted"
    elif field == "query":
        comparison.businesses[0].query = "replaced service"
        data["comparison_checksum"] = request_digest(comparison)
    elif field == "customer_id":
        public.evidence_input.sources.clear()
        public.business_identity.public_gbp_url = None
    else:
        public.evidence_input.sources.append(saved)
    assert build_local_grid_actions(**data) is None


def test_receipts_without_website_bytes_cannot_invent_website_or_contacts(inputs):
    data = deepcopy(inputs)
    data["public_input"].evidence_input.sources.clear()
    plan = build_local_grid_actions(**data)
    assert [a.kind for a in plan.actions] == ["google_category", "review_program"]
    for kind in ("phone_mismatch", "hours_mismatch", "profile_link", "page_title", "page_h1", "new_service_page"):
        assert {line for o in plan.omissions if o.kind == kind and o.reason == "not_checked"
                for line in o.business_lines} == {"hvac", "plumbing"}


@pytest.mark.parametrize("invalid", [dict(current="not_checked"), dict(change_to=None), dict(change_to=""),
                                     dict(readiness="ready"), dict(confirm_first=None)])
def test_action_model_does_not_publish_unverified_or_unconfirmed_edits(inputs, invalid):
    fields = build_local_grid_actions(**inputs).actions[0].model_dump()
    with pytest.raises(ValidationError):
        GridAction.model_validate({**fields, **invalid})
    internal = GridAction.model_validate({**fields, "current": "not_checked", "change_to": None,
                                          "readiness": "internal_only", "reason": "not_checked"})
    assert internal.readiness == "internal_only"


def test_action_model_rejects_missing_reasons_or_unbound_fact_sources(inputs):
    plan = build_local_grid_actions(**inputs)
    with pytest.raises(ValidationError):
        LocalGridActions.model_validate_json(plan.model_copy(update={"omissions": []}).model_dump_json())
    plan.actions[0].basis[0].sources[0].snapshot_id = UUID(int=16)
    with pytest.raises(ValidationError):
        LocalGridActions.model_validate_json(plan.model_dump_json())


def test_review_program_only_once_neutral_and_ongoing(inputs):
    action = build_local_grid_actions(**inputs).actions[-1]
    assert action.kind == "review_program" and action.readiness == "ready" and action.confirm_first is None
    assert action.current.count(NAME) == 1 and "55 reviews at 4.2" in action.current
    assert all(t in action.change_to for t in ("every customer", "Google review link or QR code",
               "Reply to new reviews", "Never offer discounts or gifts", "support.google.com/business/answer/3474122"))
    assert all(t in action.check_after for t in ("Each month", "total review count", "rating", "replies"))
    assert "catch up" not in action.change_to and not re.search(r"\d+ reviews", action.change_to)


@pytest.mark.parametrize("customer_bound,rival_bound,shift,expected", [
    (False, True, 0, True), (False, False, 0, True), (True, True, 0, False),
    (True, False, 0, False), (False, False, 25, False),
])
def test_recent_reviews_require_a_definite_comparable_advantage(inputs, customer_bound, rival_bound, shift, expected):
    line = deepcopy(inputs["comparison"].businesses[0])
    main = line.main_rival
    main.review_count.result = "equal"

    def window(count, bound, offset):
        value = ReviewWindow(count=count, lower_bound=bound, display=("at least " if bound else "") + str(count))
        return observed(value, source("competitor", timedelta(hours=offset)))

    main.reviews_90d = compare(window(3, customer_bound, 0), window(12, rival_bound, shift), review_order)
    item, = review_program([line], NAME)
    assert isinstance(item, GridAction) == expected
    if expected:
        assert "90-day" in item.current and "55 reviews" not in item.current
        assert ("at least 12" in item.current) == rival_bound
    elif shift:
        assert item.reason == "comparison_time_gap"


def test_closer_target_or_missing_reviews_alone_cannot_trigger_a_program(inputs):
    line = deepcopy(inputs["comparison"].businesses[0])
    line.closer_target = line.main_rival
    line.main_rival = None
    item, = review_program([line], NAME)
    assert isinstance(item, Omission) and item.reason == "not_checked"
    line.main_rival = line.closer_target
    line.main_rival.review_count.result = "not_checked"
    assert review_program([line], NAME)[0].reason == "not_checked"


def test_never_display_sensitive_values_in_text_or_urls():
    for token in ("CID=12345", "cid%253D12345", "foo\nYOU", "0xabc:0x123", "30.12, -97.45",
                  "expected rank", "projected revenue", "guaranteed rankings"):
        assert not safe_text(token)
    assert display_url("https://example.test/path/?cid=12345#token") == "https://example.test/path/"
    assert not display_url("https://example.test/path/@30.12,-97.45")
    assert not display_url("https://user@example.test/")
    assert safe_text('A & B <Plumbing> | {title} %s')


@pytest.mark.anyio
@pytest.mark.parametrize("anyio_backend", ["asyncio"])
async def test_disabled_never_reads_or_writes_the_optional_plan(monkeypatch):
    monkeypatch.setattr(settings, "V22_LOCAL_GRID_ENABLED", False)
    await archive_grid(repository=None, verifier=None, collected=None, manifest=None,
                       deadline=None, now=None, public_input=None)
