"""Bound the public projection before prioritization; never mutate frozen evidence."""
from collections import defaultdict
from hashlib import sha256
import re

from app.report_v22.public_rule_catalog import AHEAD, DOMAIN, OBSERVED
from app.report_v22.capability import instant


def _bucket(target):
    query, channel, *_ = target.rsplit(" · ", 4)
    for name, pattern in (
        ("HVAC", r"hvac|furnace|duct|ac|cooling|heating|air conditioning"),
        ("Electrical", r"electric\w*|wiring|panel"),
        ("Plumbing", r"plumb\w*|drain|water heater|repip\w*|sewer"),
    ):
        if re.search(r"\b(?:" + pattern + r")\b", query, re.I):
            return channel, name
    return channel, query


def _id(prefix, keys):
    digest = sha256("\n".join(sorted(keys)).encode()).hexdigest()
    return prefix + (digest if prefix == "fn_" else digest[:12])


def _compact(items, n):
    if len(items) <= n:
        return items
    return items[:n-1] + [f"{len(items)-n+1} additional limitations omitted."]


def bound_public_graph(raw):
    """Keep representable historical documents unchanged. Compact oversized graphs only."""
    findings, actions, evidence = raw["findings"], raw["actions"], raw["evidence"]
    for item in [*findings, *evidence]:
        item["limitations"] = _compact(item["limitations"], 20)
    if len(findings) <= 50 and len(evidence) <= 500 and len(actions) <= 1000 and all(
        len(a["finding_ids"]) <= 20 and len(a["target"]) <= 1990 and len(a["dependencies"]) <= 2
        for a in actions
    ):
        return

    original = {f["id"]: f for f in findings}
    refs = {e["id"]: e for e in evidence}
    missing = sorted((f for f in findings if f["rule_id"] == DOMAIN), key=lambda f: f["target"])
    alias = {}
    if len(missing) > 1:
        # A query's Google call status is shared by organic and local. Prefer a
        # channel-specific result path, keeping the original value and path together.
        keys = []
        for f in missing:
            query, channel, *_ = f["target"].rsplit(" · ", 4)
            label = f"{query} · {channel}"
            key = min(f["evidence_ids"], key=lambda k: ("/results/" not in refs[k]["field_path"], k))
            if key not in keys:
                keys.append(key)
                refs[key]["object"] = label
        combined = _id("fn_", [f["id"] for f in missing])
        alias = {f["id"]: combined for f in missing}
        notes = list(dict.fromkeys(line for f in missing for line in f["limitations"]))
        # Include an explicit index even if the per-finding reference limit is hit.
        if len(keys) > 20:
            notes.insert(0, f"{len(keys)-20} further channel references omitted.")
        keys = keys[:20]
        fact = f"The site domain was not seen in {len(missing)} saved keyword/channel samples."
        merged = dict(missing[0], id=combined, target="Domain visibility across saved searches",
                      observed_fact=fact, evidence_ids=keys,
                      observed_at=max((refs[k]["observed_at"] for k in keys), key=instant),
                      limitations=_compact(notes, 20))
        findings = [f for f in findings if f["id"] not in alias] + [merged]
        raw["limitations"].append(f"Grouped {len(missing)} keyword/channel observations into one domain finding.")

    # Contact checks carry independent evidence. Keep these first, then whole
    # findings, never a partial set of the facts supporting a retained finding.
    required = {k for c in raw.get("contact_checks", []) for k in c["evidence_ids"]}
    rank = {"critical": 0, "high": 1, "medium": 2, "low": 3}
    ordered = sorted(findings, key=lambda f: (rank[f["severity"]], f["rule_id"] == OBSERVED, f["id"]))
    kept = {}
    for f in ordered:
        linked = required.union(f["evidence_ids"])
        if len(kept) < 50 and len(linked) <= 500:
            kept[f["id"]] = f
            required = linked
    raw["findings"] = list(kept.values())
    extras = [k for k in refs if k not in required]
    required.update(extras[:500-len(required)])
    raw["evidence"] = [e for k, e in refs.items() if k in required]

    indices = {k: j for j, k in enumerate(kept)}
    rebuilt, available = [], set()
    omitted = 0
    for action in actions:
        if not set(action["dependencies"]) <= available or len(action["dependencies"]) > 2:
            omitted += 1
            continue
        groups = defaultdict(list)
        for key in action["finding_ids"]:
            f = original[key]
            if alias.get(key, key) in kept:
                bucket = _bucket(f["target"]) if f["rule_id"] in (DOMAIN, AHEAD) else None
                groups[bucket].append(f)
        if not groups:
            omitted += 1
            continue
        for i, (bucket, group) in enumerate(groups.items()):
            if len(rebuilt) >= 1000:
                omitted += 1
                continue
            ids = sorted({alias.get(f["id"], f["id"]) for f in group}, key=indices.get)
            if len(ids) > 20:
                raw["limitations"].append(f"{len(ids)-20} lower priority action references omitted.")
            ids = ids[:20]
            if bucket is None and set(ids) == set(action["finding_ids"]) and len(action["target"]) <= 1990:
                rebuilt.append(action)
                available.add(action["id"])
                continue
            first = kept[ids[0]]
            aid = action["id"] if not i else _id("ac_review_market_", [f["id"] for f in group])
            target = "\n".join(dict.fromkeys(kept[k]["target"] for k in ids))
            if bucket:
                channel, topic = bucket
                terms = list(dict.fromkeys(f["target"].rsplit(" · ", 4)[0] for f in group if alias.get(f["id"], f["id"]) in ids))
                target = f"{topic} · {channel}: " + "; ".join(terms)
            if len(target) > 1990:
                target = f"See {len(ids)} linked findings for the full list of targets."
            materials = []
            for m in action["materials"]:
                _, sep, instructions = m["body"].partition("\n\n")
                body = "Observed: " + first["observed_fact"] + sep + instructions
                basis = first["evidence_ids"]
                if bucket and first["rule_id"] == DOMAIN:
                    labels = {term + " · " + channel for term in terms}
                    basis = [k for k in basis if refs[k]["object"] in labels]
                    if not basis:
                        continue
                materials.append(dict(m, id=aid+"-material", target=target, evidence_ids=basis,
                                      body=body if len(body) <= 2000 else instructions or first["observed_fact"]))
            if not materials and action["materials"]:
                omitted += 1
                continue
            rebuilt.append(dict(action, id=aid, target=target, finding_ids=ids, materials=materials,
                                steps=["Target: "+target, *action["steps"][1:]]))
            available.add(aid)
    raw["actions"] = rebuilt
    if not rebuilt:
        raw["action_state"] = "insufficient_basis"
    for count, name in [(len(findings)-len(kept), "findings"),
            (len(evidence)-len(raw["evidence"]), "evidence items"), (omitted, "action groups")]:
        if count:
            raw["limitations"].append(f"{count} lower priority {name} omitted.")
