"""Offline PGlite replay through both real preparation, freeze and archive RPCs."""

from dataclasses import replace
from datetime import datetime
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest

from app.competitors_v22.map_panel import cid_of
from app.jobs_v22.capability_acquisition_preparation import CapabilityAcquisitionPreparer
from app.jobs_v22.capability_acquisition_worker import LeasedPreparationRpc
from app.jobs_v22.capability_first_service_preparation import CapabilityFirstServicePreparer
from app.jobs_v22.capability_input_repository import SupabaseCapabilityInputRepository
from app.jobs_v22.cost_models import ALLOWED_COUNTER_KEYS
from app.jobs_v22.digest import canonical_json_bytes, request_digest
from app.local_rank_grid.comparison_models import LocalGridComparison
from app.report_v22.capability_public import build_public_capability_report
from app.report_v22.capability_service import build_service_capability_report
from app.report_v22.public_gbp_models import CustomerPublicGbpSnapshotV2, PublicGbpEntityKey
from test_p1_01_sql_preparation import SqlError, compressed_collection
from test_v22_first_service_preparation import inputs
from test_v22_grid_distance import LINES, Harness, replay_comparison
from test_v22_grid_rivals_sql import database, saved_grid_intake


ARCHIVE = "archive_v22_local_grid_comparison"


def query(db, sql):
    return db.command(dict(op="query", sql=sql, parameters=[]))


async def saved_sources(args, state, created):
    value = compressed_collection(args["collected"], old_start=args["created_at"], old_end=args["now"], created=created)
    req, discovery = state.request, state.found
    shared = await state.verifier.market_store.get(input_digest=discovery.input_digest, now=created,
                                                    snapshot_id=discovery.market_snapshot_id)
    public = value.customer_public_gbp
    url = req.business_identity.public_gbp_url
    keys = [PublicGbpEntityKey(kind="cid", value=cid_of(url))]
    for target in (public.reference, public.snapshot.request_target):
        target.public_gbp_url, target.entity_keys = url, keys
    public.snapshot.record.observed_entity_keys = keys
    public.snapshot.record.observed_public_gbp_url = url
    public.snapshot.subject_reference_checksum = request_digest(public.reference)
    payload = public.snapshot.model_dump(mode="json")
    payload["schema_version"] = "customer_public_gbp_snapshot_v2"
    payload["record"]["fields"].update({
        key: dict(state="observed" if value is not None else "not_returned", value=value)
        for key, value in dict(rating=4.4, review_count=80, categories=["Plumber"],
                               operating_hours=None, hours=None, photo_count=None).items()
    })
    public.snapshot = CustomerPublicGbpSnapshotV2.model_validate_json(canonical_json_bytes(payload))
    public.schema_version = "customer_public_gbp_checkpoint_v2"

    collection = value.competitor_collection
    collection.job_id, collection.discovery_id = state.job, discovery.discovery_id
    collection.candidate_digest = discovery.candidate_digest
    collection.market_snapshot_id, collection.market_snapshot_checksum = shared.snapshot_id, shared.snapshot_checksum
    for item, peer in zip(collection.competitors, req.competitors, strict=True):
        item.competitor = peer
        item.site_status, item.site_inventory, item.analyzed_page_count = "unavailable", None, 0
        item.public_gbp.provider_cid = cid_of(peer.public_gbp_url)
        item.public_gbp.business_name, item.public_gbp.website_url = peer.business_name, peer.website_url
    return replace(value, discovery=discovery, shared_market=shared)


