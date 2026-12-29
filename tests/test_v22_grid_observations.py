"""Optional provider fields are evidence, never ranking or retry inputs."""

import json

import pytest
from pydantic import ValidationError

from app.core.config import settings
from app.jobs_v22.digest import canonical_json_bytes, request_digest
from app.local_rank_grid.models import LocalRankGridSnapshot
from test_v22_local_rank_grid import Harness, LINES, grade, payload


@pytest.fixture(autouse=True)
def enabled(monkeypatch):
    monkeypatch.setattr(settings, "V22_LOCAL_GRID_ENABLED", True)


@pytest.fixture
def anyio_backend():
    return "asyncio"


def entry(**overrides):
    data = payload()
    data["local_results"][0].update(dict(type="Plumber", types=["Plumber", "HVAC contractor"],
        operating_hours=[{"monday": "Open 24 hours"}], address="Never save this address") | overrides)
    point = grade(data)
    assert point.qualified and len(point.listings) == 20
    assert "Never save this address" not in point.model_dump_json()
    return point.listings[0]


@pytest.mark.parametrize("bad", [None, "Plumber", [], [None, "", "\x00", "x" * 241], [[], {}]])
def test_bad_categories_fall_back_to_type(bad):
    item = entry(types=bad)
    assert item.categories == ["Plumber"] and item.category == "Plumber"
    assert item.operating_hours == [{"monday": "Open 24 hours"}] and item.address_state == "shown"


def test_distinct_bounded_types_and_original_ranking_signal():
    item = entry(types=[" Red ", "red", None, 3, "BLUE"] + [str(i) for i in range(30)])
    assert item.categories == ["Red", "BLUE"] + [str(i) for i in range(18)] and item.category == "Plumber"
    assert entry(types=None, type=None).categories == []
    assert entry(operating_hours={"sunday": "Closed"}).operating_hours == {"sunday": "Closed"}


@pytest.mark.parametrize("bad", [[], [{}], {"monday": []}, {"monday": " "}, {"monday": "\0"},
    {"noday": "Closed"}, [{"monday": "Closed"}] * 8, {"friday": "A" * 501}, "unknown"])
def test_malformed_hours_are_isolated(bad):
    item = entry(operating_hours=bad)
    assert item.operating_hours is None and item.address_state == "shown"
    assert item.categories == ["Plumber", "HVAC contractor"]


@pytest.mark.parametrize("bad", [" ", None, {}, 0, "bad\0address", "\ud800"])
def test_bad_addresses_do_not_damage_other_fields(bad):
    item = entry(address=bad)
    assert item.address_state == "not_shown" and item.operating_hours and item.categories


def strip_new_fields(point):
    for row in point["listings"]:
        for key in ("categories", "operating_hours", "address_state"):
            del row[key]


@pytest.mark.anyio
async def test_v1_exact_bytes_checksum_and_mixed_versions_rejected():
    run = Harness(lines=LINES[:1])
    current = await run.run()
    assert current.schema_version == "local_rank_grid_snapshot_v2"
    raw = current.model_dump(mode="json", exclude={"snapshot_checksum"})
    raw["schema_version"] = "local_rank_grid_snapshot_v1"
    for point in raw["businesses"][0]["points"]:
        strip_new_fields(point)
    # Pinned from the same deterministic, anonymous nine-point run at 2feb26e.
    checksum = "sha256:5e56df6320144b71fc0eb4502be677edab051c2f29cb6f1a7602ee276fe4a5dc"
    assert request_digest(raw) == checksum
    encoded = canonical_json_bytes(dict(raw, snapshot_checksum=checksum))
    assert len(encoded) == 53006
    saved = LocalRankGridSnapshot.model_validate_json(encoded)
    assert saved.snapshot_checksum == checksum and canonical_json_bytes(saved) == encoded
    await run.redis.set(run.stage.store.key(saved.snapshot_id), encoded)
    assert canonical_json_bytes(await run.run()) == encoded and len(run.sent) == 9
    raw["schema_version"] = "local_rank_grid_snapshot_v2"
    with pytest.raises(ValidationError, match="version mismatch"):
        LocalRankGridSnapshot.model_validate_json(canonical_json_bytes(dict(raw, snapshot_checksum=request_digest(raw))))


@pytest.mark.anyio
async def test_v1_checkpoint_replay_does_not_spend_another_attempt():
    run = Harness(lines=LINES[:1])
    previous = await run.run()
    await run.redis.delete(run.stage.store.key(previous.snapshot_id))
    for key in await run.redis.keys("*:checkpoint:*"):
        data = json.loads(await run.redis.get(key))
        if data.get("direction") == "NW":
            strip_new_fields(data)
            data["listings"][0]["category"] = "Old category"
            await run.redis.set(key, canonical_json_bytes(data))
    upgraded = await run.run()
    first = upgraded.businesses[0].points[0].listings[0]
    assert first.categories == ["Old category"] and first.address_state == "not_shown"
    assert first.operating_hours is None and upgraded.schema_version == "local_rank_grid_snapshot_v2"
    assert len(run.sent) == previous.request_count == upgraded.request_count == 9
