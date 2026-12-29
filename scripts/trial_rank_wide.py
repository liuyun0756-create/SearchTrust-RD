"""Isolated 13z follow-up to trial_rank_grid (Python 3.11+, POSIX).

Run python -m scripts.trial_rank_wide --check before --wide. Only --wide
can search. The original ledger is read-only. Keep the separate 18-slot
directory intact across all runs. --report reconstructs results offline.
"""

import argparse
import fcntl
import json
import math
import os

if __package__:
    from scripts import trial_rank_grid as grid
else:
    import trial_rank_grid as grid


HOME = grid.HOME.with_name("searchtrust-trial-46")
LIMIT = 18
RADIUS_KM = 80
FIRST = ("E", "SW", "S", "SE")
EXPECTED_REMOTE = dict(zip(FIRST, (13, 5, 9, 9)))
STEPS = (
    ("H", FIRST),
    ("H", tuple(d for d in grid.DIRECTIONS if d not in FIRST)),
    ("P", tuple(grid.DIRECTIONS)),
)


def distance_km(center, item):
    lat, lon = item.get("latitude"), item.get("longitude")
    if not all(type(v) in (int, float) and -bound <= v <= bound
               for v, bound in ((lat, 90), (lon, 180))):
        return None
    a, b = map(math.radians, (center["latitude"], lat))
    dl = math.radians(lon - center["longitude"])
    h = math.sin((a - b) / 2) ** 2 + math.cos(a) * math.cos(b) * math.sin(dl / 2) ** 2
    return 2 * 6371.0088 * math.asin(math.sqrt(min(1, h)))


def grade(point, center):
    """Keep original positions for audit, but only confirmed locals get a local rank."""
    result = dict(point)
    result["params"] = {k: v for k, v in point["params"].items() if k != "device"}
    result["organic_rank"] = result.pop("rank")
    result.update(raw_rank=None, local_rank=None, local_count=None, remote_count=None,
                  unknown_count=None, first_local=None, first_raw=None, reasons=[],
                  usable=False, map_label="Unusable")
    if point["status"] == "failed":
        result["reasons"].append("query_failed")
        return result
    local = remote = unknown = 0
    rows = []
    for item in point["organic"][:20]:
        distance = distance_km(center, item)
        row = dict(item, distance_km=distance, local_rank=None)
        if distance is None:
            row["region"] = "unknown"
            unknown += 1
        elif distance > RADIUS_KM:
            row["region"] = "remote"
            remote += 1
        else:
            local += 1
            row.update(region="local", local_rank=local)
            if local == 1:
                result["first_local"] = row
        if item["rank"] == result["organic_rank"]:
            position = item["position"]
            result["raw_rank"] = position if type(position) is int and position > 0 else item["rank"]
            result["local_rank"] = row["local_rank"]
        rows.append(row)
    if remote > 2:
        result["reasons"].append("remote_above_2")
    if local < 15:
        result["reasons"].append("local_below_15")
    result.update(organic=rows, first_raw=rows[0] if rows else None, local_count=local,
                  remote_count=remote, unknown_count=unknown, usable=not result["reasons"])
    if result["usable"]:
        if result["local_rank"] is not None:
            result["map_label"] = str(result["local_rank"])
        else:
            result["map_label"] = "20+" if result["raw_rank"] is None else "Unknown"
    return result


def plan(target):
    for step, (group, directions) in enumerate(STEPS, 1):
        reference = "C" if group == "H" else "A"
        source = {p["direction"]: p for p in grid.plan(target, reference, "A")}
        for direction in directions:
            p = source[direction]
            params = {k: p["params"][k] for k in ("engine", "type", "q", "hl", "gl")}
            params["ll"] = f"@{p['latitude']:.7f},{p['longitude']:.7f},13z"
            yield dict(p, group=group, step=step, zoom=13, params=params)


def path_for(home, point):
    return home / f"{point['group']}-{point['direction']}.json"