async def freeze(db, flow):
    args, _, _ = inputs()
    run = Harness(replay_comparison, lines=LINES)
    run.request.business_identity.operating_model = "hybrid"
    # The small ranking fixture normally stops before evidence binding; tie each
    # synthetic record to the corresponding synthetic response before discovery.
    for batch in run.market.market_snapshot.query_runs:
        for record in batch.results:
            call = batch.maps_call if record.call_id == batch.maps_call.call_id else batch.google_call
            record.response_checksum = call.response_checksum
    state = await saved_grid_intake(db, flow, run, comparison=True, snapshots=args["private_snapshots"])
    receipt = state.receipt
    created = datetime.fromisoformat(receipt["created_at"])
    saved = await saved_sources(args, state, created)
    collector = SimpleNamespace(collect_sources=AsyncMock(return_value=saved),
                                collect_confirmed_sources=AsyncMock(return_value=saved))
    repo = SupabaseCapabilityInputRepository(url="https://unused.invalid", service_role_key="local", http_client=None)

    async def costs():
        return {**dict.fromkeys(ALLOWED_COUNTER_KEYS, 0), "cost_schema_version": 1, "cost_ledger_revision": 3}

    repo.rpc = LeasedPreparationRpc(db, token=state.token, kind=flow, before_freeze=costs)
    options = dict(repository=repo, collector=collector, discovery_verifier=state.verifier)
    preparer = (CapabilityAcquisitionPreparer(
        **options, target_keywords_enabled=True, gbp_comparison_enabled=True,
        customer_report_enabled=True, customer_narrative_enabled=True, industry_accounts=str(state.owner),
    ) if flow == "acquisition" else CapabilityFirstServicePreparer(**options))
    before = db.command(dict(op="inspect"))
    call = dict(user_id=state.owner, job_id=state.job, idempotency_key=receipt["idempotency_key"],
                business_version_id=UUID(receipt["business"]["id"]), request=state.envelope,
                checkpoints=SimpleNamespace(run_generation=1),
                cost_ledger=SimpleNamespace(job_id=state.job, job_created_at=created))
    dispatch = await preparer.prepare(**call)
    assert await preparer.prepare(**call) == dispatch
    frozen = await repo.resolve(job_id=state.job, request=dispatch.request.capability_request, run_generation=1)
    assert frozen.manifest.mode == flow
    if flow == "acquisition":
        assert frozen.manifest.ruleset_version == "v22_capability_public_v26"
    assert len(run.sent) == 18 and not run.lookups
    assert len(before["ledger"]) == 1
    for key in ("credits", "ledger"):
        assert db.command(dict(op="inspect"))[key] == before[key]
    assert "local_grid_comparison" not in canonical_json_bytes(dispatch).decode()
    assert "local_grid_comparison" not in canonical_json_bytes(frozen.request).decode()
    build = build_public_capability_report if flow == "acquisition" else build_service_capability_report
    report = build(frozen.manifest, frozen.request)
    assert "local_grid_comparison" not in report.model_dump_json()
    for value in (dispatch, frozen.request, report):
        assert b"local_grid_actions" not in canonical_json_bytes(value)
    assert report.input_manifest == frozen.manifest
    return frozen, state


@pytest.mark.anyio
@pytest.mark.parametrize("anyio_backend", ["asyncio"])
@pytest.mark.parametrize("flow", ["acquisition", "first_service"])
async def test_private_comparison_lifecycle(database, flow):
    db = database
    frozen, state = await freeze(db, flow)
    rows = query(db, """select c.payload,c.manifest_id,c.comparison_checksum,
        s.payload->>'schema_version' as grid_version from local_grid_comparisons c
        join local_rank_grid_manifests m using(manifest_id) join local_rank_grid_snapshots s on s.id=m.snapshot_id""")
    assert len(rows) == 1
    row, = rows
    assert row["manifest_id"] == str(frozen.manifest.id)
    assert row["grid_version"] == "local_rank_grid_snapshot_v2"
    rpc, = [body for name, body in db.calls if name == ARCHIVE]
    comparison = LocalGridComparison.model_validate_json(rpc["p_comparison_canonical"])
    assert comparison.model_dump(mode="json") == row["payload"]
    assert request_digest(comparison) == row["comparison_checksum"]
    assert comparison.local_rank_grid_snapshot == state.found.local_rank_grid_snapshot
    left, right = comparison.businesses
    assert left.closer_target.name == "Spring Plumbing"
    assert left.closer_target.replies.rival.status == "observed"
    assert right.closer_target.replies.rival.status == "not_collected"
    assert left.distance_check.first.cannot_explain == right.distance_check.first.cannot_explain == 4
    assert [name for name, _ in db.calls if name.startswith(("freeze_", "archive_"))] == [
        f"freeze_v22_{flow}_preparation", "archive_v22_local_rank_grid", ARCHIVE, "archive_v22_local_grid_actions"]

    before = db.command(dict(op="inspect"))
    assert await db.post(ARCHIVE, rpc) == row["comparison_checksum"]
    for invalid in (dict(p_manifest_id=str(uuid4())), dict(p_manifest_checksum="sha256:" + "f" * 64)):
        with pytest.raises(SqlError, match="LOCAL_COMPARISON_BINDING_INVALID"):
            await db.post(ARCHIVE, {**rpc, **invalid})

    async def changed(edit, message):
        data = json.loads(rpc["p_comparison_canonical"])
        edit(data)
        with pytest.raises(SqlError, match=message):
            await db.post(ARCHIVE, dict(rpc, p_comparison_canonical=canonical_json_bytes(data).decode()))

    await changed(lambda c: c["local_rank_grid_snapshot"].update(snapshot_id=str(uuid4())), "BINDING_INVALID")
    await changed(lambda c: c["local_rank_grid_snapshot"].update(snapshot_checksum="sha256:" + "0" * 64), "BINDING_INVALID")
    await changed(lambda c: c["businesses"][0].update(query="other query"), "BINDING_INVALID")
    await changed(lambda c: c["businesses"][0].update(cid="private"), "LOCAL_COMPARISON_INVALID")
    await changed(lambda c: c.update(schema_version="other"), "LOCAL_COMPARISON_INVALID")
    await changed(lambda c: c["businesses"][0]["main_rival"].update(name="different"), "IMMUTABLE_CONFLICT")
    assert_private(db)
    predecessor, = [body for name, body in db.calls if name == "archive_v22_local_rank_grid"]
    db.command(dict(op="actions_change", rollback=True))
    db.command(dict(op="comparison_change", rollback=True))
    assert query(db, "select comparison_checksum from local_grid_comparisons") == [
        dict(comparison_checksum=row["comparison_checksum"])]
    assert query(db, """select to_regprocedure('archive_v22_local_grid_comparison(uuid,text,text)') is null as gone,
        md5(prosrc) as original from pg_proc where proname='archive_v22_local_rank_grid'""") == [
            dict(gone=True, original="e06cbcdcc25a7e4fd7d2b7875bb7bb4d")]
    with pytest.raises(SqlError, match="LOCAL_GRID_BINDING_INVALID"):
        await db.post("archive_v22_local_rank_grid", predecessor)
    db.command(dict(op="comparison_change"))
    db.command(dict(op="actions_change"))
    assert_private(db)
    assert await db.post("archive_v22_local_rank_grid", predecessor) == rpc["p_manifest_checksum"]
    assert await db.post(ARCHIVE, rpc) == row["comparison_checksum"]
    assert db.command(dict(op="inspect")) == before


