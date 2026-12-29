"""Pure projection onto the private local_grid_comparison_v1 contract."""

from __future__ import annotations

from datetime import datetime

from app.competitors_v22.map_panel import cid_of
from app.jobs_v22.digest import request_digest
from app.local_rank_grid.comparison_models import BusinessComparison, LocalGridComparison
from app.local_rank_grid.comparison_profiles import (
    compare_profiles, customer_matches, customer_profile, rival_profile, source_of,
)
from app.local_rank_grid.contracts import GridReference
from app.local_rank_grid.distance import check_distance
from app.local_rank_grid.models import LocalRankGridSnapshot
from app.local_rank_grid.provenance import Source, grid_source
from app.local_rank_grid.rival_contracts import GridRivals
from app.local_rank_grid.rivals import _SIGNALS, choose_lines
from app.report_v22.findings_models import PublicFindingsInput


def build_local_grid_comparison(
    grid: LocalRankGridSnapshot, reference: GridReference, *, public_input: PublicFindingsInput,
    selection: GridRivals, candidates: list, confirmation: Source,
) -> LocalGridComparison | None:
    """Use a verified selection, not the (possibly edited) list of research subjects."""
    evidence = public_input.evidence_input
    context = evidence.context
    business = public_input.business_identity
    if (grid.reference() != reference or grid.case_id != context.case_id
            or request_digest(grid.model_dump(mode="json", exclude={"snapshot_checksum"})) != reference.snapshot_checksum):
        return None
    sources = {s.kind: s for s in evidence.sources if s.kind in {"serp", "competitor", "public_gbp", "site"}}
    if ("serp" not in sources or any(s.binding.case_id != grid.case_id for s in sources.values())
            or not customer_matches(grid, business, sources.get("public_gbp"))):
        return None
    market = sources["serp"]
    choices, _ = choose_lines(grid, market.payload, business)
    recommended = {r.competitor_id for r in selection.recommended if r.source == "grid"}
    selected = {cid_of(c.public_gbp_url): c.competitor_id for c in candidates if c.competitor_id in recommended}
    if [choice.summary(selected) for choice in choices] != selection.businesses:
        return None

    result = []
    for choice in choices:
        line = choice.line
        signals = _SIGNALS.get(line.business_line_id.casefold(), ())
        customer, visible, address_refs = customer_profile(grid, sources, business, confirmation, signals)

        def compare(score):
            if not score:
                return None
            rival = rival_profile(grid, score, sources, context.competitors, signals)
            return compare_profiles(score.name, customer, rival, signals)

        result.append(BusinessComparison(
            business_line_id=line.business_line_id, query=line.query,
            selection_sources=[grid_source(grid).at(f"/businesses/{grid.businesses.index(line)}"), source_of(market)],
            main_rival=compare(choice.main), closer_target=compare(choice.closer),
            no_main_reason=choice.reason, no_closer_reason=choice.closer_reason,
            distance_check=check_distance(grid, choice, public_address=visible, address_sources=address_refs),
        ))
    return LocalGridComparison(local_rank_grid_snapshot=reference, businesses=result)


def comparison_for_archive(grid, discovery, manifest, public_input) -> LocalGridComparison | None:
    """Both flows call this with the *final* public slice, never first-party data."""
    if (not discovery.local_rank_grid_rivals or not discovery.grid_digest_valid()
            or discovery.case_id != grid.case_id or grid.case_id != manifest.case_id
            or grid.input_digest != discovery.input_digest):
        return None
    sources = {s.kind: s for s in public_input.evidence_input.sources}
    market = sources["serp"].shared_snapshot
    collection = sources["competitor"].payload
    if (not market or market.snapshot_id != discovery.market_snapshot_id
            or market.snapshot_checksum != discovery.market_snapshot_checksum
            or request_digest(sources["serp"].payload) != market.snapshot_checksum
            or collection.discovery_id != discovery.discovery_id or collection.job_id != manifest.job_id
            or collection.candidate_digest != discovery.candidate_digest
            or collection.market_snapshot_id != market.snapshot_id
            or collection.market_snapshot_checksum != market.snapshot_checksum):
        return None
    mode = public_input.business_identity.operating_model
    explicit = getattr(mode, "confirmation_ref", None)
    stamp = explicit.confirmed_at if explicit else manifest.business.confirmed_at
    path = "/public_input" if manifest.mode == "first_service" else ""
    confirmation = Source(source="confirmation", snapshot_id=manifest.id, path=path + "/business_identity/operating_model",
                          collected_at=datetime.fromisoformat(stamp))
    return build_local_grid_comparison(
        grid, discovery.local_rank_grid_snapshot, public_input=public_input,
        selection=discovery.local_rank_grid_rivals, candidates=discovery.candidates, confirmation=confirmation,
    )
