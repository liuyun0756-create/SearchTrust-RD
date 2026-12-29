"""Run acquisition before a Case has any report, using the actual migrated SQL."""
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import shutil
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

from fakeredis.aioredis import FakeRedis
import pytest

from app.core.config import settings
from app.jobs_v22.capability_acquisition_intake import submit_acquisition
from app.jobs_v22.capability_acquisition_preparation import CapabilityAcquisitionPreparer
from app.jobs_v22.capability_acquisition_worker import LeasedPreparationRpc
from app.jobs_v22.capability_input_repository import SupabaseCapabilityInputRepository
from app.jobs_v22.capability_public_stage import CheckpointedCapabilityPublicStage
from app.jobs_v22.capability_result_persistence import SupabaseCapabilityResultPersister
from app.jobs_v22.checkpoints import JobCheckpoints
from app.jobs_v22.cost_models import ALLOWED_COUNTER_KEYS
from app.jobs_v22.digest import request_digest
from test_p0_08_gold import deny_network
from test_p1_01_sql_preparation import LocalSql, SqlError, compressed_collection
from test_v22_capability_acquisition_preparation import inputs


@pytest.mark.anyio
@pytest.mark.parametrize("anyio_backend", ["asyncio"])
@pytest.mark.parametrize("with_grid", [False, True])
async def test_first_prospect_uses_immutable_preflight_pin_through_store(monkeypatch, with_grid):
    workspace = Path(os.environ.get("SEARCHTRUST_SQL_WORKSPACE", Path(__file__).resolve().parents[2] / "search-trust"))
    if not shutil.which("node") or not (workspace / "node_modules/@electric-sql/pglite").exists():
        pytest.skip("Real SQL replay requires Node, the frontend migration workspace, and PGlite.")
    if not (workspace / "supabase/migrations/20261123100000_pin_preflight_gbp_branch.sql").is_file():
        pytest.skip("The matching frontend GBP branch migration is required.")

    monkeypatch.setattr(settings, "V22_TARGET_KEYWORDS_ENABLED", False)
    monkeypatch.setattr(settings, "V22_LOCAL_GRID_ENABLED", with_grid)
    deny_network(monkeypatch)
    args, envelope, _ = inputs()
    req = envelope.analyze_request
    owner, job, workflow = args["user_id"], args["job_id"], uuid4()
    case = req.case_id
    found = envelope.competitor_discovery
    now = datetime.now(timezone.utc)
    profile = args["collected"].customer_public_gbp.snapshot.record
    evidence = dict(preflight_id=str(uuid4()), observed_at=(now-timedelta(minutes=1)).isoformat(),
        expires_at=(now+timedelta(minutes=15)).isoformat(), branch_ref="12345",
        public_gbp_url=str(req.business_identity.public_gbp_url), domain=req.business_identity.normalized_domain,
        entity_keys={key.kind:key.value for key in profile.observed_entity_keys}, gbp_website_url=str(profile.fields.website_url.value),
        gbp_phone=profile.fields.phone.value, gbp_address=profile.fields.address.value, country_code=req.target_market.country_code,
        phone_matched=False, mode_material=[], mode_evidence_complete=True)
    bridge = LocalSql(workspace, Path(__file__).parent / "support/a3_sql_replay.mjs")
    redis = FakeRedis(decode_responses=False)
    try:
        bridge.command(dict(op="init", seed=dict(owner=str(owner), caseId=str(case),
            identity=req.business_identity.model_dump(mode="json"), service=req.primary_service,
            market=req.target_market.model_dump(mode="json"))))
        if with_grid:
            from test_v22_local_rank_grid import Harness, LINES
            from app.competitors_v22.selection import analysis_discovery_input_digest
            from app.local_rank_grid.contracts import GridBusiness

            grid = Harness(lines=LINES[:1])
            req.local_rank_grid = [GridBusiness(**LINES[0])]
            grid.request = grid.request.model_copy(update={"business_identity": req.business_identity,
                "primary_service": req.primary_service, "queries": req.queries, "target_market": req.target_market})
            snapshot = await grid.run(profile=False)
            # The SQL case confirms CID 12345, not the Patriot fixture. Archive the
            # charged mismatch and city fallback without changing the public report.
            assert snapshot.center.lookup_attempts == 1 and snapshot.request_count == 10
            assert snapshot.center.fallback_reason == "id_mismatch" and not snapshot.distance_check_eligible
            assert snapshot.input_digest == analysis_discovery_input_digest(req)
            found.local_rank_grid_snapshot = snapshot.reference()
            args["collected"].discovery.local_rank_grid_snapshot = snapshot.reference()
            args["collected"].discovery.input_digest = snapshot.input_digest
            args["collected"].shared_market.input_digest = snapshot.input_digest
            previous = _sql_definitions(bridge)
            bridge.command(dict(op="grid_change"))
            migrated = _sql_definitions(bridge)
            bridge.command(dict(op="grid_change", rollback=True))
            assert _sql_definitions(bridge) == previous
            bridge.command(dict(op="grid_change"))
            assert _sql_definitions(bridge) == migrated
            bridge.command(dict(op="comparison_change"))
        save = dict(p_user_id=str(owner), p_case_id=str(case), p_request_id=str(uuid4()), p_evidence=evidence,
            p_reason="Verified branch using the saved website evidence", p_operating_mode=None, p_customers_can_visit=False)
        receipt = await bridge.post("save_v22_preflight_branch_confirmation", save)
        assert receipt == await bridge.post("save_v22_preflight_branch_confirmation", save)
        reserve = dict(p_user_id=str(owner), p_case_id=str(case), p_workflow_id=str(workflow), p_discovery_job_id=str(found.discovery_id),
            p_workflow_idempotency_key="sql-branch-workflow", p_task_idempotency_key="sql-branch-discovery",
            p_confirmation_id=receipt["id"], p_public_gbp_url=evidence["public_gbp_url"], p_planning_revision=None,
            p_queries_canonical=None, p_keyword_scope=None)
        await bridge.post("start_v22_prospect_discovery_with_branch", reserve)
        later = await bridge.post("save_v22_preflight_branch_confirmation", {**save, "p_request_id":str(uuid4())})
        assert later["revision"] == 2
        with pytest.raises(SqlError, match="GBP_BRANCH_CONFLICT"):
            await bridge.post("start_v22_prospect_discovery_with_branch", {**reserve, "p_confirmation_id":later["id"]})
        reservation = await bridge.post("start_v22_prospect_discovery_with_branch", reserve)
        assert reservation["idempotent"] and reservation["credit_balance"] == 2
        verify = SimpleNamespace(verify=AsyncMock(return_value=found))
        if with_grid:
            verify.market_store = grid.market_store
        repo = SupabaseCapabilityInputRepository(url="https://unused.example",service_role_key="local-test",http_client=None)
        repo.rpc = bridge
        status = await submit_acquisition(repository=repo, verifier=verify, queue=SimpleNamespace(enqueue=AsyncMock()),
            user_id=owner, job_id=job, workflow_id=workflow, discovery_id=found.discovery_id,
            idempotency_key="sql-branch-analysis", previous_job_id=None, request=req, now=datetime.now(timezone.utc),
            planning_revision=None)
        assert status.job_id == job
        token = uuid4()
        claim = await bridge.post("claim_v22_acquisition_preparation", dict(p_job_id=str(job), p_run_generation=1,
            p_lease_token=str(token), p_max_attempts=3))
        prep = claim["preparation"]
        created = datetime.fromisoformat(prep["created_at"])
        collected = compressed_collection(args["collected"], old_start=args["created_at"], old_end=args["now"], created=created)

        async def costs():
            return {**dict.fromkeys(ALLOWED_COUNTER_KEYS,0), "cost_schema_version":1, "cost_ledger_revision":3}

        repo.rpc = LeasedPreparationRpc(bridge, token=token, before_freeze=costs)
        dispatch = await CapabilityAcquisitionPreparer(repository=repo, collector=SimpleNamespace(collect_sources=AsyncMock(return_value=collected)),
            discovery_verifier=verify).prepare(user_id=owner, job_id=job, idempotency_key="sql-branch-analysis",
            business_version_id=UUID(prep["business"]["id"]), request=envelope, checkpoints=SimpleNamespace(run_generation=1),
            cost_ledger=SimpleNamespace(job_id=job,job_created_at=created))
        frozen = await repo.resolve(job_id=job,request=dispatch.request.capability_request,run_generation=1)
        proof = frozen.manifest.identity_inheritance
        assert proof.source_identity_version_id == UUID(receipt["id"])
        assert (proof.branch, proof.operating_model, proof.visits) == ("retained", "needs_confirmation", "not_previously_confirmed")
        # A thirty-minute crawl must not invalidate a reservation made within the TTL.
        if (workspace / "supabase/migrations/20261222100000_branch_reservation_window.sql").exists():
            state = bridge.command(dict(op="inspect"))
            late = {**state["manifests"][0]["payload"], "evaluated_at": (now+timedelta(minutes=30)).isoformat()}
            import json
            validate = """select public.validate_v22_preflight_branch_pin(
                public.get_v22_acquisition_preflight_branch_pin($1,$2,$3),$4::jsonb,$5::jsonb)"""
            def verify_bound(payload):
                return bridge.command(dict(op="query", sql=validate, parameters=[
                    str(owner), str(case), str(job), json.dumps(payload), frozen.request.model_dump_json()]))
            assert len(verify_bound(late)) == 1
            with pytest.raises(SqlError, match="CAPABILITY_PREPARATION_CONFLICT"):
                verify_bound({**late, "job_id":str(uuid4())})
            assert bridge.command(dict(op="inspect"))["ledger"] == state["ledger"]
        for source in frozen.request.evidence_input.sources:
            assert request_digest(source.payload) == source.binding.payload_checksum
        report = await CheckpointedCapabilityPublicStage().build(job_id=job, manifest=frozen.manifest, request=frozen.request,
            checkpoints=JobCheckpoints(redis,prefix="local-preflight-branch",ttl_seconds=600))
        persister = SupabaseCapabilityResultPersister(url="https://unused.example",service_role_key="local-test",http_client=None)
        persister.rpc = bridge
        completion = await persister.persist(user_id=owner,case_id=case,job_id=job,run_generation=1,manifest=frozen.manifest,report=report)
        assert completion.report_id == job and report.schema_version == "2.2.16"
        if with_grid:
            await _verify_private_grid(bridge, snapshot, frozen, report, previous)
    finally:
        await redis.aclose()
        bridge.close()


