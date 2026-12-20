"""Offline first-service equivalence and crash-recovery fences."""

import gzip
import json
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import httpx
import pytest
from fakeredis.aioredis import FakeRedis
from pydantic import SecretStr

from app.jobs_v22.capability_acquisition_input import _build_collected_input
from app.jobs_v22.capability_acquisition_worker import LeasedPreparationRpc
from app.jobs_v22.capability_input_repository import (
    SupabaseCapabilityInputRepository,
    require_frozen_capability_input,
)
from app.jobs_v22.capability_runtime_models import CapabilityTaskRequest
from app.jobs_v22.digest import canonical_json_bytes
from app.jobs_v22.errors import DeterministicJobError, JobLeaseLost, TransientJobError
from app.jobs_v22.freeze_archive import PrivateSources, archived, restore
from app.jobs_v22.freeze_safety import FreezeRecoveryGuard
from app.report_v22.capability_service import build_service_capability_report
from site_business_helpers import business_html, source
from test_v22_first_service_preparation import inputs
from test_v22_freeze_archive import Local, KEY


@pytest.fixture
def anyio_backend():
    return "asyncio"


async def compare_report(client, key, html):
    with patch("test_v22_capability_acquisition_preparation.site", return_value=source(html)):
        args, _, _ = inputs()
    m, q = _build_collected_input(**args)
    expected = build_service_capability_report(m, q)
    assert {"gsc", "ga4", "site"} <= {e.source_kind for e in expected.evidence}
    repo = SupabaseCapabilityInputRepository(
        url="https://offline.invalid", service_role_key=key[0], http_client=client
    )
    raw = repo.rpc
    raw.post = AsyncMock(
        return_value=dict(
            manifest_id=str(m.id),
            input_checksum=m.input_checksum,
            generation_input_checksum=m.generation_input_checksum,
        )
    )
    repo.rpc = LeasedPreparationRpc(
        raw,
        token=uuid4(),
        kind="first_service",
        before_freeze=AsyncMock(return_value={}),
        archive_key=SecretStr(key[1]),
    )
    await repo.prepare(manifest=m, request=q, run_generation=1)
    method, envelope = raw.post.call_args.args
    assert method == "freeze_v22_archived_first_service"
    body = envelope["p_input"]
    assert "p_generation_canonical" not in body and set(body["p_archive"]) == {"generation", "site"}
    reduced = deepcopy(body["p_recipe"]["request"])
    original = q.model_dump(mode="json")
    for src in reduced["public_input"]["evidence_input"]["sources"]:
        src["payload"] = json.loads(body["p_public_source_canonicals"][src["kind"]])
        if src.get("shared_snapshot") is not None:
            src["shared_snapshot"]["snapshot"] = src["payload"]
    for header, private in zip(
        reduced["first_party_input"]["snapshots"], original["first_party_input"]["snapshots"], strict=True
    ):
        assert "normalized_payload" not in header and "raw_payload" not in header
        assert header["snapshot_id"] == private["snapshot_id"]
        header.update(normalized_payload=private["normalized_payload"], raw_payload=private["raw_payload"])
    assert archived(reduced["public_input"])
    repo.rpc = raw
    raw.post = AsyncMock(
        return_value=dict(
            schema_version="v22_capability_resolved_input_v1",
            manifest=body["p_manifest"],
            request=reduced,
            previous_report=None,
            completed_report=None,
            run_generation=1,
        )
    )
    task = CapabilityTaskRequest(
        case_id=m.case_id, manifest_id=m.id, input_checksum=m.input_checksum, report_type="verified_execution"
    )
    frozen = await repo.resolve(job_id=m.job_id, request=task, run_generation=1)
    require_frozen_capability_input(frozen, run_generation=1)
    assert canonical_json_bytes(q) == canonical_json_bytes(frozen.request)
    actual = build_service_capability_report(frozen.manifest, frozen.request)
    assert canonical_json_bytes(expected) == canonical_json_bytes(actual)
    corrupted = deepcopy(reduced)
    corrupted["first_party_input"]["snapshots"][0]["normalized_payload"] = {}
    with pytest.raises(TransientJobError):
        await restore(corrupted, body["p_manifest"], PrivateSources(raw))
    return original, actual


@pytest.mark.anyio
@pytest.mark.parametrize("html", [business_html(), business_html(telephone=None), "<h1>水管维修</h1>"])
async def test_service_archive_does_not_change_report_or_upload_private_metrics(html):
    storage = Local()
    async with httpx.AsyncClient(transport=httpx.MockTransport(storage)) as client:
        q, _ = await compare_report(client, ("offline", KEY), html + "<!--" + "x" * 20000 + "-->")
    assert len(storage.objects) == 1
    name, obj = next(iter(storage.objects.items()))
    assert "/site/" in name
    site = next(s for s in q["public_input"]["evidence_input"]["sources"] if s["kind"] == "site")
    assert json.loads(gzip.decompress(obj)) == site["payload"]


@pytest.mark.anyio
@pytest.mark.parametrize(
    "scenario",
    ["pending", "committed", "refunded", "taken_over", "probe_lost", "invalid_epoch", "new_worker"],
)
async def test_crash_without_postmaster_restart_never_authorizes_duplicate_or_speculative_refund(scenario):
    redis = FakeRedis()
    r = SimpleNamespace(job_id=uuid4(), case_id=uuid4(), user_id=uuid4(), run_generation=1)
    state = dict(
        job_id=str(r.job_id),
        run_generation=1,
        status="running",
        database_started_at="2026-12-18T00:00:00Z",
        lease_owned=True,
        manifest_exists=False,
        charge_reserved=True,
        recovery_epoch=str(uuid4()),
    )
    rpc = SimpleNamespace(post=AsyncMock(return_value=state))
    args = dict(
        rpc=rpc, redis=redis, receipt=r, prefix="test", kind="first_service", token=uuid4(), ttl_seconds=120
    )
    guard = FreezeRecoveryGuard(**args, enhanced=True)
    try:
        await guard.arm()
        saved = await redis.get(guard.key)
        assert json.loads(saved)["version"] == 2
        state["recovery_epoch"] = str(uuid4())
        expected = DeterministicJobError
        if scenario == "committed":
            state.update(manifest_exists=True, charge_reserved=False)
            expected = JobLeaseLost
        elif scenario == "taken_over":
            state.update(lease_owned=False)
            expected = JobLeaseLost
        elif scenario == "refunded":
            state.update(charge_reserved=False)
            expected = TransientJobError
        elif scenario == "probe_lost":
            rpc.post.return_value = None
            expected = TransientJobError
        elif scenario == "invalid_epoch":
            del state["recovery_epoch"]
            expected = TransientJobError
        elif scenario == "new_worker":
            guard = FreezeRecoveryGuard(**args)
        with pytest.raises(expected) as error:
            await guard.reconcile_pending()
        if expected is DeterministicJobError:
            assert error.value.error_code == "V22_CAPABILITY_FREEZE_DATABASE_RESTARTED"
        assert await redis.get(guard.key) == saved
        assert all(c.args[0] == "inspect_v22_freeze_state" for c in rpc.post.call_args_list)
    finally:
        await redis.aclose()
