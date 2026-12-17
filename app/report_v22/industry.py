"""V26: compare saved places, not host names. No collection at report time."""
import re
from typing import Literal

from app.industry_profiles.catalog import CATALOG, profile_id
from app.report_v22.models import StrictModel


class IndustrySignal(StrictModel):
    status: Literal["observed", "not_seen", "not_assessed"]
    checked: int
    evidence_refs: list[str]


class LocalLead(StrictModel):
    query: str
    channel: Literal["maps", "local_pack"]
    customer: int
    position: int
    peer_index: int
    evidence_ref: str


class MapObservation(StrictModel):
    """A ranked listing, never a substitute for a bound comparison profile."""
    query: str
    cid: str
    display_name: str
    position: int
    customer: int
    evidence_ref: str


class IndustryComparison(StrictModel):
    map_observations: list[MapObservation]
    local_leads: list[LocalLead]
    profile: Literal["generic", "plumbing_hvac"]
    revision: Literal[1]
    mode_hint: Literal["unknown", "service_area"]
    services: dict[str, str]
    page_signals: list[str]
    signals: list[dict[str, IndustrySignal]]
    extra_categories: list[list[str]]
    replies: list[str | None]


SIGNALS = {
    "insurance": ({"home", "about", "service_detail"}, r"\b(?:fully insured|licensed and insured|liability insurance|\d+[- ]year warranty)\b"),
    "emergency": ({"home", "service_detail"}, r"\b(?:24/7|24.hours?|same.day|emergency) (?:plumbing|service|repairs?|appointments?|hvac|plumbers?)\b"),
    "financing": ({"home", "service_detail"}, r"\b(?:financing (?:options|available|for|plans)|apply for financing|we offer financing|payment plans)\b"),
    "service_area": ({"home", "contact", "service_detail"}, r"\b(?:areas we serve|cities we serve|service areas?|proudly serving)\b"),
}


def measure_pages(inventory, root, source, parsed_paths):
    from app.report_v22.customer_narrative import source_ref
    result = {}
    for key, (types, pattern) in SIGNALS.items():
        seen, refs = {}, []
        for n, page in enumerate(inventory.selected_pages if inventory else []):
            path = f"{root}/selected_pages/{n}/deep_snapshot"
            if page.page_type not in types or path not in parsed_paths or not page.deep_snapshot:
                continue
            seen[str(page.deep_snapshot.final_url)] = page.page_type
            text = " ".join(page.deep_snapshot.text.split())
            if re.search(pattern, text, re.I):
                refs.append(source_ref(source, path + "/text"))
        complete = len(seen) >= 5 and types <= set(seen.values())
        result[key] = IndustrySignal(status="observed" if refs else "not_seen" if complete else "not_assessed",
                                     checked=len(seen), evidence_refs=refs)
    return result


def local_leads(sources, search_rows):
    from app.report_v22.customer_narrative import source_ref
    from app.competitors_v22.map_panel import cid_of
    serp, peers = sources.get("serp"), sources.get("competitor")
    if not serp or not peers or peers.binding.identity_match_status != "matched":
        return []
    eligible = {}
    for i, p in enumerate(peers.payload.competitors, 1):
        cid = cid_of(p.competitor.public_gbp_url)
        if cid and p.public_gbp and p.public_gbp.provider_cid == cid:
            eligible[cid] = i
    results = {}
    for qi, run in enumerate(serp.payload.query_runs):
        for ri, record in enumerate(run.results):
            channel = record.result_type
            if record.provider_cid not in eligible or channel not in ("local_pack", "maps"):
                continue
            own = getattr(search_rows[qi], channel)
            if own.status != "observed" or record.position >= own.position:
                continue
            index = eligible[record.provider_cid]
            key = (qi, channel, index)
            if key not in results or record.position < results[key].position:
                results[key] = LocalLead(query=run.query, channel=channel, customer=own.position,
                    position=record.position, peer_index=index,
                    evidence_ref=source_ref(serp, f"/payload/query_runs/{qi}/results/{ri}/position"))
    return sorted(results.values(), key=lambda r:(r.position, r.peer_index, r.query, r.channel))


