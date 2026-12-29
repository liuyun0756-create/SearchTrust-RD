"""The private action plan is not part of a public finding, API or report."""

from __future__ import annotations

from typing import Annotated, Literal, get_args
from uuid import UUID

from pydantic import Field, model_validator

from app.local_rank_grid.contracts import GridBusiness, GridReference
from app.local_rank_grid.provenance import Source
from app.report_v22.models import StrictModel


Kind = Literal["phone_mismatch", "hours_mismatch", "profile_link", "google_category",
               "page_title", "page_h1", "new_service_page", "review_program"]
Reason = Literal["no_gap", "not_checked", "insufficient_support", "site_not_fully_checked",
                 "other_location_page", "not_applicable", "comparison_time_gap", "conflicting_targets"]
Text = Annotated[str, Field(min_length=1)]
LineIds = Annotated[list[Text], Field(min_length=1, max_length=2)]
Checksum = Annotated[str, Field(pattern=r"^sha256:[a-f0-9]{64}$")]


class ActionFact(StrictModel):
    fact: Text
    sources: list[Source] = Field(min_length=1)
    business_line_id: str | None = None


class GridAction(StrictModel):
    business_lines: LineIds
    kind: Kind
    where: Text
    current: Text
    change_to: Text | None
    basis: list[ActionFact] = Field(min_length=1)
    check_after: Text
    confirm_first: Text | None
    readiness: Literal["ready", "needs_confirmation", "internal_only"] = "needs_confirmation"
    reason: Reason | None = None
    internal_notes: list[Literal["may be shortened in search results"]] = Field(default_factory=list)

    @model_validator(mode="after")
    def actionable(self):
        if self.readiness == "internal_only":
            if not self.reason:
                raise ValueError("internal actions require a reason")
        elif self.current == "not_checked" or not (self.change_to or "").strip() or self.reason:
            raise ValueError("an actionable change needs a verified current value and target")
        if self.readiness == "ready" and self.kind != "review_program":
            raise ValueError("profile and site edits need merchant confirmation")
        if self.readiness == "needs_confirmation" and not self.confirm_first:
            raise ValueError("missing confirmation")
        return self


class Omission(StrictModel):
    business_lines: LineIds
    kind: Kind
    reason: Reason
    readiness: Literal["internal_only"] = "internal_only"
    basis: list[ActionFact] = Field(default_factory=list)


class ActionLine(GridBusiness):
    lost_points: int = Field(ge=0, le=9)


class PublicSnapshotPin(StrictModel):
    source_kind: Literal["site", "serp", "competitor", "public_gbp"]
    snapshot_id: UUID
    payload_checksum: Checksum


class LocalGridActions(StrictModel):
    schema_version: Literal["local_grid_actions_v1"] = "local_grid_actions_v1"
    manifest_id: UUID
    report_input_checksum: Checksum
    comparison_checksum: Checksum
    local_rank_grid_snapshot: GridReference
    source_snapshots: list[PublicSnapshotPin] = Field(min_length=4, max_length=4)
    businesses: list[ActionLine] = Field(min_length=1, max_length=2)
    actions: list[GridAction]
    omissions: list[Omission]

    @model_validator(mode="after")
    def coverage(self):
        lines = {b.business_line_id for b in self.businesses}
        if len(lines) != len(self.businesses) or len({p.source_kind for p in self.source_snapshots}) != 4:
            raise ValueError("duplicate line or source")
        expected = {(line, kind) for line in lines for kind in get_args(Kind)}
        shown = {(line, a.kind) for a in self.actions for line in a.business_lines}
        skipped = {(line, a.kind) for a in self.omissions for line in a.business_lines}
        if shown & skipped or shown | skipped != expected:
            raise ValueError("every line and kind needs a change or an explicit reason")
        pins = {p.source_kind: p.snapshot_id for p in self.source_snapshots}
        pins.update(grid=self.local_rank_grid_snapshot.snapshot_id, confirmation=self.manifest_id)
        for item in [*self.actions, *self.omissions]:
            if len(set(item.business_lines)) != len(item.business_lines):
                raise ValueError("repeated business line")
            for fact in item.basis:
                if fact.business_line_id and fact.business_line_id not in item.business_lines:
                    raise ValueError("unrelated business line")
                if any(pins[s.source] != s.snapshot_id for s in fact.sources):
                    raise ValueError("unbound evidence reference")
        return self


def combine(items: list[GridAction | Omission]) -> tuple[list[GridAction], list[Omission]]:
    """Items arrive in priority order, including the in-line category tie breakers."""
    actions: dict[tuple, GridAction] = {}
    skipped: list[Omission] = []
    for item in items:
        if isinstance(item, Omission):
            skipped.append(item)
            continue
        key = (item.kind, item.where, item.change_to)
        previous = actions.get(key)
        if previous is None:
            actions[key] = item.model_copy(deep=True)
            continue
        previous.business_lines = list(dict.fromkeys(previous.business_lines + item.business_lines))
        previous.basis.extend(f for f in item.basis if f not in previous.basis)
        if item.current != previous.current:
            previous.current += " " + item.current
    for action in actions.values():
        if action.kind in {"page_title", "page_h1"} and any(
            other is not action and other.kind == action.kind and other.where == action.where
            for other in actions.values()
        ):
            action.readiness, action.reason = "internal_only", "conflicting_targets"
    return list(actions.values()), skipped
