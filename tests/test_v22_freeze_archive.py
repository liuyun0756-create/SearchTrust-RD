"""No provider calls, DB, keys or external storage required."""

import asyncio
import gzip
import json
import logging
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import httpx
import pytest
from fakeredis.aioredis import FakeRedis
from pydantic import SecretStr

from app.jobs_v22.capability_acquisition_worker import LeasedPreparationRpc
from app.jobs_v22.digest import canonical_json_bytes, verified_canonical_json_bytes, verified_request_digest
from app.jobs_v22.errors import TransientJobError
from app.jobs_v22.freeze_archive import PrivateSources, archived, digest, pack, project, restore
from app.jobs_v22.freeze_safety import LargeFreezeSlot, freeze_json_bytes


@pytest.fixture
def anyio_backend():
    return "asyncio"


KEY = "ab" * 32


def example():
    ids = [str(uuid4()) for _ in range(5)]
    m = dict(mode="acquisition", user_id=ids[0], case_id=ids[1], job_id=ids[2], id=ids[3], snapshots=[])
    sources = []
    canonicals = {}
    for kind in ["site", "serp", "competitor", "public_gbp", "rendered"]:
        payload = {"source": kind, "title": "标题", "text": "same-day service", "ratio": 1.0}
        if kind in ("site", "competitor", "rendered"):
            payload["nested"] = [{"html": "<h1>客户</h1>" * 2000}]
        canonical = canonical_json_bytes(payload)
        canonicals[kind] = canonical.decode()
        binding = dict(snapshot_id=str(uuid4()), case_id=m["case_id"], payload_checksum=digest(canonical))
        m["snapshots"].append(dict(source_kind=kind, **binding))
        sources.append(dict(kind=kind, binding=binding, payload=payload))
    request = dict(evidence_input=dict(sources=sources))
    m["generation_input_checksum"] = verified_request_digest(request)
    m["input_checksum"] = verified_request_digest(m)
    placeholders = [{k: v for k, v in s.items() if k != "payload"} for s in sources]
    return dict(
        p_manifest=m,
        p_job_id=m["job_id"],
        p_run_generation=1,
        p_generation_canonical=verified_canonical_json_bytes(request).decode(),
        p_public_source_canonicals=canonicals,
        p_recipe=dict(request=dict(evidence_input=dict(sources=placeholders))),
    )


def hydrate(body):
    q = deepcopy(body["p_recipe"]["request"])
    for src in q["evidence_input"]["sources"]:
        src["payload"] = json.loads(body["p_public_source_canonicals"][src["kind"]])
    return q


class Local:
    def __init__(self):
        self.objects = {}

    def __call__(self, req):
        assert req.url.host == "offline.invalid"
        path = req.url.path.replace("/authenticated/", "/")
        assert path.startswith("/storage/v1/object/searchtrust-freeze-v1/v1/")
        if req.method == "POST":
            assert req.headers["x-upsert"] == "false"
            if path in self.objects:
                return httpx.Response(409)
            self.objects[path] = req.content
            return httpx.Response(200)
        assert req.method == "GET"
        if path not in self.objects:
            return httpx.Response(404)
        return httpx.Response(200, content=self.objects[path])


def rpc(client):
    return SimpleNamespace(client=client, url="https://offline.invalid", key="test", post=AsyncMock())


