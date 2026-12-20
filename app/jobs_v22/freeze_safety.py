"""Small durable freeze intents; uncertainty never authorizes another write."""
import asyncio
import json
import logging
from datetime import datetime
from uuid import UUID, uuid4

from redis.exceptions import WatchError

from app.jobs_v22.errors import DeterministicJobError, TransientJobError, JobLeaseLost

DEFAULT_FREEZE_MAX_INPUT_BYTES = 40_000_000


def freeze_json_bytes(payload):
    # Identical to HTTPX's JSON encoder, including UTF-8 and escaping.
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")


class FreezeRecoveryGuard:
    def __init__(self, *, rpc, redis, prefix, receipt, token, kind, ttl_seconds, enhanced=False):
        self.enhanced = enhanced
        self.rpc, self.redis, self.receipt = rpc, redis, receipt
        self.token, self.kind, self.ttl = token, kind, ttl_seconds
        self.key = f"{prefix}:freeze-intent:{kind}:{receipt.job_id}:{receipt.run_generation}"

    def unavailable(self):
        return TransientJobError("V22_CAPABILITY_FREEZE_RECOVERY_UNAVAILABLE",
            "The saved report task is awaiting a safe storage check.")

    async def observe(self):
        r = self.receipt
        method = "inspect_v22_freeze_state" if self.enhanced else "inspect_v22_capability_preparation"
        value = await self.rpc.post(method, dict(
            p_user_id=str(r.user_id), p_case_id=str(r.case_id), p_job_id=str(r.job_id),
            p_run_generation=r.run_generation, p_lease_token=str(self.token), p_kind=self.kind))
        if (not isinstance(value, dict) or value.get("job_id") != str(r.job_id)
                or value.get("run_generation") != r.run_generation
                or type(value.get("manifest_exists")) is not bool
                or type(value.get("lease_owned")) is not bool):
            raise self.unavailable()
        try:
            if self.enhanced:
                UUID(str(value["recovery_epoch"]))
                if type(value.get("charge_reserved")) is not bool:
                    raise ValueError()
            boot = datetime.fromisoformat(value["database_started_at"].replace("Z", "+00:00"))
            if boot.utcoffset() is None:
                raise ValueError()
        except (KeyError, ValueError, TypeError, AttributeError):
            raise self.unavailable() from None
        return value

    async def reconcile_pending(self):
        saved = await self.redis.get(self.key)
        if saved is None:
            return
        try:
            saved = json.loads(saved)
            if saved["version"] not in (1, 2):
                raise ValueError()
            if saved["version"] == 2:
                # Pending v2 intents still require the stronger probe even
                # when new archive writes have subsequently been disabled.
                UUID(str(saved["recovery_epoch"]))
                self.enhanced = True
            if not isinstance(saved["database_started_at"], str):
                raise ValueError()
            old_boot = datetime.fromisoformat(saved["database_started_at"].replace("Z", "+00:00"))
            if old_boot.utcoffset() is None:
                raise ValueError()
        except (ValueError, TypeError, KeyError, AttributeError):
            raise self.unavailable() from None
        state = await self.observe()
        # A commit/terminal update always wins over a restart signal: no refund
        # based on an interrupted acknowledgement and no duplicate freeze.
        if state["manifest_exists"] or state.get("status") not in {"queued", "running"} or not state["lease_owned"]:
            raise JobLeaseLost()
        if self.enhanced and not state["charge_reserved"]:
            raise self.unavailable()
        boot = datetime.fromisoformat(state["database_started_at"].replace("Z", "+00:00"))
        # A backend SIGKILL can restart the cluster's children without
        # changing pg_postmaster_start_time(). Unlogged state resets then.
        crashed = saved["version"] == 2 and state["recovery_epoch"] != saved["recovery_epoch"]
        if boot != old_boot or crashed:
            raise DeterministicJobError("V22_CAPABILITY_FREEZE_DATABASE_RESTARTED",
                "Report storage restarted while preparing this task. Start a new analysis after review.")

    async def arm(self):
        await self.reconcile_pending()
        state = await self.observe()
        if state["manifest_exists"] or state.get("status") not in {"queued", "running"} or not state["lease_owned"]:
            raise JobLeaseLost()
        # NX retains the boot observed before the FIRST possibly committed call.
        # Redis failure prevents the call. Never delete this marker on transport
        # failure; a new worker must reconcile it before any provider work.
        intent = dict(version=1, database_started_at=state["database_started_at"])
        if self.enhanced:
            if not state["charge_reserved"]:
                raise self.unavailable()
            intent.update(version=2, recovery_epoch=state["recovery_epoch"])
        saved = json.dumps(intent)
        await self.redis.set(self.key, saved, ex=self.ttl, nx=True)
        if await self.redis.get(self.key) is None:
            raise self.unavailable()
        await self.reconcile_pending()


class LargeFreezeSlot:
    """Shared by all worker processes on this queue, independent of job ID.

    Wait with preparation heartbeats still active. The outer worker deadline
    cancels waiting; Redis expires the slot if the process disappears.
    """
    ttl = 240

    def __init__(self, redis, prefix):
        self.redis = redis
        self.key = f"{prefix}:large-freeze:v1"
        self.token = uuid4().hex.encode()

    async def __aenter__(self):
        while not await self.redis.set(self.key, self.token, nx=True, ex=self.ttl):
            await asyncio.sleep(0.25)
        return self

    async def _update(self, *, release):
        async with self.redis.pipeline(transaction=True) as pipe:
            await pipe.watch(self.key)
            if await pipe.get(self.key) not in (self.token, self.token.decode()):
                raise JobLeaseLost()
            pipe.multi()
            if release:
                pipe.delete(self.key)
            else:
                pipe.expire(self.key, self.ttl)
            try:
                if not (await pipe.execute())[0]:
                    raise JobLeaseLost()
            except WatchError:
                raise JobLeaseLost() from None

    async def renew(self):
        await self._update(release=False)

    async def __aexit__(self, *_):
        try:
            await self._update(release=True)
        except Exception:
            # Losing a cleanup response must not turn a committed report into a refund.
            logging.getLogger(__name__).warning("large freeze slot release deferred to expiry")
