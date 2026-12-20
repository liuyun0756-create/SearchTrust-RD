"""Isolated preparation queue; original SQL task, deadline and cost ledger.

No public intake is mounted here. SQL leases fence source freezing; a lost
acknowledgement is recovered by claim's ready outcome, never by recollection.
"""
import asyncio
import json
import logging
import re
from contextlib import nullcontext
from copy import copy
from time import monotonic
from uuid import UUID, uuid4

from arq import Retry
from pydantic import Field, model_validator

from app.jobs_v22.capability_acquisition_preparation import (
    AcquisitionPreparation, begin_acquisition_preparation, parse_acquisition_request,
)
from app.jobs_v22.checkpoints import JobCheckpoints
from app.jobs_v22.cost_ledger import JobCostLedger
from app.jobs_v22.digest import canonical_json_bytes, verified_request_digest
from app.jobs_v22.errors import DurableJobError, JobLeaseLost, DeterministicJobError
from app.jobs_v22.freeze_archive import MODES, PrivateSources, pack
from app.jobs_v22.freeze_safety import (DEFAULT_FREEZE_MAX_INPUT_BYTES, FreezeRecoveryGuard,
                                        LargeFreezeSlot, freeze_json_bytes)
from app.jobs_v22.models import utc_now
from app.report_v22.identity_inheritance_contract import MANIFEST_SCHEMA as INHERITED_MANIFEST_SCHEMA
from app.report_v22.customer_review_sample import MANIFEST_SCHEMA as CUSTOMER_REVIEWS_MANIFEST
from app.report_v22.models import StrictModel

logger = logging.getLogger(__name__)


def _freeze_metrics(body, payload=None):
    """Measure HTTPX's JSON encoding without logging source keys or contents."""
    kinds = ("site", "serp", "competitor", "public_gbp", "rendered")
    try:
        size = len(freeze_json_bytes(body if payload is None else payload))
        sources = body.get("p_public_source_canonicals", {})
        sizes = tuple(len(sources[k].encode("utf-8")) if k in sources else 0 for k in kinds)
        schema = body.get("p_manifest", {}).get("schema_version")
        if schema not in {"v22_analysis_input_v1", "v22_analysis_input_v2", "v22_analysis_input_v3", "v22_analysis_input_v4", "v22_analysis_input_v5", "v22_analysis_input_v6", "v22_analysis_input_v7", "v22_analysis_input_v8", "v22_analysis_input_v10", INHERITED_MANIFEST_SCHEMA, CUSTOMER_REVIEWS_MANIFEST}:
            schema = "unknown"
        suffix = str(UUID(str(body.get("p_job_id"))))[-8:]
        return (suffix, size, schema, *sizes)
    except (ValueError, TypeError, AttributeError, OverflowError, RecursionError):
        # Observability must not replace the RPC's own validation or error.
        return ("invalid", -1, "unknown", *(-1 for _ in kinds))


def _log_freeze(phase, elapsed_ms, metrics):
    logger.info("acquisition freeze %s elapsed_ms=%d job_id_suffix=%s input_bytes=%d manifest_schema_version=%s "
        "site_canonical_bytes=%d serp_canonical_bytes=%d competitor_canonical_bytes=%d "
        "public_gbp_canonical_bytes=%d rendered_canonical_bytes=%d", phase, elapsed_ms, *metrics)


def _log_preparation_error(exc, job_id_value):
    # Never interpolate exception text, user_message, request or provider data.
    code = exc.error_code if isinstance(exc, DurableJobError) else "UNEXPECTED_ERROR"
    if not re.fullmatch(r"[A-Z0-9_]{1,120}", code):
        code = "INVALID_ERROR_CODE"
    try:
        suffix = str(UUID(str(job_id_value)))[-8:]
    except ValueError:
        suffix = "invalid"
    logger.warning("acquisition preparation error_code=%s job_id_suffix=%s", code, suffix)


