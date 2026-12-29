"""Best-effort discovery enrichment with its own storage, deadlines and search allowance."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from time import monotonic
from uuid import uuid5

import httpx

from app.collectors.serp_market_models import SERP_CALLS_PER_QUERY
from app.competitors_v22.normalization import normalize_domain
from app.core.config import Settings
from app.integrations.serpapi_quota import grid_admission, prospect_search_requirement, remaining_searches
from app.jobs_v22.cost_models import MAX_LEDGER_CLAIMS, CostLedgerState
from app.jobs_v22.digest import canonical_json_bytes
from app.local_rank_grid.center import lookup_claim_id, resolve_center
from app.local_rank_grid.collector import GridCollector, GridPlan
from app.local_rank_grid.config import CONFIG
from app.local_rank_grid.identity import Coordinates, ProviderProfile, cache_profile, grid_skip_reason
from app.local_rank_grid.provider import GridProvider
from app.local_rank_grid.store import GridStore


PLAN_KEY = "local-rank-grid-plan:v1"


class GridStage:
    def __init__(self, settings: Settings, market_store, *, breaker=None, provider=None, clock=None,
                 balance=None, concurrency=CONFIG.concurrency):
        self.settings = settings
        self.store = GridStore(market_store)
        self.provider = provider or GridProvider(settings, breaker=breaker)
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.balance = balance or self._balance
        self.concurrency = concurrency

    async def _balance(self):
        async with httpx.AsyncClient(timeout=4.0, follow_redirects=False, trust_env=False) as client:
            return await remaining_searches(self.settings, client)

    async def enrich(self, *, request, input_digest, city, checkpoints, ledger, deadline=None) -> dict:
        if not self.settings.V22_LOCAL_GRID_ENABLED or not request.local_rank_grid:
            return {}
        if reason := grid_skip_reason(request):
            return {"local_rank_grid_skip_reason": reason}
        if ledger is None:
            return {"local_rank_grid_skip_reason": "unavailable"}
        # Leave time for the normal terminal transition and cost outbox. Do not
        # swallow an external worker cancellation (lease loss or shutdown).
        budget = min(self.settings.V22_JOB_STALE_SECONDS, self.settings.V22_JOB_TIMEOUT_SECONDS)
        if deadline is not None:
            budget = min(budget, (deadline - self.clock()).total_seconds())
        if budget <= 13:
            return {"local_rank_grid_skip_reason": "unavailable"}
        stop_at = asyncio.get_running_loop().time() + budget - 10
        async with asyncio.timeout_at(stop_at):
            async with self.store.single_run(ledger.job_id, ttl_seconds=self.provider.timeout + 15) as renew:
                return await self._collect(request, input_digest, city, checkpoints, ledger, stop_at - 3, renew)

    async def _remaining(self, request, state: CostLedgerState, used: int) -> int:
        available = min(CONFIG.max_requests - used, MAX_LEDGER_CLAIMS - len(state.claims))
        if available <= 0:
            return 0
        # Protect downstream lookups. Extra market retries must not eat into this reserve.
        spent = sum(c.operation in {"serpapi_market_search", "serpapi_location"} for c in state.claims)
        queries = len(request.queries)
        planned_market = queries * SERP_CALLS_PER_QUERY + 1
        core = prospect_search_requirement(self.settings, queries) - min(spent, planned_market)
        return min(available, max(0, await self.balance() - core))

    async def _start_plan(self, request, digest, city, checkpoints, ledger, stop_at, renew) -> tuple[GridPlan, int] | None:
        """Pin the center and return only the slots left for point requests."""
        job = ledger.job_id
        claim_id = lookup_claim_id(job, digest)
        state = await ledger.state()
        claims = {c.claim_id: c for c in state.claims if c.operation == "serpapi_rank_grid"}
        if claims.keys() - {claim_id}:
            # Never mix paid observations with a newly chosen center.
            raise ValueError("missing plan for paid grid points")
        previous = claims.get(claim_id)
        available = await self._remaining(request, state, len(claims))
        admission = grid_admission(available, first_pass=CONFIG.planned_requests(len(request.local_rank_grid)))
        if previous is None and admission == "insufficient_quota":
            return None

        await renew()
        started_at = previous.claimed_at if previous else self.clock()
        started = monotonic()
        center = await resolve_center(
            business=request.business_identity, city=city, hl=request.search_language,
            store=self.store, provider=self.provider, ledger=ledger, claim_id=claim_id,
            already_claimed=previous is not None, allow_lookup=admission == "with_lookup", stop_at=stop_at,
        )
        plan = GridPlan(
            case_id=request.case_id, input_digest=digest, center=center, started_at=started_at,
            gl=request.target_market.country_code.lower(), hl=request.search_language, businesses=request.local_rank_grid,
        )
        # Persist success and fallback alike before the first point. If interrupted before
        # this write, the deterministic charge alone prevents another paid lookup.
        if not await checkpoints.save(job, PLAN_KEY, plan.model_dump(mode="json")):
            raise ValueError("could not pin grid center")
        if previous is None and center.lookup_attempts:
            available -= 1
            if center.fallback_reason != "outcome_unknown":
                await ledger.complete(claim_id, outcome="success" if center.center_source == "business" else "failure",
                                      duration_ms=max(0, int((monotonic() - started) * 1000)))
            if center.center_source == "business":
                profile = ProviderProfile(ids=center.customer, coordinates=Coordinates(
                    latitude=center.latitude, longitude=center.longitude))
                await cache_profile(self.store, profile, domain=normalize_domain(str(request.business_identity.site_url)),
                                    ttl_seconds=self.store.ttl_seconds)
        return plan, available

    async def _collect(self, request, digest, city, checkpoints, ledger, stop_at, renew):
        job = ledger.job_id
        saved = await self.store.get(uuid5(job, digest), case_id=request.case_id, input_digest=digest)
        if saved:
            await ledger.record_checkpoint_hit()
            return {"local_rank_grid_snapshot": saved.reference()}

        available = None
        raw = await checkpoints.get(job, PLAN_KEY)
        if raw is None:
            fresh = await self._start_plan(request, digest, city, checkpoints, ledger, stop_at, renew)
            if fresh is None:
                return {"local_rank_grid_skip_reason": "insufficient_quota"}
            plan, available = fresh
        else:
            plan = GridPlan.model_validate_json(canonical_json_bytes(raw))
            if plan.case_id != request.case_id or plan.input_digest != digest:
                raise ValueError("local grid plan mismatch")
        collector = GridCollector(plan=plan, ledger=ledger, checkpoints=checkpoints, provider=self.provider,
                                  clock=self.clock, concurrency=self.concurrency, renew=renew)
        used = await collector.restore()
        if available is None:
            available = await self._remaining(request, await ledger.state(), used) if collector.has_pending else 0
        snapshot = await collector.collect(remaining=available, stop_at=stop_at)
        return {"local_rank_grid_snapshot": await self.store.save(snapshot)}
