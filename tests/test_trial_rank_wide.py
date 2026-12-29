"""All responses and coordinates are synthetic. No account or network needed."""

import json
import math

import pytest

from scripts import trial_rank_grid as grid
from scripts import trial_rank_wide as wide

TARGET = dict(latitude=0.0, longitude=0.0, data_id="target-id", name="Example services")
TOKEN = "fixture-secret-only"


def response(remote=0, local=None):
    if local is None:
        local = 20 - remote
    items = []
    for i in range(20):
        item = dict(title="Shop", data_id=f"shop-{i}", position=i + 1)
        if i < remote + local:
            item["gps_coordinates"] = dict(latitude=1 if i < remote else 0, longitude=0)
        items.append(item)
    if local:
        items[remote]["data_id"] = TARGET["data_id"]
    return dict(search_metadata={"status": "Success", "id": "synthetic"}, local_results=items)


def record(point, body):
    return dict(point=point, raw=body, reason=None, http_status=200,
                requested_at="2026-01-01T00:00:00+00:00")


def grade(body):
    point = grid.parse(record(next(wide.plan(TARGET)), body))
    grid.identify([point], TARGET)
    return wide.grade(point, TARGET)


@pytest.mark.parametrize("km,region", [(79.999, "local"), (80, "local"), (80.001, "remote")])
def test_radius_is_from_company_not_search_point(km, region):
    body = response()
    body["local_results"][0]["gps_coordinates"]["longitude"] = math.degrees(km / 6371.0088)
    p = grade(body)
    assert p["direction"] == "E"
    assert p["organic"][0]["distance_km"] == pytest.approx(km)
    assert p["organic"][0]["region"] == region


@pytest.mark.parametrize("coords", [None, {}, {"latitude": 0}, {"latitude": True, "longitude": 0},
                                    {"latitude": "0", "longitude": 0}, {"latitude": 91, "longitude": 0}])
def test_unknown_not_counted_or_ranked_as_local(coords):
    body = response()
    body["local_results"][0]["gps_coordinates"] = coords
    p = grade(body)
    assert (p["local_count"], p["remote_count"], p["unknown_count"]) == (19, 0, 1)
    assert p["raw_rank"] == 1 and p["local_rank"] is None
    assert p["first_local"]["data_id"] == "shop-1"
    assert p["map_label"] == "Unknown"


@pytest.mark.parametrize("remote,local,reasons", [
    (2, 15, []), (3, 15, ["remote_above_2"]), (2, 14, ["local_below_15"]),
    (3, 14, ["remote_above_2", "local_below_15"]),
])
def test_thresholds_and_raw_vs_local(remote, local, reasons):
    p = grade(response(remote, local))
    assert p["usable"] == (not reasons)
    assert p["reasons"] == reasons
    assert p["map_label"] == ("Unusable" if reasons else "1")
    assert p["unknown_count"] == 20 - remote - local
    assert p["raw_rank"] == remote + 1 and p["local_rank"] == 1
    assert p["first_local"]["data_id"] == TARGET["data_id"]
    assert p["first_raw"]["data_id"] != TARGET["data_id"]


def test_failed_query_not_an_absence():
    p = grade({})
    assert not p["usable"] and p["reasons"] == ["query_failed"]
    assert p["map_label"] == "Unusable"
    assert p["raw_rank"] is p["local_rank"] is p["local_count"] is p["remote_count"] is None


def test_original_position_and_ads():
    body = response(2)
    body["local_results"].insert(0, dict(title="Ad", sponsored=True, position=1))
    for n, item in enumerate(body["local_results"], 1):
        item["position"] = n
    p = grade(body)
    assert len(p["ads"]) == 1 and p["local_count"] == 18
    assert p["raw_rank"] == 4 and p["organic_rank"] == 3 and p["local_rank"] == 1


def contents(home):
    return {f.name: (f.stat().st_mtime_ns, f.read_bytes()) for f in home.iterdir()}


@pytest.fixture
def trial(tmp_path, monkeypatch):
    old = tmp_path / "old"
    old.mkdir()
    monkeypatch.setattr(grid, "HOME", old)
    monkeypatch.setattr(wide, "HOME", tmp_path / "new")
    monkeypatch.setenv("SERPAPI_KEY", TOKEN)
    (old / "target.json").write_text(json.dumps(TARGET))
    for g in "ACD":
        for p in grid.plan(TARGET, g, "A"):
            count = dict(E=13, SW=5, S=9, SE=9).get(p["direction"], 0) if g == "C" else 0
            wide.path_for(old, p).write_text(json.dumps(record(p, response(count))))
    state = contents(old)
    calls, replies = [], {}

    def fetch(params, key):
        assert key == TOKEN
        calls.append(params)
        assert "device" not in params
        assert len(calls) <= 18
        answer = replies.get(len(calls), response())
        if isinstance(answer, BaseException):
            raise answer
        if isinstance(answer, int):
            return answer, TOKEN
        return 200, json.dumps(dict(answer, echo=TOKEN))

    monkeypatch.setattr(grid, "fetch", fetch)
    yield calls, replies
    assert contents(old) == state