async def _fail_preparation(rpc, receipt, attempt_count, error, pulse, ledger, status_reader=None):
    """Use the existing revision-fenced job event and its transactional refund.

    Called only after the operation and heartbeat have stopped. Read the SQL
    revision BEFORE renewing our preparation lease: that heartbeat increments
    it once. The failure event advances it once more. A takeover, freeze or
    terminal update in between fences this event out; never invent a revision
    or switch to the formal (manifest-bound) failure RPC before freezing.
    """
    status = (await status_reader() if status_reader is not None else
        await rpc.post("get_v22_acquisition_status", dict(p_user_id=str(receipt.user_id), p_job_id=str(receipt.job_id))))
    if (not isinstance(status, dict) or status.get("job_id") != str(receipt.job_id)
            or status.get("run_generation") != receipt.run_generation
            or status.get("status") not in {"queued", "running"}
            or status.get("manifest_exists", False) is not False
            or status.get("lease_owned", True) is not True
            or status.get("charge_reserved", True) is not True
            or type(status.get("revision")) is not int or status["revision"] < 1
            or type(status.get("progress")) is not int or not 0 <= status["progress"] <= 100):
        raise Retry(defer=30)
    # Reject a lost lease or a possibly committed freeze instead of refunding a
    # task that may already have entered formal execution.
    await pulse()
    now = utc_now().isoformat()
    rows = await rpc.post("apply_analysis_job_event", dict(
        p_job_id=str(receipt.job_id), p_case_id=str(receipt.case_id),
        p_revision=status["revision"] + 2, p_status="failed", p_current_stage="failed",
        p_progress=status["progress"], p_attempt_count=attempt_count,
        p_error_code=error.error_code, p_user_message=error.user_message,
        p_cost_counters=(await ledger.snapshot()).root, p_heartbeat_at=now,
        p_completed_at=now, p_run_generation=receipt.run_generation,
        p_deadline_at=receipt.deadline_at.isoformat()))
    if (not isinstance(rows, list) or len(rows) != 1 or rows[0].get("found") is not True
            or rows[0].get("applied") is not True or rows[0].get("terminal_effects_applied") is not True):
        raise Retry(defer=30)


class ClaimedPreparation(StrictModel):
    outcome: str
    attempt_count: int = Field(ge=0, le=10)
    request: dict
    preparation: AcquisitionPreparation

    @model_validator(mode="after")
    def bound(self):
        receipt = self.preparation
        envelope = parse_acquisition_request(self.request)
        req = envelope.analyze_request
        if (self.outcome not in {"claimed", "ready"}
                or (self.outcome == "ready") != (receipt.dispatch is not None)
                or (self.outcome == "claimed" and self.attempt_count < 1)
                or receipt.request_checksum != verified_request_digest(envelope.model_dump(mode="json"))
                or receipt.case_id != req.case_id
                or receipt.business.site_url != str(req.business_identity.site_url)
                or receipt.business.primary_service != req.primary_service
                or receipt.business.target_market != req.target_market.display_name
                or sorted(receipt.business.competitor_sites) != sorted(str(c.website_url) for c in req.competitors)):
            raise ValueError("Invalid preparation claim")
        return self


async def enqueue_acquisition_preparation(*, preparer, queue, submit_dispatch, **identity):
    """Internal intake seam: SQL registration first; replay repairs enqueue gaps."""
    receipt, _ = await begin_acquisition_preparation(preparer.repository, **identity)
    if receipt.dispatch is not None:
        return await submit_dispatch(user_id=receipt.user_id, job_id=receipt.job_id,
            idempotency_key=receipt.idempotency_key, request=receipt.dispatch.request)
    await queue.enqueue(receipt.job_id, receipt.run_generation)
    return receipt