@pytest.mark.anyio
async def test_lossless_bound_private_objects_reused_and_legacy_unchanged(caplog):
    local = Local()
    original = example()
    body = deepcopy(original)
    caplog.set_level(logging.INFO, logger="app.jobs_v22.capability_acquisition_worker")
    async with httpx.AsyncClient(transport=httpx.MockTransport(local)) as client:
        raw = rpc(client)
        wrap = LeasedPreparationRpc(
            raw, token=uuid4(), before_freeze=AsyncMock(return_value={}), archive_key=SecretStr(KEY)
        )
        for _ in range(2):
            await wrap.post("prepare_v22_capability_analysis_input", body)
        assert raw.post.await_count == 2 and len(local.objects) == 3
        method, params = raw.post.call_args.args
        assert method == "freeze_v22_archived_acquisition"
        compact = params["p_input"]
        assert "p_generation_canonical" not in compact and "客户".encode() not in freeze_json_bytes(compact)
        assert len(freeze_json_bytes(compact)) < len(freeze_json_bytes(original)) / 5
        assert body == original and compact["p_manifest"] == original["p_manifest"]
        projected = hydrate(compact)
        assert (
            archived(projected)
            and projected["evidence_input"]["sources"][0]["payload"]["text"] == "same-day service"
        )
        restored = await restore(projected, body["p_manifest"], PrivateSources(raw))
        assert canonical_json_bytes(restored) == canonical_json_bytes(hydrate(body))
        assert await restore(restored, body["p_manifest"], None) is restored
        assert archived(projected)
        for private in [KEY, "客户", body["p_job_id"], "same-day service"]:
            assert private not in caplog.text


@pytest.mark.anyio
@pytest.mark.parametrize(
    "change",
    [
        "corrupt",
        "missing",
        "swapped",
        "zip_bomb",
        "extra",
        "truncated",
        "case",
        "owner",
        "binding",
        "projection",
        "generation",
        "path",
    ],
)
async def test_rejects_bad_object_or_binding(change):
    local = Local()
    async with httpx.AsyncClient(transport=httpx.MockTransport(local)) as client:
        store = PrivateSources(rpc(client))
        body = example()
        request = hydrate(await pack(body, store, KEY))
        m = body["p_manifest"]
        first, second, _ = local.objects
        obj = local.objects[first]
        src = request["evidence_input"]["sources"][0]
        if change == "corrupt":
            local.objects[first] = gzip.compress(b"{}")
        if change == "missing":
            del local.objects[first]
        if change == "swapped":
            local.objects[first] = local.objects[second]
        if change == "zip_bomb":
            local.objects[first] = gzip.compress(b"a" * 20_000_001)
        if change == "extra":
            local.objects[first] = obj + gzip.compress(b"suffix")
        if change == "truncated":
            local.objects[first] = obj[:-1]
        if change == "case":
            m["case_id"] = str(uuid4())
        if change == "owner":
            m["user_id"] = str(uuid4())
        if change == "binding":
            src["binding"]["snapshot_id"] = str(uuid4())
        if change == "projection":
            src["payload"]["text"] = "changed"
        if change == "generation":
            m["generation_input_checksum"] = digest(b"wrong")
        if change == "path":
            m["snapshots"][0]["snapshot_id"] = src["binding"]["snapshot_id"] = "../outside"
        with pytest.raises(TransientJobError):
            await restore(request, m, store)


@pytest.mark.anyio
async def test_bad_existing_object_never_overwritten_or_committed():
    local = Local()
    async with httpx.AsyncClient(transport=httpx.MockTransport(local)) as client:
        raw = rpc(client)
        body = example()
        await pack(body, PrivateSources(raw), KEY)
        first = next(iter(local.objects))
        local.objects[first] = b"corrupt"
        guard = SimpleNamespace(arm=AsyncMock())
        wrap = LeasedPreparationRpc(
            raw,
            token=uuid4(),
            before_freeze=AsyncMock(return_value={}),
            archive_key=SecretStr(KEY),
            recovery=guard,
        )
        with pytest.raises(TransientJobError):
            await wrap.post("prepare_v22_capability_analysis_input", body)
        raw.post.assert_not_awaited()
        guard.arm.assert_not_awaited()
        assert local.objects[first] == b"corrupt"


def test_size_boundaries_preserve_sql_eligibility():
    for n in [0, 4095, 4096, 1_000_000, 1_000_001]:
        assert archived(project({"html": "x" * n})) == (n >= 4096)


