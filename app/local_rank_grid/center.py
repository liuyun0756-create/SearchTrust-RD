"""Resolve an opted-in grid's origin without searching by name or retrying a paid lookup."""

from __future__ import annotations

import asyncio
from uuid import UUID, uuid5

from app.collectors.serp_market_models import SerpTargetPoint
from app.integrations.serpapi import serpapi_payload_error
from app.jobs_v22.cost_ledger import JobCostLedger
from app.local_rank_grid.identity import ProviderProfile, confirmed_ids, confirmed_profile
from app.local_rank_grid.models import CenterFallback, GridCenter
from app.local_rank_grid.provider import GridProvider
from app.local_rank_grid.store import GridStore
from app.report_common.google_business import google_maps_place_params
from app.report_v22.models import BusinessIdentity


def lookup_claim_id(job: UUID, digest: str) -> UUID:
    return uuid5(job, f"{digest}:center-lookup:v1")


async def resolve_center(
    *, business: BusinessIdentity, city: SerpTargetPoint, hl: str, store: GridStore, provider: GridProvider,
    ledger: JobCostLedger, claim_id: UUID, already_claimed: bool, allow_lookup: bool, stop_at: float,
) -> GridCenter:
    confirmed = confirmed_ids(business.public_gbp_url)
    sent = already_claimed

    def fallback(reason: CenterFallback) -> GridCenter:
        return GridCenter(customer=confirmed, center_source="city", latitude=city.latitude,
                          longitude=city.longitude, lookup_attempts=int(sent), fallback_reason=reason)

    if already_claimed:
        # The worker stopped after the pre-send claim but before pinning its plan.
        # Never buy a second result or infer the original response from a later cache entry.
        return fallback("outcome_unknown")
    cached = await confirmed_profile(store, business)
    if cached.coordinates:
        return GridCenter(customer=cached.ids, center_source="business", **cached.coordinates.model_dump())
    if not allow_lookup:
        return fallback("insufficient_quota")
    if asyncio.get_running_loop().time() >= stop_at:
        return fallback("unavailable")

    async def reserve() -> None:
        nonlocal sent
        await ledger.claim("serpapi_rank_grid", claim_id=claim_id, require_new=True)
        sent = True

    params = google_maps_place_params(place_id=confirmed.place_id, cid=confirmed.cid, hl=hl)
    try:
        # Honor the same cutoff as point requests. Leave the outer stage enough
        # time to save a partial snapshot if a paid lookup is still in flight.
        async with asyncio.timeout_at(stop_at):
            payload, error = await provider.search(params, reserve)
    except TimeoutError:
        return fallback("outcome_unknown" if sent else "unavailable")
    if not sent:
        return fallback("circuit_open" if error == "circuit_open" else "unavailable")
    if error:
        return fallback(error)
    if not payload or serpapi_payload_error(payload) or not isinstance(payload.get("place_results"), dict):
        return fallback("invalid_response")
    profile = ProviderProfile.from_result(payload["place_results"]).bound_to(confirmed)
    if not profile:
        return fallback("id_mismatch")
    if not profile.coordinates:
        return fallback("missing_coordinates")
    if any(key in profile.model_dump_json() for key in provider.keys):
        return fallback("invalid_response")
    return GridCenter(customer=profile.ids, center_source="business", lookup_attempts=1,
                      **profile.coordinates.model_dump())
