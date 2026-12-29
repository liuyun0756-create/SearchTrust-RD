"""Redis holds discovery observations; the private analysis archive pins selected inputs."""

import asyncio
from contextlib import asynccontextmanager
from uuid import UUID, uuid4

from app.jobs_v22.digest import canonical_json_bytes
from app.jobs_v22.store import DurableJobStore
from app.local_rank_grid.contracts import GridReference
from app.local_rank_grid.models import LocalRankGridSnapshot


class GridStore:
    def __init__(self, market_store):
        self.redis = market_store.redis
        self.prefix = market_store.prefix
        self.ttl_seconds = market_store.ttl_seconds

    @asynccontextmanager
    async def single_run(self, job_id: UUID, *, ttl_seconds: int):
        """Do not confuse another live worker's claims with an interrupted run."""
        leases = DurableJobStore(self.redis, prefix=f"{self.prefix}:local-rank-grid",
                                 state_ttl_seconds=self.ttl_seconds)
        owner = dict(generation=1, token=uuid4().hex)
        # The enclosing discovery deadline bounds contention and recovery.
        while not await leases.acquire_lease(job_id, ttl_seconds=ttl_seconds, **owner):
            await asyncio.sleep(0.2)

        async def renew():
            if not await leases.refresh_lease(job_id, ttl_seconds=ttl_seconds, **owner):
                raise RuntimeError("local grid lease lost")

        try:
            yield renew
        finally:
            await leases.release_lease(job_id, **owner)

    def key(self, snapshot_id: UUID) -> str:
        return f"{self.prefix}:local-rank-grid:snapshot:{snapshot_id}"

    async def save(self, value: LocalRankGridSnapshot) -> GridReference:
        if not await self.redis.set(self.key(value.snapshot_id), canonical_json_bytes(value),
                                    ex=self.ttl_seconds, nx=True):
            existing = await self.get(value.snapshot_id, case_id=value.case_id, input_digest=value.input_digest)
            if existing is None:
                raise ValueError("missing local grid snapshot")
            return existing.reference()
        return value.reference()

    async def get(self, snapshot_id: UUID, *, case_id: UUID, input_digest: str) -> LocalRankGridSnapshot | None:
        raw = await self.redis.get(self.key(snapshot_id))
        if raw is None:
            return None
        saved = LocalRankGridSnapshot.model_validate_json(raw)
        if (saved.case_id, saved.input_digest, saved.snapshot_id) != (case_id, input_digest, snapshot_id):
            raise ValueError("invalid local grid binding")
        return saved