def _sql_definitions(bridge):
    return bridge.command(dict(op="query", sql="""
        select md5(pg_get_functiondef(oid)) as body,proacl::text from pg_proc where proname in
        ('reserve_v22_first_service_discovery_base','guard_v22_first_service_collection_discovery',
         'begin_v22_first_service_collection') order by oid
    """, parameters=[]))


async def _verify_private_grid(bridge, snapshot, frozen, report, previous):
    from app.local_rank_grid.manifest import AnalysisInputManifestV16
    from app.local_rank_grid.models import LocalRankGridSnapshot
    from app.jobs_v22.digest import canonical_json_bytes

    def query(sql):
        return bridge.command(dict(op="query", sql=sql, parameters=[]))

    rows = query("""select m.payload as manifest,g.payload as grid from local_rank_grid_manifests m
                    join local_rank_grid_snapshots g on g.id=m.snapshot_id""")
    assert len(rows) == 1
    private = AnalysisInputManifestV16.model_validate_json(canonical_json_bytes(rows[0]["manifest"]))
    assert private.report_manifest == frozen.manifest == report.input_manifest
    assert private.local_rank_grid_snapshot == snapshot.reference()
    assert LocalRankGridSnapshot.model_validate_json(canonical_json_bytes(rows[0]["grid"])) == snapshot
    assert "local_rank_grid" not in report.model_dump_json()
    assert query("""select has_table_privilege('anon','local_rank_grid_snapshots','select') as anon,
        has_table_privilege('authenticated','local_rank_grid_manifests','select') as customer,
        has_table_privilege('service_role','local_rank_grid_snapshots','update') as write,
        has_function_privilege('authenticated','archive_v22_local_rank_grid(text,text)','execute') as invoke""") == [
            dict(anon=False, customer=False, write=False, invoke=False)]
    ledger = bridge.command(dict(op="inspect"))["ledger"]
    assert len(ledger) == 1
    rpc, = [body for name, body in bridge.calls if name == "archive_v22_local_rank_grid"]
    assert await bridge.post("archive_v22_local_rank_grid", rpc) == private.input_checksum
    with pytest.raises(SqlError, match="LOCAL_GRID_BINDING_INVALID"):
        await bridge.post("archive_v22_local_rank_grid", {
            **rpc, "p_snapshot_canonical": rpc["p_snapshot_canonical"] + " "})
    assert bridge.command(dict(op="inspect"))["ledger"] == ledger
    bridge.command(dict(op="comparison_change", rollback=True))
    bridge.command(dict(op="grid_change", rollback=True))
    assert _sql_definitions(bridge) == previous
    assert query("select count(*)::int as n from local_rank_grid_snapshots") == [{"n": 1}]
    bridge.command(dict(op="grid_change"))
    bridge.command(dict(op="comparison_change"))
    assert await bridge.post("archive_v22_local_rank_grid", rpc) == private.input_checksum