def map_only(sources, search_rows, leads, profile):
    """A Maps winner without a website may be named only in its actual query."""
    from app.report_v22.customer_narrative import source_ref

    serp = sources.get("serp")
    if not serp or profile == "generic":
        return []
    signals = [term for line in CATALOG[profile]["lines"] for term in line["signals"]]
    names = {}
    for run in serp.payload.query_runs:
        for row in run.results:
            if row.provider_cid and row.result_type == "maps":
                names.setdefault(row.provider_cid, set()).add(row.display_name.casefold())
    observations = []
    for qi, run in enumerate(serp.payload.query_runs):
        own = search_rows[qi].maps
        if own.status != "observed" or own.position <= 1 or run.maps_call.status != "succeeded":
            continue
        if any(l.query == run.query and l.channel == "maps" for l in leads):
            continue
        # Only one unambiguous #1. A shared website is not an identity signal.
        first = [(n, r) for n, r in enumerate(run.results) if r.result_type == "maps" and r.position == 1]
        if len(first) != 1:
            continue
        ri, winner = first[0]
        cid = winner.provider_cid
        own_keys = {r.provider_cid for r in run.results if r.result_type == "maps" and r.position == own.position}
        if (winner.url or not cid or not cid.isascii() or not cid.isdecimal() or len(names[cid]) != 1
                or len(own_keys) != 1 or None in own_keys or cid in own_keys
                or not any(s in c.casefold() for s in signals for c in winner.categories)):
            continue
        observations.append(MapObservation(query=run.query, cid=cid, display_name=winner.display_name,
            position=1, customer=own.position, evidence_ref=source_ref(serp, f"/payload/query_runs/{qi}/results/{ri}")))
    return observations


def industry_comparison(request, raw, sources, parsed_paths, search_rows):
    context = request.evidence_input.context
    rows = raw.get("gbp_comparison", {}).get("rows", [])
    own = rows[0]["metrics"]["categories"]["value"] if rows else None
    profile = profile_id(context.target_market.country_code, [context.primary_service, *(own or [])])
    config = CATALOG[profile]
    extra, ratios, signals = [], [], []
    for i, row in enumerate(rows):
        categories = row["metrics"]["categories"]["value"]
        extra.append([c for c in categories or [] if own and c.casefold() not in {s.casefold() for s in own}])
        ratio = row["metrics"]["visible_replies"]
        ratios.append(f'{ratio["numerator"]}/{ratio["denominator"]}' if ratio["denominator"] else None)
        site = sources.get("competitor" if i else "site")
        inventory = (site.payload.competitors[i-1].site_inventory if i else site.payload) if site else None
        root = f"/payload/competitors/{i-1}/site_inventory" if i else "/payload"
        signals.append(measure_pages(inventory, root, site, parsed_paths) if profile != "generic" else {})
    leads = local_leads(sources, search_rows)
    return IndustryComparison(map_observations=map_only(sources, search_rows, leads, profile),
                              local_leads=leads, profile=profile, revision=1, mode_hint=config["defaultMode"],
                              services=CATALOG["serviceMap"], page_signals=config["pageSignals"],
                              signals=signals, extra_categories=extra, replies=ratios)


def add_organic_competition(rows, serp, context):
    """Only a domain and its own title are asserted for an organic result."""
    from app.report_v22.customer_narrative import DIRECTORIES, source_ref
    from app.report_v22.evidence_bindings import host
    from app.competitors_v22.candidates import _blocked_domain
    if not serp or profile_id(context.target_market.country_code, [context.primary_service, *serp.payload.queries]) == "generic":
        return
    own = host(context.site_url)
    for index, row in enumerate(rows):
        peers = {}
        row.page_one_peers = []
        if row.organic.status == "not_checked":
            continue
        for offset, r in sorted(enumerate(serp.payload.query_runs[index].results), key=lambda item: item[1].position):
            if r.result_type != "organic" or not r.url or r.position >= (row.organic.position or 10001):
                continue
            domain = host(r.url)
            if not domain or domain == own or domain in peers or _blocked_domain(domain) or domain in DIRECTORIES:
                continue
            if domain in {"quora.com", "todayshomeowner.com", "reddit.com", "homestars.com", "nextdoor.com", "diamondcertified.org"}:
                continue
            if not re.search(r"\b(plumb\w*|hvac|heating|air conditioning|furnace|drain|cooling|chauffage|plomb\w*)\b", r.display_name, re.I):
                continue
            label = re.split(r"\s+[|–—-]\s+|:\s+", r.display_name)[0].strip()
            if len(label) > 50 or not re.fullmatch(r"[\w &’'.-]+",label) or not re.search(r"plumb|heating|cooling|hvac",label,re.I):
                label=domain.split('.')[0].capitalize()
            peers[domain] = f"{label} (#{r.position})"
            row.organic.evidence_refs.append(source_ref(serp, f"/payload/query_runs/{index}/results/{offset}"))
            if len(peers) == 3:
                break
        row.page_one_peers = list(peers.values())
