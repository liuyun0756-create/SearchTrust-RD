"""One-off Maps trial. Python 3.11+, POSIX. No application imports or database.

Put name, data_id, latitude and longitude in ~/.local/state/searchtrust-trial-45/
target.json. Use --dry-run first, --day1 once, then --repeat after 24 hours.
Only live runs read SERPAPI_KEY. --report is offline. Never reset the state
directory: the same ledger is used across invocations and working copies.
"""

import argparse
import fcntl
import http.client
import json
import math
import os
import re
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from statistics import median
from urllib.parse import urlencode

HOME = Path.home() / ".local/state/searchtrust-trial-45"
DIRECTIONS = "NW N NE W Center E SW S SE".split()
ZOOMS = {"A": 14, "B": 11}
LIMIT = 36


def now():
    return datetime.now(UTC)


def plan(target, group, source=None):
    zoom = ZOOMS[source or group]
    query = "furnace repair" if group == "C" else "plumber"
    step = math.degrees(8 / 6371.0088)
    for index, direction in enumerate(DIRECTIONS):
        row, col = divmod(index, 3)
        lat = target["latitude"] + (1 - row) * step
        lon = target["longitude"] + (col - 1) * step / math.cos(math.radians(lat))
        params = dict(engine="google_maps", type="search", q=query, hl="en",
                      gl="us", device="mobile", ll=f"@{lat:.7f},{lon:.7f},{zoom}z")
        yield dict(group=group, row=row + 1, col=col + 1, direction=direction,
                   latitude=round(lat, 7), longitude=round(lon, 7),
                   query=query, zoom=zoom, params=params)