def assert_private(db):
    result, = query(db, """select relrowsecurity as rls,
        has_table_privilege('anon',oid,'select') as anon,
        has_table_privilege('authenticated',oid,'select') as customer,
        has_table_privilege('service_role',oid,'insert,update,delete') as direct_write,
        has_table_privilege('service_role',oid,'select') as worker_read,
        has_function_privilege('anon','archive_v22_local_grid_comparison(uuid,text,text)','execute') as public_call,
        has_function_privilege('authenticated','archive_v22_local_grid_comparison(uuid,text,text)','execute') as user_call,
        has_function_privilege('service_role','archive_v22_local_grid_comparison(uuid,text,text)','execute') as save
        from pg_class where oid='local_grid_comparisons'::regclass""")
    assert result == dict(rls=True, anon=False, customer=False, direct_write=False, worker_read=True,
                          public_call=False, user_call=False, save=True)


@pytest.mark.anyio
@pytest.mark.parametrize("anyio_backend", ["asyncio"])
@pytest.mark.parametrize("flow", ["acquisition", "first_service"])
async def test_comparison_write_failure_does_not_affect_dispatch_or_ledger(database, flow, monkeypatch, caplog):
    post = database.post

    async def fail_archive(name, body):
        if name == ARCHIVE:
            raise RuntimeError("sensitive test payload")
        return await post(name, body)

    monkeypatch.setattr(database, "post", fail_archive)
    await freeze(database, flow)
    assert "Optional local grid comparison unavailable" in caplog.text
    assert "sensitive test payload" not in caplog.text
    assert query(database, "select count(*)::int as n from local_rank_grid_manifests") == [dict(n=1)]
    assert query(database, "select count(*)::int as n from local_grid_comparisons") == [dict(n=0)]
    assert not any(name == "archive_v22_local_grid_actions" for name, _ in database.calls)
    database.command(dict(op="actions_change", rollback=True))
    database.command(dict(op="comparison_change", rollback=True))
    assert query(database, "select to_regclass('local_grid_comparisons') is null as gone") == [dict(gone=True)]


@pytest.mark.anyio
@pytest.mark.parametrize("anyio_backend", ["asyncio"])
async def test_v1_grid_and_its_checksum_survive_upgrade_and_clean_rollback(database, monkeypatch):
    from app.local_rank_grid.models import LocalRankGridSnapshot
    from app.local_rank_grid.store import GridStore
    from test_v22_grid_observations import strip_new_fields

    save = GridStore.save
    original = []

    async def legacy(store, snapshot):
        raw = snapshot.model_dump(mode="json", exclude={"snapshot_checksum"})
        raw["schema_version"] = "local_rank_grid_snapshot_v1"
        for line in raw["businesses"]:
            for point in line["points"]:
                strip_new_fields(point)
        encoded = canonical_json_bytes(dict(raw, snapshot_checksum=request_digest(raw)))
        original.append(encoded)
        return await save(store, LocalRankGridSnapshot.model_validate_json(encoded))

    monkeypatch.setattr(GridStore, "save", legacy)
    db = database
    _, state = await freeze(db, "acquisition")
    rpc, = [body for name, body in db.calls if name == "archive_v22_local_rank_grid"]
    db.command(dict(op="actions_change", rollback=True))
    db.command(dict(op="comparison_change", rollback=True))
    assert query(db, """select convalidated as validated from pg_constraint
        where conname='local_rank_grid_snapshots_payload_check'""") == [dict(validated=True)]
    receipt = await db.post("archive_v22_local_rank_grid", rpc)
    db.command(dict(op="comparison_change"))
    db.command(dict(op="actions_change"))
    assert await db.post("archive_v22_local_rank_grid", rpc) == receipt
    row, = query(db, "select payload from local_rank_grid_snapshots")
    restored = LocalRankGridSnapshot.model_validate_json(canonical_json_bytes(row["payload"]))
    assert [canonical_json_bytes(restored)] == original
    assert restored.reference() == state.found.local_rank_grid_snapshot
    assert restored.schema_version == "local_rank_grid_snapshot_v1"