def baseline():
    """Re-parse saved responses rather than trusting old ranks or quality labels."""
    target = json.loads((grid.HOME / "target.json").read_text())
    records = []
    for group in ("A", "C", "D"):
        for point in grid.plan(target, group, "A"):
            record = json.loads(path_for(grid.HOME, point).read_text())
            if record["point"] != point:
                raise SystemExit("Unexpected baseline coordinates or parameters")
            records.append(record)
    return target, records


def decision(points):
    """Check earlier gates on every resume, including a resume exactly at a gate."""
    if any(p["reason"] == "provider_stop" for p in points):
        return "provider_stop"
    if len(points) >= 4 and not all(p["usable"] for p in points[:4]):
        return "step_1_below_4"
    if len(points) >= 9 and sum(p["usable"] for p in points[:9]) < 8:
        return "step_2_below_8"
    if len(points) >= LIMIT:
        return "complete"
    return None


def summary(target, original, records):
    points = [grid.parse(r) for r in original + records]
    bindings = grid.identify(points, target)
    graded = [grade(p, target) for p in points]
    old, wide = graded[:len(original)], graded[len(original):]
    bad = {g: [p["direction"] for p in old if p["group"] == g and not p["usable"]]
           for g in "ACD"}
    observed = {p["direction"]: p["remote_count"] for p in old
                if p["group"] == "C" and not p["usable"]}
    checked = (bad == {"A": [], "C": list(FIRST), "D": []} and observed == EXPECTED_REMOTE)
    return dict(target=target, spacing_km=8, radius_km=RADIUS_KM, bound_place_ids=bindings,
                baseline_ok=checked, baseline_unusable=bad, baseline_14z=old,
                attempts=len(records), limit=LIMIT, points=wide,
                step=wide[-1]["step"] if wide else None,
                stop_reason=decision(wide) if checked else "baseline_mismatch")


def load_slots(schedule):
    records = []
    for i, point in enumerate(schedule):
        path = path_for(HOME, point)
        if not path.exists():
            continue
        record = json.loads(path.read_text())
        if i != len(records) or record["point"] != point:
            raise SystemExit("Missing or inconsistent slot; refusing to search")
        records.append(record)
    saved = HOME / "results.json"
    if saved.exists() and json.loads(saved.read_text())["attempts"] > len(records):
        raise SystemExit("Ledger regressed; refusing to search")
    return records


def run(live=False):
    if HOME.resolve() == grid.HOME.resolve() or HOME.resolve().is_relative_to(grid.HOME.resolve()):
        raise SystemExit("Separate ledger required")
    target, original = baseline()
    schedule = list(plan(target))
    key = os.environ.get("SERPAPI_KEY", "").strip() if live else None
    HOME.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (HOME / "lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        records = load_slots(schedule)
        while True:
            report = summary(target, original, records)
            grid.save(HOME / "results.json", report)
            if not report["baseline_ok"]:
                raise SystemExit("Baseline mismatch; no search allowed")
            if not live or report["stop_reason"] or len(records) >= LIMIT:
                return report
            if not key:
                raise SystemExit("Missing SERPAPI_KEY")
            # Fixed prefix, no other transport path. The shared writer fsyncs the
            # reservation first, disables retries, and persists a sanitized response.
            grid.attempt(HOME, records, schedule[len(records)], key)


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group(required=True)
    modes.add_argument("--check", action="store_true", help="Check baseline and print plan offline")
    modes.add_argument("--report", action="store_true", help="Rebuild results offline")
    modes.add_argument("--wide", action="store_true", help="Run remaining eligible searches")
    args = parser.parse_args()
    report = run(live=args.wide)
    print("Baseline unusable:", report["baseline_unusable"])
    if args.check:
        for p in plan(report["target"]):
            print(p["step"], p["direction"], json.dumps(p["params"]))
    print("Attempts:", report["attempts"], "Step:", report["step"], "Stop:", report["stop_reason"])
    if report["stop_reason"] == "provider_stop":
        raise SystemExit("Provider stop is latched")


if __name__ == "__main__":
    main()