def save(path, value):
    # A request may start only after both the file and directory are durable.
    with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", delete=False) as f:
        json.dump(value, f, ensure_ascii=False, allow_nan=False, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(f.name, path)
    fd = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def fetch(params, key):
    # Exactly one GET: no redirect, retry, connection reuse or URL logging.
    conn = http.client.HTTPSConnection("serpapi.com", timeout=45)
    try:
        conn.request("GET", "/search.json?" + urlencode(dict(params, api_key=key)))
        response = conn.getresponse()
        return response.status, response.read().decode("utf-8", "replace")
    finally:
        conn.close()


def clean(body, key):
    try:
        obj = json.loads(body, parse_constant=lambda _: None)
    except ValueError:
        obj = body
    # Decode JSON escapes before filtering; redact echoed credential fields too.
    def redact(v):
        if isinstance(v, dict):
            return {redact(k): "[redacted]" if k.lower() in {"api_key", "serpapi_key"}
                    else redact(x) for k, x in v.items()}
        if isinstance(v, list):
            return [redact(x) for x in v]
        if isinstance(v, str):
            return re.sub(r"(?i)(api_key=)[^&\s]+", r"\1[redacted]", v.replace(key, "[redacted]"))
        return v
    return redact(obj)


def blocked(code, obj):
    if code in {401, 402, 403, 429}:
        return True
    msg = obj.get("error") if isinstance(obj, dict) else obj
    return bool(re.search(
        r"api[ _-]?key|unauthori[sz]ed|forbidden|quota|rate.?limit|too many|throughput|"
        r"exceed|run out|out of searches|no (?:more )?searches|credit|balance|"
        r"insufficient|limit reached|account (?:has been )?(?:disabled|suspended)",
        str(msg or ""), re.I))


def is_ad(item):
    flags = ("ad", "ads", "is_ad", "sponsored", "is_sponsored")
    return (str(item.get("type")).lower() in {"ad", "ads", "advertisement", "sponsored", "sponsored listing"}
            or any(str(item.get(k)).lower() in {"true", "1", "ad", "sponsored"} for k in flags))


def listing(item, rank):
    gps = item.get("gps_coordinates")
    gps = gps if isinstance(gps, dict) else {}
    return dict(rank=rank, is_ad=rank is None, position=item.get("position"),
                name=item.get("title") or item.get("name"), place_id=item.get("place_id"),
                data_id=item.get("data_id"), latitude=gps.get("latitude"),
                longitude=gps.get("longitude"), category=item.get("type"),
                categories=item.get("types"), rating=item.get("rating"),
                reviews=item.get("reviews"), website=item.get("website"))


def string_id(value):
    return isinstance(value, str) and bool(value.strip())


def parse(record):
    obj = record["raw"]
    obj = obj if isinstance(obj, dict) else {}
    metadata = obj.get("search_metadata")
    meta = metadata if isinstance(metadata, dict) else {}
    point = dict(record["point"], requested_at=record["requested_at"],
                 http_status=record["http_status"], search_id=meta.get("id"),
                 status="failed", reason=record["reason"] or "invalid_response",
                 rank=None, count=None, organic=[], ads=[], similar_names=[])
    if point["http_status"] != 200 or meta.get("status") != "Success" or record["reason"]:
        return point
    rows = obj.get("local_results")
    info = obj.get("search_information")
    state = info.get("local_results_state") if isinstance(info, dict) else None
    error = obj.get("error")
    empty_msg = str(error).lower() in {"google hasn't returned any results for this query.",
                                       "google maps hasn't returned any results for this query."}
    empty = str(state).lower() == "fully empty" or empty_msg
    if error and not empty_msg:
        return point
    if empty and rows in (None, []):
        rows = []
    elif empty or not isinstance(rows, list) or not rows:
        return point
    ads = obj.get("ads", [])
    if not isinstance(ads, list):
        return point
    organic, sponsored = [], []
    for index, item in enumerate(ads + rows):
        if not isinstance(item, dict) or not any(
            string_id(item.get(k)) for k in ("title", "name", "place_id", "data_id")
        ) or any(item.get(k) is not None and not isinstance(item[k], str)
                 for k in ("place_id", "data_id", "title", "name")):
            return point
        if index < len(ads) or is_ad(item):
            sponsored.append(listing(item, None))
        elif len(organic) < 20:
            organic.append(listing(item, len(organic) + 1))
    if not organic and not empty:
        return point
    point.update(status="not_in_top_20", reason=None, count=len(organic),
                 organic=organic, ads=sponsored)
    return point


def identify(points, target):
    # Bind only from a co-observation; never override a contradictory data_id.
    places = {x["place_id"] for p in points for x in p["organic"] + p["ads"]
              if x["data_id"] == target["data_id"] and x["place_id"]}
    brand = re.findall(r"\w+", target["name"].casefold())[0]
    for point in points:
        for x in point["organic"] + point["ads"]:
            match = (x["data_id"] == target["data_id"] if x["data_id"]
                     else x["place_id"] in places)
            if match and not x["is_ad"] and point["rank"] is None:
                point.update(status="ranked", rank=x["rank"])
            elif not match and brand in re.findall(r"\w+", (x["name"] or "").casefold()):
                point["similar_names"].append(x)
    return sorted(places)


def stats(points):
    counts = [p["count"] for p in points if p["status"] != "failed"]
    mid = median(counts) if counts else None
    return dict(success=len(counts), failed=len(points) - len(counts), median=mid,
                eligible=len(counts) >= 8 and mid >= 15)


def choose(groups):
    return next((g for g in ("A", "B") if stats(groups[g])["eligible"]), None)


def label(p):
    return p["rank"] or ("Failed" if p["status"] == "failed" else "20+")


def identity(x):
    if x["data_id"]:
        return ("data_id", x["data_id"])
    if x["place_id"]:
        return ("place_id", x["place_id"])
    return None


def rivals(points):
    counts = {}
    for p in points:
        if p["status"] == "failed" or p["rank"] == 1:
            continue
        for x in p["organic"]:
            if p["rank"] and x["rank"] >= p["rank"]:
                break
            key = identity(x) or (p["direction"], x["rank"])
            entry = counts.setdefault(key, dict(name=x["name"], data_id=x["data_id"],
                                                place_id=x["place_id"], first=[], ahead=[]))
            if x["rank"] == 1:
                entry["first"].append(p["direction"])
            if p["direction"] not in entry["ahead"]:
                entry["ahead"].append(p["direction"])
    rows = [dict(v, first_count=len(v["first"]), ahead_count=len(v["ahead"])) for v in counts.values()]
    return sorted(rows, key=lambda v: (-v["first_count"], -v["ahead_count"]))


def top_three_equal(a, b):
    if min(len(a["organic"]), len(b["organic"])) < 3:
        return None
    same = []
    for x, y in zip(a["organic"][:3], b["organic"][:3]):
        for field in ("data_id", "place_id"):
            if x[field] and y[field]:
                same.append(x[field] == y[field])
                break
        else:
            return None
    return all(same)


def repeat(a, d):
    if "failed" in (a["status"], d["status"]):
        return {"comparison": "excluded"}
    x, y = a["rank"], d["rank"]
    if x and y:
        return {"comparison": "rank_delta", "delta": y - x, "over_3": abs(y - x) > 3}
    if not x and not y:
        return {"comparison": "consistent_exact_rank_unknown"}
    if (x or y) <= 17:
        return {"comparison": "necessarily_over_3", "over_3": True}
    return {"comparison": "indeterminate", "over_3": None}


def due(records, source):
    latest = max(datetime.fromisoformat(r["finished_at"] or r["requested_at"])
                 for r in records if r["point"]["group"] == source)
    return latest + timedelta(hours=24)


def summary(records, target):
    points = [parse(r) for r in records]
    places = identify(points, target)
    groups = {g: [p for p in points if p["group"] == g] for g in "ABCD"}
    source = choose(groups) if len(groups["A"]) == len(groups["B"]) == 9 else None
    result = dict(target=target, spacing_km=8, bound_place_ids=places, attempts=len(records),
                  selected=source, repeat_after=due(records, source).isoformat() if source else None,
                  halted=any(r["reason"] == "provider_stop" for r in records),
                  groups={}, A_vs_B=[], original_vs_D=[], points=points)
    for g, batch in groups.items():
        if not batch:
            continue
        grid = {p["direction"]: label(p) for p in batch}
        labels = [grid.get(k) for k in DIRECTIONS]
        result["groups"][g] = dict(stats(batch), grid=[labels[i:i+3] for i in (0, 3, 6)],
                                   competitors=rivals(batch))
    for a, b in zip(groups["A"], groups["B"]):
        result["A_vs_B"].append(dict(direction=a["direction"], A=label(a), B=label(b),
                                     A_count=a["count"], B_count=b["count"],
                                     same_top_three_ordered=top_three_equal(a, b)))
    if source:
        for p, d in zip(groups[source], groups["D"]):
            result["original_vs_D"].append(dict(direction=p["direction"], original=label(p),
                                                D=label(d), **repeat(p, d)))
    return result


def attempt(home, records, point, key):
    group = point["group"]
    path = home / (group + "-" + point["direction"] + ".json")
    if (path.exists() or len(records) >= LIMIT or
            sum(r["point"]["group"] == group for r in records) >= 9):
        raise SystemExit("Duplicate point or exhausted budget")
    record = dict(point=point, requested_at=now().isoformat(), finished_at=None,
                  http_status=None, raw=None, reason="interrupted")
    save(path, record)
    try:
        code, body = fetch(point["params"], key)
    except (OSError, http.client.HTTPException):
        record.update(reason="network_failure")
    else:
        obj = clean(body, key)
        record.update(http_status=code, raw=obj,
                      reason="provider_stop" if blocked(code, obj) else None)
    record["finished_at"] = now().isoformat()
    save(path, record)
    records.append(record)
    print(group, point["direction"], record["reason"] or record["http_status"], flush=True)


def run(home, target, mode):
    if mode == "dry_run":
        for g in "ABCD":
            for src in (ZOOMS if g in "CD" else [None]):
                for point in plan(target, g, src):
                    print(json.dumps(dict(point, if_selected=src, endpoint="https://serpapi.com/search.json",
                                          api_key="[environment only]")))
        return
    with (home / "lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        records = []
        for g in "ABCD":
            for direction in DIRECTIONS:
                path = home / (g + "-" + direction + ".json")
                if path.exists():
                    records.append(json.loads(path.read_text()))
        result = summary(records, target)
        if mode != "report":
            key = os.environ.get("SERPAPI_KEY", "").strip()
            if not key:
                raise SystemExit("Missing SERPAPI_KEY")
            if result["halted"]:
                raise SystemExit("Provider stop is latched")
            if mode == "repeat":
                if not result["selected"] or len(records) < 27:
                    raise SystemExit("Incomplete day one or neither zoom qualified")
                if now() < due(records, result["selected"]):
                    raise SystemExit("Too early; wait until " + result["repeat_after"])
            for g in ("ABC" if mode == "day1" else "D"):
                source = result["selected"] if g in "CD" else None
                if g in "CD" and not source:
                    break
                for point in plan(target, g, source):
                    if any(r["point"] == point for r in records):
                        continue
                    attempt(home, records, point, key)
                    if records[-1]["reason"] == "provider_stop":
                        break
                result = summary(records, target)
                if result["halted"]:
                    break
        save(home / "results.json", result)
        print("Attempts:", len(records), "Selected:", result["selected"],
              "Repeat after:", result["repeat_after"])
        if result["halted"]:
            raise SystemExit("Stopped: credentials, quota or rate limit")


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_mutually_exclusive_group(required=True)
    for mode in ("dry-run", "day1", "repeat", "report"):
        actions.add_argument("--" + mode, dest="mode", action="store_const",
                             const=mode.replace("-", "_"))
    args = parser.parse_args()
    target = json.loads((HOME / "target.json").read_text())
    if set(target) != {"name", "data_id", "latitude", "longitude"} or not all(
        string_id(target[k]) for k in ("name", "data_id")
    ):
        raise SystemExit("Invalid target")
    run(HOME, target, args.mode)


if __name__ == "__main__":
    main()
