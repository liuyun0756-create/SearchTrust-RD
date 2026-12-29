"""Offline cross-repository grid discovery → saved SEO selection → analysis intake."""

from datetime import datetime, timezone
import os
from pathlib import Path
import shutil
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest

from app.core.config import settings
from app.jobs_v22.capability_acquisition_intake import submit_acquisition
from app.jobs_v22.capability_first_service_preparation import begin_first_service_preparation
from app.jobs_v22.capability_input_repository import SupabaseCapabilityInputRepository
from app.jobs_v22.digest import canonical_json_bytes, verified_canonical_json_bytes, verified_request_digest
from app.jobs_v22.first_service_collection_models import FirstServiceCollectionEnvelope, FirstServiceCollectionRequest
from app.jobs_v22.first_service_discovery_repository import FirstServiceDiscoveryRepository
from app.jobs_v22.target_keywords import TargetKeywordBinding
from test_p0_08_gold import deny_network
from test_p1_01_sql_preparation import LocalSql, SqlError
from test_v22_competitor_models import JOB_ID
from test_v22_competitor_selection import analyze_request
from test_v22_grid_rivals import LINES, discover, replay
from test_v22_local_rank_grid import Harness


@pytest.fixture
def database(monkeypatch):
    workspace = Path(os.environ.get("SEARCHTRUST_SQL_WORKSPACE", Path(__file__).resolve().parents[2] / "search-trust"))
    if not shutil.which("node") or not (workspace / "node_modules/@electric-sql/pglite").exists():
        pytest.skip("Requires the sibling frontend migration workspace, Node and PGlite.")
    deny_network(monkeypatch)
    monkeypatch.setattr(settings, "V22_LOCAL_GRID_ENABLED", True)
    db = LocalSql(workspace, Path(__file__).parent / "support/a3_sql_replay.mjs")
    try:
        yield db
    finally:
        db.close()


def seed_private_sources(db, user, case, snapshots=()):
    """Two valid local source bindings, with dummy ciphertext; no provider IO."""
    def execute(sql, *params):
        db.command(dict(op="query", sql=sql, parameters=params))

    connection = str(uuid4())
    execute("""insert into google_connections(id,user_id,google_subject,granted_scopes,access_token_ciphertext,
        access_token_iv,access_token_auth_tag,refresh_token_ciphertext,refresh_token_iv,refresh_token_auth_tag,
        encryption_key_version,token_expires_at)
        values($1,$2,$3,array['openid','email','profile','https://www.googleapis.com/auth/webmasters.readonly',
        'https://www.googleapis.com/auth/analytics.readonly'],decode('01','hex'),decode('02','hex'),
        decode('03','hex'),decode('04','hex'),decode('05','hex'),decode('06','hex'),'test-key',now()+interval '1 hour')""",
        connection, user, user)
    refs = {}
    for kind in ("gsc", "ga4"):
        binding, resource, snapshot_id = str(uuid4()), kind + "-resource", str(uuid4())
        sample = next((s for s in snapshots if s.source_type == kind), None)
        if sample:
            resource = sample.external_resource_id
        execute("""insert into case_source_bindings(id,case_id,connection_id,source_type,external_resource_id,
            external_resource_name,identity_match_status,health_status,confirmed_by_user_id,confirmed_at)
            values($1,$2,$3,$4,$5,'Offline resource','matched','healthy',$6,now())""",
            binding, case, connection, kind, resource, user)
        payload = dict(schema_version=kind + "_sync_v1", resource_id=resource, identity_match_status="matched",
                       health_status="healthy", completed_at=datetime.now(timezone.utc).isoformat())
        if sample:
            payload = sample.normalized_payload
        execute("""insert into data_snapshots(id,case_id,binding_id,source_type,schema_version,fetched_at,
            expires_at,sync_trigger,health_status,normalized_payload,payload_checksum,coverage_start,coverage_end,
            provider_request_context,health_reasons) values($1,$2,$3,$4,$5,now(),now()+interval '1 hour','report_generation',
            'healthy',$6,$7,coalesce($9::date,current_date),coalesce($10::date,current_date),$8,$11)""", snapshot_id, case, binding, kind, payload["schema_version"],
            canonical_json_bytes(payload).decode(), verified_request_digest(payload),
            canonical_json_bytes(dict(external_resource_id=resource)).decode(),
            str(sample.coverage_start) if sample else None, str(sample.coverage_end) if sample else None,
            canonical_json_bytes(sample.health_reasons if sample else []).decode())
        refs[f"p_{kind}_snapshot_id"] = snapshot_id
    return refs