class LeaseCheckpoints(JobCheckpoints):
    """Separate preparation namespace; SQL is checked before checkpoint I/O."""
    def __init__(self, *args, guard, generation, **kwargs):
        super().__init__(*args, **kwargs)
        self.guard = guard
        # SQL, not a formal Redis JobState, owns the preparation generation.
        self.run_generation = generation

    async def get(self, job_id, checkpoint_key):
        await self.guard()
        return await super().get(job_id, checkpoint_key)

    async def save(self, job_id, checkpoint_key, value):
        await self.guard()
        # Each generation has a distinct namespace. NX preserves the first
        # checkpoint; the final source/lease validation is still mandatory.
        result = await self.redis.set(self.keys.checkpoint(job_id, checkpoint_key),
            canonical_json_bytes(value), ex=self.ttl_seconds, nx=True)
        return bool(result)


class LeasedPreparationRpc:
    """Wrap only the freeze call; all validation remains in the real repository."""
    def __init__(self, rpc, *, token, before_freeze, kind="acquisition",
                 max_input_bytes=DEFAULT_FREEZE_MAX_INPUT_BYTES, cost_snapshot=None, recovery=None,
                 archive_key=None, slot=None, serialize_bytes=0):
        self.archive_key, self.slot, self.serialize_bytes = archive_key, slot, serialize_bytes
        self.rpc = rpc
        self.token = token
        self.before_freeze = before_freeze
        self.kind = kind
        self.max_input_bytes = max_input_bytes
        self.cost_snapshot = cost_snapshot
        self.recovery = recovery

    def invalid(self):
        return self.rpc.invalid()

    async def post(self, name, body):
        if name == "prepare_v22_capability_analysis_input":
            counters = await (self.cost_snapshot() if self.cost_snapshot is not None else self.before_freeze())
            payload = dict(p_lease_token=str(self.token), p_cost_counters=counters, p_input=body)
            original_size = self.check_size(payload)
            original_body = body
            if self.archive_key is not None and self.kind in MODES:
                if body["p_manifest"]["mode"] != self.kind:
                    raise self.rpc.invalid()
                body = await pack(body, PrivateSources(self.rpc), self.archive_key.get_secret_value())
            use_slot = self.slot and self.serialize_bytes and original_size >= self.serialize_bytes
            wait_start = monotonic() if use_slot else None
            async with (self.slot if use_slot else nullcontext()):
                waited_ms = int((monotonic() - wait_start) * 1000) if use_slot else 0
                if self.recovery is not None:
                    await self.recovery.arm()
                if use_slot:
                    await self.slot.renew()
                if self.cost_snapshot is not None:
                    counters = await self.before_freeze()
                    if body is not original_body:
                        original_size = self.check_size(dict(payload, p_cost_counters=counters))
                payload = dict(p_lease_token=str(self.token), p_cost_counters=counters, p_input=body)
                size = self.check_size(payload)
                metrics = _freeze_metrics(body, payload)
                archived = "p_archive" in body
                if use_slot or archived:
                    logger.info("freeze transport archived=%s logical_bytes=%d wire_bytes=%d slot_wait_ms=%d",
                                archived, original_size, size, waited_ms)
                _log_freeze("started", 0, metrics)
                started = monotonic()
                try:
                    method = f"freeze_v22_archived_{self.kind}" if archived else f"freeze_v22_{self.kind}_preparation"
                    return await self.rpc.post(method, payload)
                except DurableJobError as exc:
                    if exc.retryable and self.recovery is not None:
                        await self.recovery.reconcile_pending()
                    raise
                finally:
                    _log_freeze("finished", max(int((monotonic()-started)*1000), 0), metrics)
        return await self.rpc.post(name, body)

    def check_size(self, payload):
        size = len(freeze_json_bytes(payload))
        if size > self.max_input_bytes:
            logger.warning("acquisition freeze rejected error_code=V22_CAPABILITY_FREEZE_TOO_LARGE input_bytes=%d max_input_bytes=%d",
                size, self.max_input_bytes)
            raise DeterministicJobError("V22_CAPABILITY_FREEZE_TOO_LARGE",
                "The saved sources are too large to prepare safely. Review the collection scope before starting again.")
        return size