@pytest.mark.anyio
async def test_shared_slot_serializes_kinds_and_releases_on_cancellation():
    redis = FakeRedis()
    start = asyncio.Event()
    second = asyncio.Event()

    async def call(name, params):
        if "first_service" in name:
            second.set()
            return "ok"
        start.set()
        await asyncio.Event().wait()

    def worker(kind):
        return LeasedPreparationRpc(
            SimpleNamespace(post=call),
            token=UUID(int=3),
            kind=kind,
            before_freeze=AsyncMock(return_value={}),
            slot=LargeFreezeSlot(redis, "demo"),
            serialize_bytes=1,
        )

    a = asyncio.create_task(worker("acquisition").post("prepare_v22_capability_analysis_input", {}))
    try:
        await asyncio.wait_for(start.wait(), 2)
        b = asyncio.create_task(worker("first_service").post("prepare_v22_capability_analysis_input", {}))
        await asyncio.sleep(0.05)
        assert not second.is_set()
        a.cancel()
        await asyncio.gather(a, return_exceptions=True)
        assert await asyncio.wait_for(b, 2) == "ok"
        assert not await redis.exists("demo:large-freeze:v1")
    finally:
        a.cancel()
        await asyncio.gather(a, return_exceptions=True)
        await redis.aclose()


@pytest.mark.anyio
async def test_old_slot_cannot_renew_or_release_successors_lock():
    from app.jobs_v22.errors import JobLeaseLost

    redis = FakeRedis()
    try:
        async with LargeFreezeSlot(redis, "demo") as first:
            await redis.set(first.key, b"next-worker", ex=240)
            with pytest.raises(JobLeaseLost):
                await first.renew()
        assert await redis.get(first.key) == b"next-worker"
    finally:
        await redis.aclose()


@pytest.mark.anyio
@pytest.mark.parametrize("industry",[False,True],ids=["v24","v26"])
async def test_real_repository_replays_byte_identical_narrative(monkeypatch,industry):
    from app.jobs_v22.capability_input_repository import (
        SupabaseCapabilityInputRepository,
        require_frozen_capability_input,
    )
    from app.jobs_v22.capability_runtime_models import CapabilityTaskRequest
    from app.report_v22.capability_public import build_public_capability_report
    from app.report_v22.customer_report_version import promote_public_manifest
    import test_p1_08_local_entity_coverage as coverage

    m, q = coverage.reasons_input()
    site = next(s for s in q.evidence_input.sources if s.kind == "site")
    deep = next(p.deep_snapshot for p in site.payload.selected_pages if p.deep_snapshot)
    deep.html += "<!--" + "x" * 8000 + "-->"
    monkeypatch.setattr(coverage, "reasons_input", lambda: (m, q))
    manifest, request = coverage.local_entity_input()
    manifest = promote_public_manifest(manifest, narrative=True,industry=industry)
    expected = build_public_capability_report(manifest, request)
    assert expected.customer_narrative
    local = Local()
    async with httpx.AsyncClient(transport=httpx.MockTransport(local)) as client:
        repo = SupabaseCapabilityInputRepository(
            url="https://offline.invalid", service_role_key="offline", http_client=client
        )
        raw = repo.rpc
        raw.post = AsyncMock(
            return_value=[
                dict(
                    manifest_id=str(manifest.id),
                    input_checksum=manifest.input_checksum,
                    generation_input_checksum=manifest.generation_input_checksum,
                )
            ]
        )
        repo.rpc = LeasedPreparationRpc(
            raw, token=uuid4(), before_freeze=AsyncMock(return_value={}), archive_key=SecretStr(KEY)
        )
        await repo.prepare(manifest=manifest, request=request, run_generation=1)
        method, params = raw.post.call_args.args
        assert method == "freeze_v22_archived_acquisition" and local.objects
        body = params["p_input"]
        reduced = hydrate(body)
        for src in reduced["evidence_input"]["sources"]:
            if src.get("shared_snapshot") is not None:
                src["shared_snapshot"]["snapshot"] = src["payload"]
        repo.rpc = raw
        raw.post = AsyncMock(
            return_value=dict(
                schema_version="v22_capability_resolved_input_v1",
                manifest=body["p_manifest"],
                request=reduced,
                run_generation=1,
                previous_report=None,
                completed_report=None,
            )
        )
        task = CapabilityTaskRequest(
            case_id=manifest.case_id,
            manifest_id=manifest.id,
            input_checksum=manifest.input_checksum,
            report_type="prospect",
        )
        frozen = await repo.resolve(job_id=manifest.job_id, request=task, run_generation=1)
        require_frozen_capability_input(frozen, run_generation=1)
        actual = build_public_capability_report(frozen.manifest, frozen.request)
        assert canonical_json_bytes(actual) == canonical_json_bytes(expected)