@pytest.mark.anyio
@pytest.mark.parametrize("anyio_backend", ["asyncio"])
@pytest.mark.parametrize("flow", ["acquisition", "first_service"])
async def test_saved_grid_alternate_reaches_analysis(database, flow):
    await saved_grid_intake(database, flow, Harness(replay, lines=LINES))


async def saved_grid_intake(db, flow, run, *, comparison=False, snapshots=()):
    req = run.request
    body = req.model_dump(mode="json")
    assert body["local_rank_grid"] == LINES
    owner, workflow, case = uuid4(), uuid4(), str(req.case_id)
    who = dict(p_user_id=str(owner), p_case_id=case)
    work = dict(**who, p_workflow_id=str(workflow))
    reserve = dict(**work, p_discovery_job_id=str(JOB_ID))
    db.command(dict(op="init", seed=dict(owner=str(owner), caseId=case, identity=body["business_identity"],
        service=req.primary_service, market=body["target_market"])))
    db.command(dict(op="grid_change"))  # unchanged #47 SQL on top of the complete frontend migrations
    if comparison:
        db.command(dict(op="comparison_change"))
        db.command(dict(op="actions_change"))
    token = uuid4()
    if flow == "first_service":
        refs = seed_private_sources(db, str(owner), case, snapshots)
        # The browser never sets the worker's device, language or supplement defaults.
        for key in ("search_device", "search_language", "supplemental_website_urls"):
            body.pop(key)
        await db.post("reserve_v22_first_service_discovery", dict(**reserve, **refs,
            p_idempotency_key=str(workflow), p_request=body))
        saved = await db.post("get_v22_first_service_workspace", who)
        assert saved["request"] == body and saved["workflow"]["phase"] == "discovering"
        discovery_repo = FirstServiceDiscoveryRepository(url="https://unused.invalid", service_role_key="local", http_client=None)
        discovery_repo.rpc = db
        dispatched = await discovery_repo.claim(workflow, uuid4())
        assert dispatched.request == req
        claimed = await discovery_repo.claim(workflow, uuid4(), discovery_job_id=JOB_ID)
        assert claimed.request == req
        run.request = claimed.request
    else:
        scope = dict(primary_service=req.primary_service, target_market=body["target_market"])
        planning = dict(schema_version="v22_planning_settings_v2", priority=None, target_pages=[],
            execution_conditions=dict(capacity="unknown", publishing_access="unknown"), keyword_scope=scope,
            target_keywords=[dict(query=q, origin="seo", suggestion_refs=[]) for q in req.queries],
            keyword_confirmation=None)
        await db.post("save_v22_case_planning_settings", dict(**who, p_expected_revision=0, p_settings=planning))
        await db.post("start_v22_prospect_discovery_with_keywords", dict(**reserve, p_workflow_idempotency_key=str(workflow),
            p_task_idempotency_key=str(JOB_ID), p_planning_revision=1,
            p_queries_canonical=canonical_json_bytes(req.queries).decode(), p_keyword_scope=scope))

    now = datetime.now(timezone.utc)
    run.service.clock = run.stage.clock = lambda: now
    verifier = await discover(run, now)
    found = (await verifier.store.require_state(JOB_ID)).result
    assert found.local_rank_grid_rivals.alternates[0].source == "grid"
    assert found.candidates[3].business_name == "Spring Plumbing"
    if flow == "first_service":
        await discovery_repo.finish(claimed, found)
        saved = await db.post("get_v22_first_service_workspace", who)
        assert saved["workflow"]["phase"] == "awaiting_confirmation"
        assert saved["result"] == found.model_dump(mode="json")
        found = type(found).model_validate_json(canonical_json_bytes(saved["result"]))

    # SEO replaces the third default with the grid alternate absent from the 14z panel.
    request = analyze_request(req, found.candidates[:2] + found.candidates[3:4])
    request.local_rank_grid = req.local_rank_grid
    link = await verifier.verify(discovery_id=JOB_ID, request=request, now=now)
    if flow == "acquisition":
        repo = SupabaseCapabilityInputRepository(url="https://unused.invalid", service_role_key="local", http_client=None)
        repo.rpc = db
        job, queue = uuid4(), SimpleNamespace(enqueue=AsyncMock())
        binding = TargetKeywordBinding(queries=req.queries, queries_digest=verified_request_digest(req.queries),
                                       planning_revision=1)
        status = await submit_acquisition(repository=repo, verifier=verifier, queue=queue, user_id=owner,
            job_id=job, workflow_id=workflow, discovery_id=JOB_ID, idempotency_key="grid-sql-analysis",
            previous_job_id=None, request=request, now=now, planning_revision=1, target_keywords=binding)
        assert status.job_id == job and status.status == "queued"
        queue.enqueue.assert_awaited_once_with(job, 1)
        claim = await db.post("claim_v22_acquisition_preparation", dict(p_job_id=str(job), p_run_generation=1,
            p_lease_token=str(token), p_max_attempts=3))
        assert claim["outcome"] == "claimed"
        envelope = db.command(dict(op="inspect"))["preparations"][0]["request"]
        confirmed = envelope["analyze_request"]
    else:
        collection = FirstServiceCollectionRequest.model_validate_json(canonical_json_bytes(
            request.model_dump(mode="json", include=set(FirstServiceCollectionRequest.model_fields))))
        proposed = FirstServiceCollectionEnvelope(schema_version="v22_first_service_collection_v1",
            collection_request=collection, competitor_discovery=link).model_dump(mode="json")

        async def confirm(value):
            await db.post("confirm_v22_first_service_entry", dict(**reserve, **refs,
                p_request_canonical=verified_canonical_json_bytes(value).decode()))

        changed = {**proposed, "competitor_discovery": {**proposed["competitor_discovery"],
                   "candidate_digest": "sha256:" + "0" * 64}}
        with pytest.raises(SqlError, match="CONFLICT"):
            await confirm(changed)
        await confirm(proposed)
        saved = await db.post("get_v22_first_service_workspace", who)
        assert saved["workflow"]["phase"] == "analyzing"
        envelope = saved["collection"]
        assert envelope == proposed
        row, = db.command(dict(op="query", sql="select business_version_id from capability_first_service_collections where job_id=$1",
                               parameters=[str(workflow)]))
        receipt, replayed = await begin_first_service_preparation(SimpleNamespace(rpc=db), user_id=owner,
            job_id=workflow, idempotency_key=str(workflow), business_version_id=UUID(row["business_version_id"]),
            request=envelope)
        assert receipt.job_id == workflow
        assert await verifier.verify(discovery_id=JOB_ID, request=replayed.collection_request, now=now) == link
        confirmed = envelope["collection_request"]
        job = workflow
        if comparison:
            claim = await db.post("claim_v22_first_service_preparation", dict(p_job_id=str(job), p_run_generation=1,
                p_lease_token=str(token), p_max_attempts=3))
            assert claim["outcome"] == "claimed"

    assert confirmed["local_rank_grid"] == LINES
    assert confirmed["competitors"] == request.model_dump(mode="json")["competitors"]
    assert envelope["competitor_discovery"]["candidate_digest"] == found.candidate_digest
    assert envelope["competitor_discovery"]["local_rank_grid_snapshot"] == found.local_rank_grid_snapshot.model_dump(mode="json")
    if comparison:
        return SimpleNamespace(owner=owner, job=job, request=request, token=token, verifier=verifier,
                               found=found, envelope=envelope, receipt=claim["preparation"])