async def prepare_v22_acquisition(ctx, job_id_value: str, run_generation: int):
    try:
        return await _prepare(ctx, job_id_value, run_generation)
    except (Retry, asyncio.CancelledError):
        raise
    except Exception as exc:
        _log_preparation_error(exc, job_id_value)
        raise Retry(defer=30) from None


async def prepare_v22_first_service(ctx, job_id_value: str, run_generation: int):
    try:
        return await _prepare(ctx, job_id_value, run_generation, kind="first_service")
    except (Retry, asyncio.CancelledError):
        raise
    except Exception as exc:
        _log_preparation_error(exc, job_id_value)
        raise Retry(defer=30) from None


async def _prepare(ctx, job_id_value: str, run_generation: int, *, kind="acquisition"):
    preparer = ctx.get(f"capability_{kind}_preparer")
    submit_dispatch = ctx.get("capability_submit_dispatch")
    if preparer is None or submit_dispatch is None:
        # Never fall through to legacy execution when readiness is disabled.
        raise Retry(defer=30)
    job_id = UUID(job_id_value)
    token = uuid4()
    rpc = preparer.repository.rpc
    raw = await rpc.post(f"claim_v22_{kind}_preparation", dict(p_job_id=str(job_id),
        p_run_generation=run_generation, p_lease_token=str(token), p_max_attempts=ctx["max_attempts"]))
    if raw == {"outcome": "inactive"}:
        return
    if raw == {"outcome": "busy"}:
        raise Retry(defer=30)
    try:
        if kind == "first_service":
            from app.jobs_v22.capability_first_service_preparation import ClaimedFirstServicePreparation
            claim = ClaimedFirstServicePreparation.model_validate_json(canonical_json_bytes(raw))
        else:
            claim = ClaimedPreparation.model_validate_json(canonical_json_bytes(raw))
        receipt = claim.preparation
        if receipt.job_id != job_id or receipt.run_generation != run_generation:
            raise ValueError("Invalid generation")
    except (ValueError, TypeError, AttributeError):
        raise rpc.invalid() from None
    if claim.outcome == "ready":
        return await _handoff(submit_dispatch, receipt)

    prefix = ctx["store"].keys.prefix
    ledger = JobCostLedger(ctx["redis"], prefix=prefix, job_id=job_id,
        ttl_seconds=ctx["state_ttl_seconds"], pricing=ctx["cost_pricing"], job_created_at=receipt.created_at,
        require_existing=claim.attempt_count > 1 or bool(receipt.cost_counters))
    # The SQL attempt is recorded BEFORE budget initialization/provider work.
    # A crash here may defer recovery, but cannot reset a spent budget.
    await ledger.ensure()
    ledger.require_existing = True
    stop = asyncio.Event()
    lost = asyncio.Event()
    started = monotonic()
    recorded = False
    pulse_lock = asyncio.Lock()

    async def pulse():
        async with pulse_lock:
            if lost.is_set():
                raise JobLeaseLost()
            ok = await rpc.post(f"heartbeat_v22_{kind}_preparation", dict(p_job_id=str(job_id),
                p_run_generation=run_generation, p_lease_token=str(token),
                p_cost_counters=(await ledger.snapshot()).root))
            if ok is not True:
                lost.set()
                raise JobLeaseLost()

    async def record_attempt():
        nonlocal recorded
        if not recorded:
            await ledger.record_job_attempt(active_elapsed_ms=max(int((monotonic()-started)*1000), 0), phase="preparation")
            recorded = True

    async def before_freeze():
        stop.set()
        await pulse()
        await record_attempt()
        return (await ledger.snapshot()).root

    async def cost_snapshot():
        await record_attempt()
        return (await ledger.snapshot()).root

    async def heartbeat():
        while not stop.is_set():
            try:
                await asyncio.wait_for(stop.wait(), timeout=min(ctx.get("heartbeat_seconds", 20), 20))
            except TimeoutError:
                try:
                    await pulse()
                except Exception:
                    lost.set()
                    return

    if receipt.deadline_at <= utc_now():
        raise Retry(defer=30)
    # Persist the initialized budget before the first external operation.
    await pulse()
    repository = copy(preparer.repository)
    recovery = FreezeRecoveryGuard(rpc=rpc, redis=ctx["redis"], prefix=prefix,
        enhanced=ctx.get("freeze_archive_key") is not None,
        receipt=receipt, token=token, kind=kind, ttl_seconds=ctx["state_ttl_seconds"])
    repository.rpc = LeasedPreparationRpc(rpc, token=token, before_freeze=before_freeze, kind=kind,
        max_input_bytes=ctx.get("capability_freeze_max_input_bytes", DEFAULT_FREEZE_MAX_INPUT_BYTES),
        cost_snapshot=cost_snapshot, recovery=recovery, archive_key=ctx.get("freeze_archive_key"),
        slot=LargeFreezeSlot(ctx["redis"], prefix) if ctx.get("freeze_serialize_bytes") else None,
        serialize_bytes=ctx.get("freeze_serialize_bytes", 0))
    owned = copy(preparer)
    owned.repository = repository
    async def report_stage(stage):
        await pulse()
        ok = await rpc.post("advance_v22_acquisition_stage", dict(p_job_id=str(job_id),
            p_run_generation=run_generation, p_lease_token=str(token), p_stage=stage))
        if ok is not True:
            lost.set()
            raise JobLeaseLost()

    checkpoints = LeaseCheckpoints(ctx["redis"], prefix=f"{prefix}:{kind}:{run_generation}",
        ttl_seconds=ctx["state_ttl_seconds"], generation=run_generation, guard=pulse,
        progress_reporter=report_stage if kind == "acquisition" else None)
    heartbeat_task = asyncio.create_task(heartbeat())
    lost_task = asyncio.create_task(lost.wait())
    async def prepare_owned():
        await recovery.reconcile_pending()
        return await owned.prepare(user_id=receipt.user_id, job_id=job_id,
            idempotency_key=receipt.idempotency_key, business_version_id=receipt.business.id,
            request=claim.request, checkpoints=checkpoints, cost_ledger=ledger)

    operation = asyncio.create_task(prepare_owned())
    try:
        remaining = max((receipt.deadline_at-utc_now()).total_seconds(), 0)
        done, _ = await asyncio.wait({operation, lost_task}, timeout=remaining, return_when=asyncio.FIRST_COMPLETED)
        if operation not in done or lost.is_set():
            raise JobLeaseLost()
        dispatch = operation.result()
        return await _handoff(submit_dispatch, receipt.model_copy(update={"dispatch": dispatch}))
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        _log_preparation_error(exc, job_id)
        if (isinstance(exc, DurableJobError) and not exc.retryable and not isinstance(exc, JobLeaseLost)
                and (kind == "acquisition" or exc.error_code in {
                    "V22_CAPABILITY_FREEZE_TOO_LARGE", "V22_CAPABILITY_FREEZE_DATABASE_RESTARTED"})):
            stop.set()
            for task in (operation, heartbeat_task, lost_task):
                task.cancel()
            await asyncio.gather(operation, heartbeat_task, lost_task, return_exceptions=True)
            await record_attempt()
            return await _fail_preparation(rpc, receipt, claim.attempt_count, exc, pulse, ledger,
                status_reader=recovery.observe if kind == "first_service" or recovery.enhanced else None)
        # Unknown freeze/handoff outcomes and lease loss still require SQL
        # recovery, never a speculative refund. Transient failures retry.
        raise Retry(defer=30) from None
    finally:
        stop.set()
        for task in (operation, heartbeat_task, lost_task):
            task.cancel()
        await asyncio.gather(operation, heartbeat_task, lost_task, return_exceptions=True)
        if not recorded:
            try:
                await record_attempt()
                await pulse()
            except Exception:
                pass  # Do not mask cancellation; SQL deadline remains authoritative.


async def _handoff(submit_dispatch, receipt):
    return await submit_dispatch(user_id=receipt.user_id, job_id=receipt.job_id,
        idempotency_key=receipt.idempotency_key, request=receipt.dispatch.request)
