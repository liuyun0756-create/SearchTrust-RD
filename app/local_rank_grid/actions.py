"""Derive a private action plan from a receipted comparison and frozen public inputs.

No providers, storage clients, wall clock, report generation or first-party payloads.
"""

from __future__ import annotations

from pydantic import BaseModel

from app.jobs_v22.digest import request_digest, verified_request_digest
from app.local_rank_grid.action_categories import category_actions
from app.local_rank_grid.action_contacts import contact_edits
from app.local_rank_grid.action_content import safe_text
from app.local_rank_grid.action_models import ActionLine, LocalGridActions, PublicSnapshotPin, combine
from app.local_rank_grid.action_pages import SavedSite
from app.local_rank_grid.action_reviews import review_program
from app.local_rank_grid.comparison_metrics import categories, observed
from app.local_rank_grid.comparison_models import LocalGridComparison
from app.local_rank_grid.comparison_profiles import (
    _public_field, _public_match, _rows, customer_matches, source_of,
)
from app.local_rank_grid.models import LocalRankGridSnapshot
from app.local_rank_grid.provenance import Source, grid_source
from app.report_v22.capability import AnalysisInputManifest, instant
from app.report_v22.evidence_bindings import host
from app.report_v22.findings_models import PublicFindingsInput
from app.report_v22.models import same_target_market_identity


_PUBLIC = ("site", "serp", "competitor", "public_gbp")


def _references(value):
    if isinstance(value, Source):
        yield value
    elif isinstance(value, BaseModel):
        for key in type(value).model_fields:
            yield from _references(getattr(value, key))
    elif isinstance(value, (list, dict)):
        for item in value if isinstance(value, list) else value.values():
            yield from _references(item)


def _bound(grid, comparison, checksum, manifest, request):
    ctx, identity = request.evidence_input.context, request.business_identity
    if (comparison.schema_version != "local_grid_comparison_v1" or request_digest(comparison) != checksum
            or grid.reference() != comparison.local_rank_grid_snapshot
            or request_digest(grid.model_dump(mode="json", exclude={"snapshot_checksum"})) != grid.snapshot_checksum
            or not grid.case_id == manifest.case_id == ctx.case_id
            or manifest.mode not in {"acquisition", "first_service"}
            or verified_request_digest(manifest.model_dump(mode="json", exclude={"input_checksum"})) != manifest.input_checksum
            or not identity or str(identity.site_url) != manifest.business.site_url or identity.site_url != ctx.site_url
            or ctx.target_market.display_name != manifest.business.target_market
            or (manifest.target_market and not same_target_market_identity(manifest.target_market, ctx.target_market))
            or (manifest.identity_checksum and request_digest(identity) != manifest.identity_checksum)):
        return False

    def keys(value):
        return sorted((line.business_line_id, line.query) for line in value.businesses)

    if keys(comparison) != keys(grid):
        return False
    refs = {s.source_kind: s for s in manifest.snapshots if s.source_kind in _PUBLIC}
    ids = {kind: ref.snapshot_id for kind, ref in refs.items()}
    ids.update(grid=grid.snapshot_id, confirmation=manifest.id)
    if set(refs) != set(_PUBLIC) or any(ids.get(s.source) != s.snapshot_id for s in _references(comparison)):
        return False
    # Archived projections may have receipts but no website body. Absence suppresses
    # the dependent edits; a supplied body with the wrong binding suppresses the plan.
    seen = set()
    for source in request.evidence_input.sources:
        if source.kind not in _PUBLIC:
            continue
        binding, ref = source.binding, refs[source.kind]
        if (source.kind in seen or binding.case_id != grid.case_id or binding.snapshot_id != ref.snapshot_id
                or binding.payload_checksum != ref.payload_checksum or request_digest(source.payload) != ref.payload_checksum
                or binding.fetched_at != instant(ref.fetched_at) or binding.schema_version != ref.schema_version
                or binding.identity_match_status != ref.identity_match):
            return False
        if source.kind == "site" and host(source.payload.root_url) != host(identity.site_url):
            return False
        seen.add(source.kind)
    # The acquisition checksum covers exactly this public input. In first service
    # it covers a larger request that must never enter the private projection.
    return (manifest.mode != "acquisition" or seen != set(_PUBLIC)
            or verified_request_digest(request.model_dump(mode="json")) == manifest.generation_input_checksum)


