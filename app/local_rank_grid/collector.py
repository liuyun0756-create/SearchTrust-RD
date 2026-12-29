"""Recoverable two-pass schedule: every point gets its first chance before retries."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from time import monotonic
from uuid import UUID, uuid5

from pydantic import AwareDatetime

from app.jobs_v22.checkpoints import JobCheckpoints
from app.jobs_v22.cost_ledger import JobCostLedger
from app.jobs_v22.digest import canonical_json_bytes, request_digest
from app.local_rank_grid.center import lookup_claim_id
from app.local_rank_grid.config import CONFIG, Country
from app.local_rank_grid.contracts import GridBusiness
from app.local_rank_grid.models import (
    RETRYABLE, GridBusinessResult, GridCenter, GridPoint, GridPosition, LocalRankGridSnapshot,
)
from app.local_rank_grid.observation import failed, observe, positions, search_params
from app.local_rank_grid.provider import GridProvider
from app.report_v22.models import StrictModel


class GridPlan(StrictModel):
    case_id: UUID
    input_digest: str
    started_at: AwareDatetime
    center: GridCenter
    hl: str
    gl: Country
    businesses: list[GridBusiness]


@dataclass
class _Work:
    index: int
    query: str
    position: GridPosition
    result: GridPoint | None = None

    def pending(self, attempt: int) -> bool:
        if self.result is None:
            return attempt == 1
        return (self.result.reason in RETRYABLE and self.result.attempts == attempt - 1
                and self.result.attempts > 0)


class GridCollector:
    def __init__(self, *, plan: GridPlan, ledger: JobCostLedger, checkpoints: JobCheckpoints,
                 provider: GridProvider, clock: Callable[[], datetime], renew: Callable[[], Awaitable[None]],
                 concurrency: int = CONFIG.concurrency):
        if not 1 <= concurrency <= CONFIG.concurrency:
            raise ValueError("invalid grid concurrency")
        self.plan, self.ledger, self.checkpoints = plan, ledger, checkpoints
        self.renew = renew
        self.provider, self.clock, self.concurrency = provider, clock, concurrency
        # Supplementary discoveries share the original ledger, not the dispatch UUID.
        self.job_id = ledger.job_id
        self.work = [_Work(i, business.query, point) for i, business in enumerate(plan.businesses)
                     for point in positions(plan.center)]

    def _id(self, item: _Work, attempt: int) -> UUID:
        return uuid5(self.job_id, f"{self.plan.input_digest}:{item.index}:{item.position.direction}:{attempt}")

    @property
    def has_pending(self) -> bool:
        return any(item.pending(i) for item in self.work for i in range(1, CONFIG.max_attempts + 1))

    async def restore(self) -> int:
        state = await self.ledger.state()
        claims = {c.claim_id: c for c in state.claims if c.operation == "serpapi_rank_grid"}
        lookup = claims.pop(lookup_claim_id(self.job_id, self.plan.input_digest), None)
        if self.plan.center.lookup_attempts != int(lookup is not None):
            raise ValueError("grid center and ledger disagree")
        hits = 0
        for item in self.work:
            for attempt in range(CONFIG.max_attempts, 0, -1):
                claim_id = self._id(item, attempt)
                saved = await self.checkpoints.get(self.job_id, f"grid-point:{claim_id}")
                if saved is not None:
                    point = GridPoint.model_validate_json(canonical_json_bytes(saved))
                    if point.direction != item.position.direction or point.attempts != attempt:
                        raise ValueError("invalid grid checkpoint")
                    # A checkpoint from a v1 worker has already used its allowance.
                    # Reuse it without inventing hours, an address or another lookup.
                    for listing in point.listings:
                        if listing.address_state is None:
                            listing.categories = [listing.category] if listing.category and len(listing.category) <= 240 else []
                            listing.operating_hours = None
                            listing.address_state = "not_shown"
                    item.result = point
                    hits += 1
                    break
                if claim_id in claims:
                    # A crash after the pre-send claim is not proof of a retryable failure.
                    item.result = failed(item.position, "outcome_unknown", attempt, claims[claim_id].claimed_at)
                    break
        if hits:
            await self.ledger.record_checkpoint_hit(count=hits)
        if sum(item.result.attempts for item in self.work if item.result) != len(claims):
            raise ValueError("grid ledger and checkpoints disagree")
        return len(claims) + self.plan.center.lookup_attempts

    async def _send(self, item: _Work, attempt: int):
        claim_id = self._id(item, attempt)
        claim = None
        started = monotonic()

        async def reserve():
            nonlocal claim
            # WATCH/MULTI serializes the budget check and single-use claim before I/O.
            claim = await self.ledger.claim("serpapi_rank_grid", claim_id=claim_id, require_new=True)

        params = search_params(item.position, item.query, self.plan.hl, self.plan.gl)
        payload, error = await self.provider.search(params, reserve)
        if claim is None:
            if item.result is None:
                item.result = failed(item.position, error or "unavailable", 0, None)
            return
        if error or payload is None:
            point = failed(item.position, error or "invalid_response", attempt, claim.claimed_at)
        else:
            point = observe(payload, center=self.plan.center, point=item.position,
                            attempts=attempt, queried_at=claim.claimed_at)
            # Even an echoed credential in a whitelisted provider field must not persist.
            serialized = point.model_dump_json()
            if any(key in serialized for key in self.provider.keys):
                point = failed(item.position, "invalid_response", attempt, claim.claimed_at)
        await self.checkpoints.save(self.job_id, f"grid-point:{claim_id}", point.model_dump(mode="json"))
        await self.ledger.complete(claim_id, outcome="failure" if point.status == "failed" else "success",
                                   duration_ms=max(0, int((monotonic() - started) * 1000)))
        item.result = point

    async def _send_pending(self, remaining: int) -> None:
        # Assign scarce retry slots in business / NW-to-SE order, never response order.
        for attempt in range(1, CONFIG.max_attempts + 1):
            pending = [item for item in self.work if item.pending(attempt)]
            for start in range(0, len(pending), self.concurrency):
                batch = pending[start:start + min(remaining, self.concurrency)]
                if not batch:
                    break
                await self.renew()
                async with asyncio.TaskGroup() as group:
                    for item in batch:
                        group.create_task(self._send(item, attempt))
                remaining -= sum(item.result.attempts == attempt for item in batch)

    async def collect(self, *, remaining: int, stop_at: float | None = None) -> LocalRankGridSnapshot:
        unsent = "quota_exhausted"
        try:
            async with asyncio.timeout_at(stop_at):
                await self._send_pending(remaining)
        except TimeoutError:
            # Preserve completed points and count in-flight claims as unknown.
            # External cancellations (lost lease, shutdown) still propagate.
            await self.restore()
            unsent = "unavailable"
        results = []
        for index, business in enumerate(self.plan.businesses):
            points = [item.result or failed(item.position, unsent, 0, None)
                      for item in self.work if item.index == index]
            count = sum(p.qualified for p in points)
            results.append(GridBusinessResult(**business.model_dump(), points=points, qualified_points=count,
                                              can_conclude=count >= CONFIG.min_qualified))
        body = dict(
            schema_version="local_rank_grid_snapshot_v2", config_version=CONFIG.schema_version,
            snapshot_id=uuid5(self.job_id, self.plan.input_digest), case_id=self.plan.case_id,
            input_digest=self.plan.input_digest, hl=self.plan.hl, gl=self.plan.gl,
            center=self.plan.center, distance_check_eligible=self.plan.center.center_source == "business",
            started_at=self.plan.started_at, completed_at=self.clock(), businesses=results,
            request_count=self.plan.center.lookup_attempts + sum(p.attempts for b in results for p in b.points),
        )
        snapshot = LocalRankGridSnapshot.model_construct(**body)
        return LocalRankGridSnapshot(**body, snapshot_checksum=request_digest(snapshot.model_dump(mode="json")))