@pytest.mark.anyio
async def test_archived_workspace_and_reassessment_equal_legacy(monkeypatch):
    from datetime import datetime, timezone
    import test_v22_site_gbp_alignment as alignment
    from test_p1_05_reassessment import base, selection, REQUEST, Repository
    from app.preflight_v22.identity_review import IdentityReviewCommand, IdentityReviewService
    from app.jobs_v22.capability_inputs import generation_recipe

    html = alignment.exact_html() + "<!--" + "x" * 8000 + "-->"
    monkeypatch.setattr(alignment, "exact_html", lambda: html)
    report, request = base()
    manifest = report.input_manifest
    common = dict(user_id=manifest.user_id, case_id=manifest.case_id, report_id=report.id)
    _, _, recipe = generation_recipe(manifest, request)
    body = dict(
        p_generation_canonical=verified_canonical_json_bytes(request.model_dump(mode="json")).decode(),
        p_manifest=manifest.model_dump(mode="json"),
        p_recipe=recipe,
        p_public_source_canonicals={
            s.kind: canonical_json_bytes(s.payload).decode() for s in request.evidence_input.sources
        },
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(Local())) as client:
        new = Repository(report, request)
        new.rpc = rpc(client)
        new.archive_key = SecretStr(KEY)
        new.bundle["request"] = hydrate(await pack(body, PrivateSources(new.rpc), KEY))
        assert archived(new.bundle["request"])
        new.call = AsyncMock(wraps=new.call)

        async def replay(repo):
            service = IdentityReviewService(
                repo, clock=lambda: datetime(2026, 11, 5, 12, tzinfo=timezone.utc)
            )
            workspace = await service.run(IdentityReviewCommand(operation="workspace", **common))
            preview = await service.run(
                IdentityReviewCommand(
                    operation="preview",
                    **common,
                    request_id=REQUEST,
                    selection=selection(request),
                    base_checksum=workspace["base_checksum"],
                )
            )
            return canonical_json_bytes([workspace, preview])

        assert await replay(new) == await replay(Repository(report, request))
        assert len(new.call.call_args.kwargs["p_archive_signature"]) == 64


def test_archive_writes_are_opt_in_and_require_a_signing_key():
    from app.core.config import Settings
    from pydantic import ValidationError

    assert not Settings(_env_file=None).V22_FREEZE_ARCHIVE_WRITE
    with pytest.raises(ValidationError, match="Archived writes require"):
        Settings(_env_file=None, V22_FREEZE_ARCHIVE_WRITE=True, V22_FREEZE_ARCHIVE_KEY="bad")
    settings = Settings(_env_file=None, V22_FREEZE_ARCHIVE_WRITE=True, V22_FREEZE_ARCHIVE_KEY=KEY)
    assert settings.V22_FREEZE_ARCHIVE_WRITE and KEY not in repr(settings)


@pytest.mark.anyio
async def test_archive_final_counters_cannot_bypass_logical_size_limit():
    from app.jobs_v22.errors import DeterministicJobError

    async with httpx.AsyncClient(transport=httpx.MockTransport(Local())) as client:
        raw = rpc(client)
        body = example()
        wrap = LeasedPreparationRpc(
            raw,
            token=uuid4(),
            cost_snapshot=AsyncMock(return_value={}),
            before_freeze=AsyncMock(return_value={"counter": "x" * 2000}),
            archive_key=SecretStr(KEY),
            max_input_bytes=len(freeze_json_bytes(body)) + 1000,
        )
        with pytest.raises(DeterministicJobError) as error:
            await wrap.post("prepare_v22_capability_analysis_input", body)
        assert error.value.error_code == "V22_CAPABILITY_FREEZE_TOO_LARGE"
        raw.post.assert_not_awaited()


