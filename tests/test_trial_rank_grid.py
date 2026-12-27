"""Synthetic fixtures only. pytest-socket also blocks live calls in this suite."""

from datetime import UTC, datetime, timedelta
import json

import pytest

from scripts import trial_rank_grid as grid

TARGET = dict(name="Example Plumbing", data_id="id-1", latitude=40.5, longitude=-96.5)
KEY = "synthetic-secret-123"
START = datetime(2026, 1, 1, tzinfo=UTC)
META = {"status": "Success", "id": "example-search"}
ROWS = [dict(title=f"Shop {i}", data_id=f"id-{i}", place_id=f"p{i}") for i in range(25)]


def record(rows, **extra):
    return dict(point=next(grid.plan(TARGET, "A")), requested_at=START.isoformat(),
                http_status=200, reason=None,
                raw=dict(search_metadata=META, local_results=rows, **extra))


def test_geometry_and_dry_run(tmp_path, capsys):
    grid.run(tmp_path, TARGET, "dry_run")
    output = [json.loads(x) for x in capsys.readouterr().out.splitlines()]
    assert not list(tmp_path.iterdir())
    assert len({(p["latitude"], p["longitude"]) for p in output}) == 9
    nw, n, ne, w, c, e, sw, s, se = output[:9]
    assert nw["latitude"] == n["latitude"] == ne["latitude"] > c["latitude"] > s["latitude"]
    assert nw["longitude"] < w["longitude"] < c["longitude"] < e["longitude"] < ne["longitude"]
    assert sw["longitude"] < s["longitude"] < se["longitude"]
    assert (c["latitude"], c["longitude"]) == (TARGET["latitude"], TARGET["longitude"])
    assert c["params"] == dict(engine="google_maps", type="search", q="plumber",
                               device="mobile", hl="en", gl="us", ll="@40.5000000,-96.5000000,14z")
    assert {p["zoom"] for p in output if p["group"] == "C"} == {11, 14}


def test_organic_ids_ads_and_similar_names():
    wrong = dict(title=TARGET["name"], data_id="other", place_id="p1")
    points = [grid.parse(record([wrong, dict(ROWS[1], sponsored=True)] + ROWS,
                                ads=[ROWS[1]])),
              grid.parse(record([wrong])), grid.parse(record([{"place_id": "p1"}])),
              grid.parse(record([dict(title=TARGET["name"])]))]
    assert grid.identify(points, TARGET) == ["p1"]
    assert [p["rank"] for p in points] == [3, None, 1, None]
    assert [p["status"] for p in points] == ["ranked", "not_in_top_20", "ranked", "not_in_top_20"]
    p = points[0]
    assert p["count"] == 20 and len(p["ads"]) == 2
    assert p["ads"][0]["rank"] is None and p["ads"][1]["is_ad"]
    assert p["similar_names"][0]["data_id"] == "other"
    assert p["organic"][0]["rating"] is None
    assert points[2]["organic"][0]["name"] is None
    assert grid.parse(record(ROWS[2:] + [ROWS[1]]))["count"] == 20


@pytest.mark.parametrize("rows", [None, {}, "broken", [], [None], [{}], [ROWS[1], {}]])
def test_unrecognized_is_not_empty(rows):
    assert grid.parse(record(rows))["status"] == "failed"


def test_explicit_empty():
    r = record(None, error="Google hasn't returned any results for this query.",
               search_information={"local_results_state": "Fully empty"})
    del r["raw"]["local_results"]
    p = grid.parse(r)
    assert p["status"] == "not_in_top_20" and p["count"] == 0
    r["raw"]["search_metadata"] = {"status": "Error"}
    assert grid.parse(r)["status"] == "failed"


@pytest.mark.parametrize("a,b,expected", [(True, True, "A"), (True, False, "A"),
                                          (False, True, "B"), (False, False, None)])
def test_priority(a, b, expected):
    valid = [dict(status="ranked", count=i) for i in [10, 12, 14, 14, 16, 16, 17, 20]]
    fail = dict(status="failed", count=None)
    groups = {"A": valid + [fail] if a else valid[1:] + [fail, fail],
              "B": valid + [fail] if b else valid + [dict(status="ranked", count=13)]}
    assert grid.choose(groups) == expected


@pytest.mark.parametrize("first,last,expected", [
    (1, 4, dict(comparison="rank_delta", delta=3, over_3=False)),
    (18, 3, dict(comparison="rank_delta", delta=-15, over_3=True)),
    (None, None, dict(comparison="consistent_exact_rank_unknown")),
    (None, 17, dict(comparison="necessarily_over_3", over_3=True)),
    (2, None, dict(comparison="necessarily_over_3", over_3=True)),
    (18, None, dict(comparison="indeterminate", over_3=None)),
    (None, 20, dict(comparison="indeterminate", over_3=None)),
    (0, 1, dict(comparison="excluded")), (None, 0, dict(comparison="excluded")),
])
def test_repeat(first, last, expected):
    def point(rank):
        return dict(status="failed" if rank == 0 else "ranked" if rank else "not_in_top_20", rank=rank)
    assert grid.repeat(point(first), point(last)) == expected


def test_rivals_and_top_three():
    a = grid.parse(record([ROWS[0], ROWS[0], ROWS[1]]))
    b = grid.parse(record(ROWS[:3]))
    b["direction"] = "N"
    grid.identify([a, b], TARGET)
    rivals = grid.rivals([a, b, grid.parse(record(None))])
    assert len(rivals) == 1
    assert rivals[0]["first_count"] == rivals[0]["ahead_count"] == 2
    assert not grid.top_three_equal(a, b)
    assert grid.top_three_equal(b, b)
    assert grid.top_three_equal(b, grid.parse(record(None))) is None


