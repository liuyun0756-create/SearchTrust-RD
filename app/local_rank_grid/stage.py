"""Best-effort discovery enrichment with its own storage, deadlines and search allowance."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from uuid import uuid5

import httpx

from app.collectors.serp_market_models import SERP_CALLS_PER_QUERY
from app.core.config import Settings
from app.integrations.serpapi_quota import prospect_search_requirement, remaining_searches
from app.jobs_v22.digest import canonical_json_bytes
from app.jobs_v22.cost_models import MAX_LEDGER_CLAIMS
from app.local_rank_grid.collector import GridCollector, GridPlan
from app.local_rank_grid.config import CONFIG
from app.local_rank_grid.identity import confirmed_profile, grid_skip_reason
from app.local_rank_grid.models import GridCenter
from app.local_rank_grid.provider import GridProvider
from app.local_rank_grid.store import GridStore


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
        if not self.settings.V22_LOCAL_GRID_ENABLED:
            return {}
        if reason := grid_skip_reason(request):
            return {"local_rank_grid_skip_reason": reason}
        country = request.target_market.country_code.lower()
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
                return await self._collect(request, input_digest, city, checkpoints, ledger, country, stop_at - 3, renew)

    async def _collect(self, request, digest, city, checkpoints, ledger, country, stop_at, renew):
        job = ledger.job_id
        saved = await self.store.get(uuid5(job, digest), case_id=request.case_id, input_digest=digest)
        if saved:
            await ledger.record_checkpoint_hit()
            return {"local_rank_grid_snapshot": saved.reference()}

        async def build_plan():
            profile = await confirmed_profile(self.store, request.business_identity)
            center = GridCenter(
                customer=profile.ids, center_source="business" if profile.coordinates else "city",
                latitude=(profile.coordinates or city).latitude, longitude=(profile.coordinates or city).longitude,
            )
            return GridPlan(case_id=request.case_id, input_digest=digest, center=center, gl=country,
                            hl=request.search_language, businesses=request.local_rank_grid,
                            started_at=self.clock()).model_dump(mode="json")

        raw = await checkpoints.run_once(job, "local-rank-grid-plan:v1", build_plan)
        plan = GridPlan.model_validate_json(canonical_json_bytes(raw))
        if plan.case_id != request.case_id or plan.input_digest != digest:
            raise ValueError("local grid plan mismatch")
        collector = GridCollector(plan=plan, ledger=ledger, checkpoints=checkpoints, provider=self.provider,
                                  clock=self.clock, concurrency=self.concurrency, renew=renew)
        used = await collector.restore()
        state = await ledger.state()
        available = min(CONFIG.max_requests - used, MAX_LEDGER_CLAIMS - len(state.claims))
        if available and collector.has_pending:
            # The market stage has already run. Protect the rest of the original
            # allowance, and never spend that buffer on grid retries.
            spent = sum(c.operation in {"serpapi_market_search", "serpapi_location"} for c in state.claims)
            queries = len(request.queries)
            # Extra market retries must not eat into downstream lookup reserves.
            planned_market = queries * SERP_CALLS_PER_QUERY + 1
            core = prospect_search_requirement(self.settings, queries) - min(spent, planned_market)
            available = min(available, max(0, await self.balance() - core))
        if not used and available < CONFIG.planned_requests(len(plan.businesses)):
            return {"local_rank_grid_skip_reason": "insufficient_quota"}
        snapshot = await collector.collect(remaining=available, stop_at=stop_at)
        return {"local_rank_grid_snapshot": await self.store.save(snapshot)}