def test_dry_and_full_run_with_restart(trial, capsys):
    calls, _ = trial
    assert wide.run()["baseline_ok"] and not calls
    for _ in range(2):
        report = wide.run(live=True)
        assert report["attempts"] == len(calls) == 18
        assert report["stop_reason"] == "complete"
    assert [p["direction"] for p in report["points"]] == (
        "E SW S SE NW N NE W Center NW N NE W Center E SW S SE".split())
    assert [p["q"] for p in calls] == ["furnace repair"] * 9 + ["plumber"] * 9
    assert len({tuple(sorted(p.items())) for p in calls}) == 18
    for params in calls:
        assert params["ll"].endswith(",13z")
        assert set(params) == {"ll", "q", "hl", "gl", "type", "engine"}
        assert (params["hl"], params["gl"], params["type"], params["engine"]) == (
            "en", "us", "search", "google_maps")
    assert "mobile" not in json.dumps(report).lower()
    out = capsys.readouterr()
    assert TOKEN not in out.out + out.err
    assert all(TOKEN not in f.read_text() for f in wide.HOME.iterdir())


@pytest.mark.parametrize("bad,expected,stop", [
    ([1], 4, "step_1_below_4"), ([4], 4, "step_1_below_4"),
    ([5, 9], 9, "step_2_below_8"), ([5], 18, "complete"),
    ([10, 11, 17, 18], 18, "complete"),
])
def test_step_gates_survive_restart(trial, bad, expected, stop):
    calls, replies = trial
    replies.update({n: response(remote=3) for n in bad})
    for _ in range(2):
        report = wide.run(live=True)
        assert len(calls) == report["attempts"] == expected
        assert report["stop_reason"] == stop


def test_baseline_mismatch_stops_before_first(trial, monkeypatch):
    calls, _ = trial
    target, old = wide.baseline()
    east = next(r for r in old if r["point"]["group"] == "C" and r["point"]["direction"] == "E")
    east["raw"] = response(0)
    monkeypatch.setattr(wide, "baseline", lambda: (target, old))
    with pytest.raises(SystemExit, match="Baseline mismatch"):
        wide.run(live=True)
    assert calls == []


@pytest.mark.parametrize("n,cap", [(2, 4), (5, 18), (18, 18)])
def test_interrupted_slot_stays_spent(trial, n, cap):
    calls, replies = trial
    replies[n] = KeyboardInterrupt()
    with pytest.raises(KeyboardInterrupt):
        wide.run(live=True)
    assert len(calls) == n
    final = wide.run(live=True)
    assert final["attempts"] == len(calls) == cap
    assert sum(p == calls[n-1] for p in calls) == 1
    assert final["points"][n-1]["reason"] == "interrupted"


def test_exit_after_reservation_before_send(trial, monkeypatch):
    calls, _ = trial
    save = grid.save

    def interrupted(path, obj):
        save(path, obj)
        if path.name == "H-E.json":
            raise KeyboardInterrupt

    with monkeypatch.context() as m:
        m.setattr(grid, "save", interrupted)
        with pytest.raises(KeyboardInterrupt):
            wide.run(live=True)
    assert not calls
    assert wide.run(live=True)["attempts"] == 4
    assert len(calls) == 3 and next(wide.plan(TARGET))["params"] not in calls


@pytest.mark.parametrize("error", [401, 402, 403, 429, {"error": "Your account has run out of searches"},
                                   {"error": "Invalid API key"}, {"error": "Rate limited"}])
def test_provider_stop_is_sticky(trial, error):
    calls, replies = trial
    replies[2] = error
    for _ in range(2):
        assert wide.run(live=True)["stop_reason"] == "provider_stop"
        assert len(calls) == 2


def test_no_timeout_retry(trial):
    calls, replies = trial
    replies[1] = TimeoutError(TOKEN)
    result = wide.run(live=True)
    assert result["points"][0]["reason"] == "network_failure"
    assert len(calls) == 4 and result["stop_reason"] == "step_1_below_4"


def test_cannot_write_old_ledger_or_replay_lost_slot(trial, monkeypatch):
    calls, _ = trial
    with monkeypatch.context() as m:
        m.setattr(wide, "HOME", grid.HOME)
        with pytest.raises(SystemExit, match="Separate ledger"):
            wide.run(live=True)
    wide.run(live=True)
    (wide.HOME / "P-SE.json").unlink()
    with pytest.raises(SystemExit, match="regressed"):
        wide.run(live=True)
    assert len(calls) == 18


def test_absence_label_depends_on_quality_not_on_name():
    for remote, label in [(0, "20+"), (3, "Unusable")]:
        body = response(remote)
        body["local_results"][remote].update(title=TARGET["name"], data_id="different")
        p = grade(body)
        assert p["map_label"] == label
        assert p["raw_rank"] is p["local_rank"] is None
