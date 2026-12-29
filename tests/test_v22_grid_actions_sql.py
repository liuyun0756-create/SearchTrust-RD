"""Service-role RPCs on isolated PGlite databases, not mocks of SQL or deployed systems."""

import json
from uuid import uuid4

import pytest

from app.jobs_v22.digest import canonical_json_bytes, request_digest
from app.local_rank_grid.action_models import LocalGridActions
from test_p1_01_sql_preparation import SqlError
from test_v22_grid_comparison_sql import ARCHIVE, freeze, query
from test_v22_grid_rivals_sql import database


SAVE = "archive_v22_local_grid_actions"
pytestmark = [pytest.mark.anyio, pytest.mark.parametrize("anyio_backend", ["asyncio"]),
              pytest.mark.parametrize("flow", ["acquisition", "first_service"])]


def permissions(db):
    row, = query(db, """select relrowsecurity as rls,
        has_table_privilege('anon',oid,'select') as anon,
        has_table_privilege('authenticated',oid,'select') as customer,
        has_table_privilege('service_role',oid,'insert,update,delete') as direct_write,
        has_table_privilege('service_role',oid,'select') as worker_read,
        has_function_privilege('anon','archive_v22_local_grid_actions(uuid,text,text)','execute') as public_call,
        has_function_privilege('authenticated','archive_v22_local_grid_actions(uuid,text,text)','execute') as user_call,
        has_function_privilege('service_role','archive_v22_local_grid_actions(uuid,text,text)','execute') as save
        from pg_class where oid='local_grid_actions'::regclass""")
    assert row == dict(rls=True, anon=False, customer=False, direct_write=False, worker_read=True,
                       public_call=False, user_call=False, save=True)


async def test_both_flows_freeze_bind_archive_rollback_restore(database, flow):
    db = database
    frozen, state = await freeze(db, flow)
    assert [n for n, _ in db.calls if n.startswith(("archive_", "freeze_"))] == [
        f"freeze_v22_{flow}_preparation", "archive_v22_local_rank_grid", ARCHIVE, SAVE]
    body, = [b for n, b in db.calls if n == SAVE]
    plan = LocalGridActions.model_validate_json(body["p_actions_canonical"])
    result, = query(db, """select a.payload,a.actions_checksum,c.comparison_checksum,a.manifest_id
                           from local_grid_actions a join local_grid_comparisons c using(manifest_id)""")
    assert result["payload"] == plan.model_dump(mode="json")
    assert result["manifest_id"] == str(frozen.manifest.id) == str(plan.manifest_id)
    assert result["actions_checksum"] == request_digest(plan)
    assert plan.comparison_checksum == result["comparison_checksum"]
    assert plan.local_rank_grid_snapshot == state.found.local_rank_grid_snapshot
    assert [p.source_kind for p in plan.source_snapshots] == ["site", "serp", "competitor", "public_gbp"]
    assert plan.actions[-1].kind == "review_program"
    assert plan.report_input_checksum == frozen.manifest.input_checksum
    permissions(db)
    before = db.command(dict(op="inspect"))
    assert await db.post(SAVE, body) == request_digest(plan)

    async def rejected(edit, reason="BINDING_INVALID"):
        data = json.loads(body["p_actions_canonical"])
        edit(data)
        with pytest.raises(SqlError, match="LOCAL_ACTIONS_" + reason):
            await db.post(SAVE, dict(body, p_actions_canonical=canonical_json_bytes(data).decode()))

    wrong = "sha256:" + "a" * 64
    for other in (dict(p_manifest_id=str(uuid4())), dict(p_manifest_checksum=wrong)):
        with pytest.raises(SqlError, match="LOCAL_ACTIONS_BINDING_INVALID"):
            await db.post(SAVE, {**body, **other})
    await rejected(lambda p: p.update(comparison_checksum=wrong))
    await rejected(lambda p: p.update(report_input_checksum=wrong))
    await rejected(lambda p: p["local_rank_grid_snapshot"].update(snapshot_checksum=wrong))
    await rejected(lambda p: p["local_rank_grid_snapshot"].update(snapshot_id=str(uuid4())))
    await rejected(lambda p: p["source_snapshots"][0].update(payload_checksum=wrong))
    await rejected(lambda p: p["source_snapshots"].pop())
    await rejected(lambda p: p["actions"][0]["basis"][0]["sources"][0].update(snapshot_id=str(uuid4())))
    await rejected(lambda p: p["actions"][0]["basis"][0].update(sources=[]))
    await rejected(lambda p: p["businesses"][0].update(query="other"))
    await rejected(lambda p: p.update(schema_version="incorrect"), "INVALID")
    await rejected(lambda p: p["actions"][0].update(cid="forbidden"), "INVALID")
    await rejected(lambda p: p["actions"][0].update(current="not_checked"), "INVALID")
    await rejected(lambda p: p["actions"][0].update(change_to=None), "INVALID")
    await rejected(lambda p: p["actions"][0].update(basis=[]), "INVALID")
    await rejected(lambda p: p["omissions"][0].pop("reason"), "INVALID")
    await rejected(lambda p: p["actions"][0].update(change_to="different"), "IMMUTABLE_CONFLICT")
    db.command(dict(op="actions_change", rollback=True))
    assert query(db, "select to_regprocedure('archive_v22_local_grid_actions(uuid,text,text)') is null as gone") == [
        dict(gone=True)]
    assert query(db, "select actions_checksum from local_grid_actions") == [dict(actions_checksum=request_digest(plan))]
    assert query(db, "select comparison_checksum from local_grid_comparisons") == [
        dict(comparison_checksum=plan.comparison_checksum)]
    db.command(dict(op="actions_change"))
    permissions(db)
    assert await db.post(SAVE, body) == request_digest(plan)
    assert query(db, "select count(*)::int as n from local_grid_actions") == [dict(n=1)]
    assert db.command(dict(op="inspect")) == before


@pytest.mark.parametrize("failure", ["comparison_receipt", "projection", "write", "receipt"])
async def test_isolated_action_failure_preserves_comparison_report_and_ledger(database, flow, failure, monkeypatch, caplog):
    db = database
    submit = db.post

    def fail(*args, **kwargs):
        raise ValueError("private-evidence-canary")

    async def intercept(name, body):
        if name == SAVE and failure == "write":
            # Reject the write in the real SQL RPC, after comparison commit.
            body = dict(body, p_manifest_checksum="sha256:" + "0" * 64)
        receipt = await submit(name, body)
        if name == ARCHIVE and failure == "comparison_receipt":
            return "wrong"
        return "wrong" if name == SAVE and failure == "receipt" else receipt

    if failure == "projection":
        monkeypatch.setattr("app.local_rank_grid.actions.build_local_grid_actions", fail)
    monkeypatch.setattr(db, "post", intercept)
    await freeze(db, flow)
    if failure == "comparison_receipt":
        assert "Optional local grid comparison unavailable" in caplog.text
        assert not any(n == SAVE for n, _ in db.calls)
    else:
        assert "Optional local grid actions unavailable" in caplog.text
    assert "private-evidence-canary" not in caplog.text
    assert query(db, "select count(*)::int as n from local_grid_actions") == [dict(n=int(failure == "receipt"))]
    db.command(dict(op="actions_change", rollback=True))
    assert query(db, "select to_regclass('local_grid_actions') is null as gone") == [dict(gone=failure != "receipt")]
    assert query(db, "select count(*)::int as n from local_grid_comparisons") == [dict(n=1)]
    assert query(db, "select count(*)::int as n from local_rank_grid_manifests") == [dict(n=1)]