@pytest.fixture
def trial(tmp_path, monkeypatch):
    monkeypatch.setenv("SERPAPI_KEY", KEY)
    monkeypatch.setattr(grid, "now", lambda: START)
    calls = []

    def fake(params, key):
        calls.append(params)
        return 200, json.dumps(dict(search_metadata=META, local_results=ROWS,
                                    url="https://example.test/?api_key=" + key, echo=key))

    monkeypatch.setattr(grid, "fetch", fake)
    return calls


def test_full_budget_and_redaction(trial, tmp_path, monkeypatch, capsys):
    grid.run(tmp_path, TARGET, "day1")
    grid.run(tmp_path, TARGET, "day1")
    assert len(trial) == 27
    monkeypatch.setattr(grid, "now", lambda: START + timedelta(days=1, microseconds=-1))
    with pytest.raises(SystemExit, match="Too early"):
        grid.run(tmp_path, TARGET, "repeat")
    monkeypatch.setattr(grid, "now", lambda: START + timedelta(days=1))
    grid.run(tmp_path, TARGET, "repeat")
    grid.run(tmp_path, TARGET, "repeat")
    assert len(trial) == 36 and trial[:9] == trial[-9:]
    result = json.loads((tmp_path / "results.json").read_text())
    assert len(result["original_vs_D"]) == 9
    assert all(g["success"] == 9 for g in result["groups"].values())
    with pytest.raises(SystemExit, match="budget"):
        grid.attempt(tmp_path, [{}] * 36, dict(group="D", direction="extra"), KEY)
    assert len(trial) == 36
    out = capsys.readouterr()
    assert KEY not in out.out + out.err
    assert all(KEY not in f.read_text() for f in tmp_path.iterdir())


@pytest.mark.parametrize("stage", ["before_send", "after_send"])
def test_crash_does_not_refund_or_replay(stage, trial, tmp_path, monkeypatch):
    save, fetch = grid.save, grid.fetch

    def crash_save(path, data):
        save(path, data)
        raise KeyboardInterrupt

    def crash_fetch(params, key):
        fetch(params, key)
        raise KeyboardInterrupt

    with monkeypatch.context() as m:
        if stage == "before_send":
            m.setattr(grid, "save", crash_save)
        else:
            m.setattr(grid, "fetch", crash_fetch)
        with pytest.raises(KeyboardInterrupt):
            grid.run(tmp_path, TARGET, "day1")
    grid.run(tmp_path, TARGET, "day1")
    assert len(trial) == (26 if stage == "before_send" else 27)
    assert len({json.dumps(t) for t in trial}) == len(trial)
    report = json.loads((tmp_path / "results.json").read_text())
    assert report["attempts"] == 27 and report["points"][0]["status"] == "failed"


@pytest.mark.parametrize("code,msg", [(401, ""), (429, ""), (402, ""), (200, "Invalid API key"),
                                      (400, "Your account has run out of searches")])
def test_sticky_stop(code, msg, trial, tmp_path, monkeypatch):
    def denied(params, key):
        trial.append(params)
        return code, json.dumps(dict(error=msg))
    monkeypatch.setattr(grid, "fetch", denied)
    for _ in range(2):
        with pytest.raises(SystemExit):
            grid.run(tmp_path, TARGET, "day1")
    assert len(trial) == 1


def test_timeouts_stop_at_18(trial, tmp_path, monkeypatch, capsys):
    def timeout(params, key):
        trial.append(params)
        raise TimeoutError(key)
    monkeypatch.setattr(grid, "fetch", timeout)
    grid.run(tmp_path, TARGET, "day1")
    with pytest.raises(SystemExit):
        grid.run(tmp_path, TARGET, "repeat")
    assert len(trial) == 18
    out = capsys.readouterr()
    assert KEY not in out.out + out.err
    assert all(KEY not in f.read_text() for f in tmp_path.iterdir())


def test_fallback_and_repeat_use_the_same_zoom(trial, tmp_path, monkeypatch):
    def selective(params, key):
        trial.append(params)
        rows = ROWS[:14] if params["ll"].endswith("14z") else ROWS
        return 200, json.dumps(dict(search_metadata=META, local_results=rows))

    monkeypatch.setattr(grid, "fetch", selective)
    grid.run(tmp_path, TARGET, "day1")
    monkeypatch.setattr(grid, "now", lambda: START + timedelta(hours=24))
    grid.run(tmp_path, TARGET, "repeat")
    assert len(trial) == 36
    assert all(p["ll"].endswith("11z") for p in trial[9:])
    assert all(p["q"] == "furnace repair" for p in trial[18:27])
    assert trial[9:18] == trial[27:]


def test_group_budget_independent_of_total(trial, tmp_path):
    point = next(grid.plan(TARGET, "A"))
    records = [{"point": p} for p in grid.plan(TARGET, "A")]
    with pytest.raises(SystemExit, match="budget"):
        grid.attempt(tmp_path, records, point, KEY)
    assert not trial


def test_no_key_in_malformed_or_escaped_body():
    escaped = KEY.replace("s", r"\u0073")
    body = '{"api_key":"other","link":"https://example.test/?api_key=' + escaped + '"}'
    assert grid.clean(body, KEY) == dict(api_key="[redacted]",
                                        link="https://example.test/?api_key=[redacted]")
    assert KEY not in grid.clean("not JSON " + KEY, KEY)