@pytest.mark.anyio
@pytest.mark.parametrize("lost", ["upload_ack", "readback"])
async def test_interrupted_upload_reuses_existing_bytes_without_second_post(lost):
    local = Local()
    posts = 0
    interrupted = False

    def transport(req):
        nonlocal posts, interrupted
        response = local(req)
        if req.method == "POST":
            posts += 1
        if not interrupted and posts and req.method == ("GET" if lost == "readback" else "POST"):
            interrupted = True
            raise httpx.ReadError("Acknowledgement lost")
        if response.status_code == 404:
            return httpx.Response(400)  # local Supabase Storage object miss
        return response

    async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as client:
        store = PrivateSources(rpc(client))
        data = b"saved HTML" * 1000
        key = "v1/test.gz"
        if lost == "readback":
            with pytest.raises(TransientJobError):
                await store.put(key, data)
        await store.put(key, data)
        await store.put(key, data)
        assert posts == 1 and interrupted
        assert await store.read(key, len(data)) == data
        with pytest.raises(TransientJobError):
            await store.put(key, b"wrong")
        assert posts == 1


@pytest.mark.anyio
@pytest.mark.parametrize("mode", ["acquisition", "first_service"])
async def test_inventory_link_transport_and_legacy_round_trip(mode):
    from app.jobs_v22.freeze_archive import LINK_COUNT

    target = "https://example.org/broken"
    nav = "https://example.org/plumbing-repair"
    original = {"pages": [
        {"page_type": "home", "internal_links": [nav, target, "https://example.org/careers/plumbing", "https://example.org/privacy"]},
        {"page_type": "service_detail", "internal_links": [nav, target]},
        {"page_type": "other", "status_code": 404, "url": target, "internal_links": [nav]},
    ], "selected_pages": [{"html": "x" * 5000}]}
    body = example()
    manifest = body["p_manifest"]
    manifest["mode"] = mode
    src = hydrate(body)["evidence_input"]["sources"][0]
    src["payload"] = original
    ref = manifest["snapshots"][0]
    raw = canonical_json_bytes(original)
    ref["payload_checksum"] = src["binding"]["payload_checksum"] = digest(raw)
    request = {"evidence_input": {"sources": [src]}}
    if mode == "first_service":
        request = {"public_input": request, "first_party_input": {"private": "unchanged"}}
    manifest["generation_input_checksum"] = verified_request_digest(request)
    storage = SimpleNamespace(read=AsyncMock(return_value=raw))
    for compact in (True, False):
        hydrated = deepcopy(request)
        public = hydrated if mode == "acquisition" else hydrated["public_input"]
        small = project(original, compact_links=compact)
        public["evidence_input"]["sources"][0]["payload"] = small
        if compact:
            home, service, other = small["pages"]
            assert home["internal_links"] == [nav, target] and home[LINK_COUNT] == 4
            assert service["internal_links"] == [target] and service[LINK_COUNT] == 2
            assert not other["internal_links"] and other[LINK_COUNT] == 1
        else:
            assert small["pages"] == original["pages"]
        restored = await restore(hydrated, manifest, storage)
        assert verified_canonical_json_bytes(restored) == verified_canonical_json_bytes(request)
        small["pages"][1][LINK_COUNT] = 0
        with pytest.raises(TransientJobError):
            await restore(hydrated, manifest, storage)


def test_link_only_inventory_is_archived_and_reserved_marker_rejected():
    from app.jobs_v22.freeze_archive import LINK_COUNT

    data = {"pages": [{"internal_links": ["https://example.org/help"]}]}
    assert archived(project(data))
    with pytest.raises(ValueError):
        project({LINK_COUNT: 1})
