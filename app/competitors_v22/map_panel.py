"""One vote per keyword, not one per engine, URL or branch alias."""
from collections import defaultdict
from urllib.parse import parse_qs, urlsplit

from app.industry_profiles.catalog import CATALOG, profile_id


def cid_of(url):
    cid = parse_qs(urlsplit(str(url)).query).get("cid", [""])[0]
    return cid if cid.isascii() and cid.isdigit() else None


def panel_order(records, snapshot, business, service, market, *, limit=3):
    customer = cid_of(business.public_gbp_url)
    branches = defaultdict(list)
    places = defaultdict(set)
    for run in snapshot.query_runs:
        for row in run.results:
            if row.result_type not in ("maps", "local_pack") or not row.provider_cid:
                continue
            branches[row.provider_cid].append(row)
            if row.provider_place_id:
                places[row.provider_place_id].add(row.provider_cid)

    def positions(rows):
        result = {}
        for row in rows:
            key = row.query, row.result_type
            result[key] = min(row.position, result.get(key, row.position))
        return result

    own = branches.get(customer, [])
    ranks = positions(own)
    own_count = next((r.review_count for r in own if r.review_count is not None), None)
    categories = {c.casefold() for r in own for c in r.categories}
    industry = profile_id(market.country_code, [service, *snapshot.queries])
    signals = [word for line in CATALOG[industry]["lines"] for word in line["signals"]]
    ordered = []
    for record in records:
        candidate = record.candidate
        if candidate is None:
            continue
        cid = cid_of(candidate.public_gbp_url)
        rows = branches.get(cid, [])
        if not rows or cid == customer or any(len(places[r.provider_place_id]) > 1 for r in rows):
            continue
        if len({r.provider_place_id for r in rows if r.provider_place_id}) > 1:
            continue
        peer_categories = {c.casefold() for r in rows for c in r.categories}
        if signals and not any(word in c for word in signals for c in peer_categories):
            continue
        peer = positions(rows)
        wins = {key[0] for key, position in peer.items() if key in ranks and position < ranks[key]}
        common = len(categories & peer_categories)
        overlap = common / max(1, len(categories | peer_categories))
        count = next((r.review_count for r in rows if r.review_count is not None), None)
        distance = abs(own_count - count) if own_count is not None and count is not None else float("inf")
        reason = (f"Ahead on {len(wins)} distinct Maps or local queries: " + ", ".join(sorted(wins))
                  if wins else f"Local benchmark, not a verified winner: {common} shared categories; "
                  + (f"{count:,} reviews." if count is not None else "review count unknown."))
        candidate = candidate.model_copy(update={"relevance_reason": reason[:290]})
        # With equal wins, prefer a closer review benchmark over a much
        # smaller listing with a marginally larger category overlap.
        ordered.append(((-len(wins), distance, -overlap, -candidate.query_appearance_count,
                         candidate.best_position, cid), record.model_copy(update={"candidate": candidate})))
    # One website crawl per host. Keep the stronger branch, never merge its reviews.
    seen = set()
    selected = []
    for _, record in sorted(ordered, key=lambda item: item[0]):
        host = record.identity.normalized_domain
        if host not in seen:
            selected.append(record)
            seen.add(host)
    return selected[:limit]