def _current(grid, public):
    rows = _rows(grid, grid.center.customer)
    profile = _public_match(public, grid.center.customer)
    current, link, link_ref = None, None, None
    for row, ref in rows:
        if current is None and row.categories:
            current = observed(categories(row.categories), ref.at("/categories"))
        if not link and row.website:
            link, link_ref = row.website, ref.at("/website")
    if profile:
        ref = source_of(public).at("/record/fields")
        if not rows and (labels := _public_field(profile, "categories")):
            current = observed(categories(labels), ref.at("/categories"))
        if not link:
            link, link_ref = _public_field(profile, "website_url"), ref.at("/website_url")
    return current, link, link_ref


def build_local_grid_actions(
    grid: LocalRankGridSnapshot, comparison: LocalGridComparison, *, comparison_checksum: str,
    manifest: AnalysisInputManifest, public_input: PublicFindingsInput,
) -> LocalGridActions | None:
    if not _bound(grid, comparison, comparison_checksum, manifest, public_input):
        return None
    sources = {s.kind: s for s in public_input.evidence_input.sources if s.binding.identity_match_status == "matched"}
    identity, ctx = public_input.business_identity, public_input.evidence_input.context
    gbp = sources.get("public_gbp")
    if not customer_matches(grid, identity, gbp):
        return None
    if not _public_match(gbp, grid.center.customer):
        gbp = None
    name = identity.business_name
    confirmation = Source(source="confirmation", snapshot_id=manifest.id, path="/business",
                          collected_at=instant(manifest.business.confirmed_at))
    site = SavedSite(sources.get("site"), name=name, market=ctx.target_market,
                     target_pages=manifest.business.target_pages, confirmation=confirmation)
    mapping = {b.business_line_id: (b, grid_source(grid).at(f"/businesses/{i}"))
               for i, b in enumerate(grid.businesses)}
    losses = {key: sum(p.qualified and p.local_rank != 1 for p in line.points)
              for key, (line, _) in mapping.items()}
    lines = sorted(comparison.businesses, key=lambda c: (-losses[c.business_line_id], c.business_line_id))
    ids = [c.business_line_id for c in lines]
    current, link, ref = _current(grid, gbp)
    items = list(contact_edits(public_input, ids, sources.get("site"), gbp))
    items.append(site.profile_link(lines, link, ref))
    edits, new_pages = [], []
    for line in lines:
        saved, source = mapping[line.business_line_id]
        items.extend(category_actions(saved, line, current, name, source))
        title, heading, new = site.edits(line)
        edits.extend([title, heading])
        new_pages.append(new)
    actions, omissions = combine([*items, *edits, *new_pages, *review_program(lines, name)])
    plan = LocalGridActions(
        manifest_id=manifest.id, report_input_checksum=manifest.input_checksum,
        comparison_checksum=comparison_checksum, local_rank_grid_snapshot=grid.reference(),
        source_snapshots=[PublicSnapshotPin(source_kind=s.source_kind, snapshot_id=s.snapshot_id,
                                             payload_checksum=s.payload_checksum)
                          for s in manifest.snapshots if s.source_kind in _PUBLIC],
        businesses=[ActionLine(business_line_id=c.business_line_id, query=c.query,
                               lost_points=losses[c.business_line_id]) for c in lines],
        actions=actions, omissions=omissions,
    )
    return plan if safe_text(plan.model_dump(mode="json")) else None
