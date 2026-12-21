"""Facts for the v24 customer report, built entirely from frozen evidence."""

from datetime import datetime, timedelta
from itertools import combinations
from typing import Literal
import re
from urllib.parse import unquote, urlsplit

from pydantic import Field, model_serializer
from app.report_v22.industry import IndustryComparison, industry_comparison, add_organic_competition
from app.report_v22.customer_report_version import INDUSTRY_RULESET

from app.report_v22.models import StrictModel
from app.collectors.site_inventory_models import SiteFailure


class ProfileObservation(StrictModel):
    value: float | int
    value_source: Literal["profile", "maps"]
    observed_at: str = Field(json_schema_extra={"format": "date-time"})
    evidence_ref: str


class CustomerProfile(StrictModel):
    match_kind: Literal["machine_matched", "human_confirmed", "automatic", "unresolved"]
    rating: ProfileObservation | None = None
    review_count: ProfileObservation | None = None


class SearchPosition(StrictModel):
    status: Literal["observed", "not_detected", "not_checked"]
    position: int | None
    reason: str
    evidence_refs: list[str]


class SearchRow(StrictModel):
    query: str
    maps: SearchPosition
    local_pack: SearchPosition
    organic: SearchPosition
    page_one_peers: list[str]
    page_one_directories: list[str]


class PageIssue(StrictModel):
    target_path: str
    target_label: str
    http_status: int | None
    impact_tier: int
    role_proof: Literal["linked_category", "service", "contact", "other", "unreferenced"]
    evidence_refs: list[str]


class Coverage(StrictModel):
    pages_checked: int = Field(ge=0, le=50)
    eligible_sample_pages: int = Field(ge=0, le=500)
    applicable_page_types: list[str]
    checked_page_types: list[str]
    scope_complete: bool


class PageMetric(StrictModel):
    status: Literal["observed", "not_seen", "not_assessed"]
    coverage: Coverage
    reason: str


class ContentSample(StrictModel):
    name: str
    metrics: dict[str, PageMetric]
    site_failure: SiteFailure | None


class ServiceObservation(StrictModel):
    evidence_ref: str
    kind: Literal["same_day_service"]


class CustomerNarrative(StrictModel):
    industry: IndustryComparison | None = None

    @model_serializer(mode="wrap")
    def omit_legacy_extension(self, handler):
        value = handler(self)
        if self.industry is None:
            value.pop("industry", None)
        return value

    schema_version: Literal["customer_narrative_v1"] = "customer_narrative_v1"
    customer_profile: CustomerProfile
    search_rows: list[SearchRow] = Field(max_length=10)
    page_issues: list[PageIssue] = Field(max_length=500)
    content_samples: list[ContentSample] = Field(max_length=4)
    review_gap: list[int] = Field(max_length=3)
    review_lead_over: int | None = Field(ge=0)
    same_day_service: ServiceObservation | None = None
    rating_lead_over: float | None = Field(ge=0, le=5)


DIRECTORIES = {
    "angi.com": "Angi",
    "bbb.org": "BBB",
    "bestplumbers.com": "Best Plumbers",
    "homeadvisor.com": "HomeAdvisor",
    "thumbtack.com": "Thumbtack",
    "tripadvisor.com": "Tripadvisor",
    "m.yelp.com": "Yelp",
    "yelp.com": "Yelp",
    "yellowpages.com": "Yellow Pages",
}
SERVICE = {"service_index", "service_detail"}
CORE = {"home", "service_detail"}
APPLICABLE = {
    "credentials": {*CORE, "about"},
    "discount": {*CORE},
    "case_study": {*CORE, "case_study_portfolio"},
    "portfolio": {*CORE, "case_study_portfolio"},
    "service_price": {*CORE},
    "project_budget": {*CORE, "case_study_portfolio"},
    "local_entities": {*CORE, "contact"},
}

def source_ref(source, path):
    return f"{source.binding.snapshot_id}:{path}"


def profile_match_kind(manifest):
    if manifest.execution_type == "public_reassessment":
        return "human_confirmed"
    if not manifest.identity_inheritance or manifest.identity_inheritance.branch != "retained":
        return "machine_matched"
    if manifest.branch_receipt_source == "automatic":
        return "automatic"
    # Pre-provenance inputs keep the historical interpretation during frozen replay.
    return "human_confirmed"


def build_profile(manifest, source, serp, keys, *, selected_id=None):
    from app.report_v22.keyword_visibility import _branch_match

    if not keys or source is None:
        return CustomerProfile(match_kind="unresolved")
    match_kind = profile_match_kind(manifest)
    values = {}
    for kind in ("rating", "review_count"):
        field = getattr(source.payload.record.fields, kind)
        if field.state == "observed":
            values[kind] = ProfileObservation(value=field.value, value_source="profile",
                observed_at=source.binding.fetched_at.isoformat(), evidence_ref=source_ref(source, f"/payload/record/fields/{kind}/value"))
    if len(values) == 2 or not serp or serp.binding.health_status != "healthy" or serp.binding.identity_match_status != "matched":
        return CustomerProfile(match_kind=match_kind, **values)
    matched = []
    for index, run in enumerate(serp.payload.query_runs):
        if run.maps_call.status != "succeeded":
            continue
        for offset, record in enumerate(run.results):
            if (record.result_type == "maps" and record.rating is not None and record.review_count is not None
                    and (record.provider_cid == keys.get("cid") and record.provider_cid
                         or record.provider_place_id == keys.get("place_id") and record.provider_place_id)
                    and _branch_match(record, keys, selected_id) is True):
                matched.append((record, f"/payload/query_runs/{index}/results/{offset}"))
    if len({(record.rating, record.review_count) for record, _ in matched}) == 1:
        record, path = matched[0]
        if all(value.value == getattr(record, kind) for kind, value in values.items()):
            for kind in ("rating", "review_count"):
                if kind not in values:
                    values[kind] = ProfileObservation(value=getattr(record, kind), value_source="maps",
                        observed_at=record.observed_at.isoformat(), evidence_ref=source_ref(serp, path + "/" + kind))
    return CustomerProfile(match_kind=match_kind, **values)


def search_rows(visibility, serp, competitors):
    from app.report_v22.evidence_bindings import host

    names = {host(item.competitor.website_url): item.competitor.business_name for item in competitors}
    local_domains = {}
    if serp:
        for index, run in enumerate(serp.payload.query_runs):
            if run.maps_call.status != "succeeded":
                continue
            for offset, record in enumerate(run.results):
                if record.result_type != "maps" or not record.url or not (record.provider_cid or record.provider_place_id):
                    continue
                domain = host(record.url)
                if domain and domain not in DIRECTORIES:
                    proof = source_ref(serp, f"/payload/query_runs/{index}/results/{offset}/url")
                    keys = (record.provider_cid, record.provider_place_id)
                    local_domains.setdefault(domain, {}).setdefault(keys, (record.display_name, proof))
    peer_domains = {domain: next(iter(candidates.values()))
                    for domain, candidates in local_domains.items() if len(candidates) == 1}
    rows = []
    for index, row in enumerate(visibility.rows):
        channels = {channel: SearchPosition(status=value.status, position=value.position, reason=value.reason,
                        evidence_refs=[source_ref(serp, path) for path in value.evidence_paths] if serp else [])
                    for channel in ("maps", "local_pack", "organic") if (value := getattr(row, channel))}
        peers, directories = [], []
        if serp and row.organic.status == "not_detected":
            results = serp.payload.query_runs[index].results
            for record in sorted(results, key=lambda record: record.position):
                if record.result_type != "organic" or record.url is None:
                    continue
                domain = host(record.url)
                if domain in DIRECTORIES:
                    directories.append(DIRECTORIES[domain])
                elif domain in names:
                    peers.append(names[domain])
                elif domain in peer_domains:
                    name, proof = peer_domains[domain]
                    if name not in peers and len(set(peers)) < 2:
                        peers.append(name)
                        channels["organic"].evidence_refs.append(proof)
        rows.append(SearchRow(query=row.query, **channels, page_one_peers=list(dict.fromkeys(peers))[:2],
                             page_one_directories=list(dict.fromkeys(directories))[:2]))
    return rows


def page_issues(site, categories, *, industry=False):
    from app.report_v22.evidence_adapters.site_counts import eligible_html
    from app.collectors.site_page_scope import is_admin_page, is_system_page

    if site is None:
        return []
    inbound = {}
    for page in site.payload.pages:
        if eligible_html(page):
            for url in page.internal_links:
                if str(url) != str(page.url):
                    inbound.setdefault(str(url), []).append(page)
    category_words = [set(re.findall(r"[a-z]+", category.casefold())) - {"service", "contractor"} for category in categories]
    issues = []
    for offset, page in enumerate(site.payload.pages):
        status = page.status_code
        if industry and status == 429:
            continue
        noindex = eligible_html(page) and any("noindex" in re.split(r"[,\s]+", value.casefold()) for value in page.meta_robots)
        if (page.check_status != "checked" or status is None or is_system_page(page.url, page.final_url)
                or (status < 400 and (not noindex or is_admin_page(page.url) or is_admin_page(page.final_url)))):
            continue
        path = unquote(urlsplit(str(page.url)).path)
        if any(char in path for char in ("\n", "\r", "?", "#")) or not path.startswith("/") or len(path) > 300:
            continue
        proof = inbound.get(str(page.url), [])
        if page.final_url and page.final_url != page.url:
            proof = [*proof, *inbound.get(str(page.final_url), [])]
        slug_label = path.strip("/").split("/")[-1].replace("-", " ")
        slug_label = re.sub(r"\bhvac\b", "HVAC", slug_label, flags=re.I)
        label = slug_label if status >= 400 else page.h1 or page.title or slug_label
        if not label or "://" in label or len(label) > 100:
            label = "homepage" if path == "/" else "website page"
        words = set(path.lower().replace("/", " ").replace("-", " ").split())
        service = page.page_type in SERVICE or any(parent.page_type in SERVICE for parent in proof)
        category_link = service and any(words & category for category in category_words)
        exact_service = category_link and any((words - {"hvac"}) & category for category in category_words)
        if not proof and "internal_link" not in page.discovery_sources and "seed" not in page.discovery_sources:
            tier, role = 0, "unreferenced"
        elif status >= 400 and category_link:
            tier, role = (6 if exact_service else 5), "linked_category"
        elif status >= 400 and service:
            tier, role = 4, "service"
        elif status >= 400 and (page.page_type == "contact" or "contact" in words):
            tier, role = 4, "contact"
        else:
            tier, role = 2, "other"
        issues.append(PageIssue(target_path=path, target_label=label, http_status=status if status >= 400 else None,
            impact_tier=tier, role_proof=role, evidence_refs=[source_ref(site, f"/payload/pages/{offset}")]))
    return sorted(issues, key=lambda issue: (-issue.impact_tier, issue.target_path))


def coverage_for(key, inventory, path, parsed_paths):
    from app.report_v22.evidence_adapters.site_counts import eligible_html

    applicable = APPLICABLE[key]
    checked = {}
    eligible = {}
    if inventory:
        eligible.update({str(page.final_url or page.url): page.page_type for page in inventory.pages
                         if page.page_type in applicable and eligible_html(page)})
        for index, page in enumerate(inventory.selected_pages):
            if page.page_type in applicable and path + f"/selected_pages/{index}/deep_snapshot" in parsed_paths:
                eligible.setdefault(str(page.deep_snapshot.final_url), page.page_type)
                checked[str(page.deep_snapshot.final_url)] = page.page_type
    types = set(checked.values())
    return Coverage(pages_checked=len(checked), eligible_sample_pages=len(eligible),
        applicable_page_types=sorted(applicable), checked_page_types=sorted(types),
        scope_complete=len(checked) >= 5 and applicable <= types)


def same_day_observation(site, parsed_paths):
    if site is None:
        return None
    for index, page in enumerate(site.payload.selected_pages):
        path = f"/payload/selected_pages/{index}/deep_snapshot"
        if path not in parsed_paths or page.page_type not in CORE | {"service_index"}:
            continue
        text = " ".join(page.deep_snapshot.text.split())
        if re.search(r"\b(?:we (?:offer|provide)|ask about) same[- ]day (?:service|appointments)\b", text, re.I):
            return ServiceObservation(kind="same_day_service", evidence_ref=source_ref(site, path + "/text"))
    return None


def compare_profile_metric(observation, competitor_rows, key):
    """Compare bound profile-level values using their original observation times."""
    if observation is None:
        return [], None

    observed_at = datetime.fromisoformat(observation.observed_at)
    window = timedelta(hours=24)
    comparable = []
    for row in competitor_rows:
        metric = row["metrics"][key]
        if (metric["status"] != "observed" or metric["lower_bound"]
                or not metric["sampled_at"] or not metric["source_refs"]):
            continue
        sampled_at = datetime.fromisoformat(metric["sampled_at"].replace("Z", "+00:00"))
        if abs(sampled_at - observed_at) <= window:
            comparable.append((metric["value"], sampled_at))

    def in_window(candidates):
        for size in (3, 2):
            for group in combinations(candidates, size):
                times = [observed_at, *(at for _, at in group)]
                if max(times) - min(times) <= window:
                    return [value for value, _ in group]
        return []

    higher = in_window([pair for pair in comparable if pair[0] > observation.value])
    lower = in_window(comparable) if all(value < observation.value for value, _ in comparable) else []
    return higher, max(lower, default=None)


def build_customer_narrative(manifest, request, raw, *, parsed_paths):
    from app.report_v22.keyword_visibility import assess_bound_profile, build_keyword_visibility

    sources = {source.kind: source for source in request.evidence_input.sources}
    customer, serp, site, competitor = (sources.get(kind) for kind in ("public_gbp", "serp", "site", "competitor"))
    competitors = competitor.payload.competitors if competitor else []
    if manifest.ruleset_version == INDUSTRY_RULESET:
        from app.report_v22.keyword_visibility import bound_listing_ids
        keys = bound_listing_ids(request)
    else:
        match = assess_bound_profile(request, include_observed_url=True, strict_branch=True)
        keys = match[0] if match else {}
    is_industry = manifest.ruleset_version == INDUSTRY_RULESET
    visibility = build_keyword_visibility(request, record_read_limits=True, bound_profile=keys, industry=is_industry)
    profile = build_profile(manifest, customer, serp, keys,
                            selected_id=request.business_identity.selected_branch_ref if is_industry else None)
    competitor_rows = raw.get("gbp_comparison", {}).get("rows", [])[1:]
    higher, review_lead = compare_profile_metric(profile.review_count, competitor_rows, "review_count")
    _, rating_lead = compare_profile_metric(profile.rating, competitor_rows, "rating")
    samples = []
    for index, row in enumerate(raw.get("landing_page_comparison", {}).get("rows", [])):
        item = competitors[index - 1] if index else None
        inventory = item.site_inventory if item else site.payload if site else None
        metrics = {}
        for key, metric in row["metrics"].items():
            coverage = coverage_for(key, inventory, row["inventory_path"], parsed_paths)
            failed = metric["reason"] in {"identity_unresolved", "source_unavailable", "target_city_unavailable"}
            status = ("observed" if metric["status"] == "observed" else
                      "not_seen" if coverage.scope_complete and not failed else "not_assessed")
            reason = "site_unavailable" if item and item.site_status == "unavailable" else (
                "insufficient_page_type_coverage" if status == "not_assessed" and not failed else metric["reason"])
            metrics[key] = PageMetric(status=status, coverage=coverage, reason=reason)
        samples.append(ContentSample(name=row["name"], metrics=metrics,
                                     site_failure=item.site_failure if item else None))
    categories = customer.payload.record.fields.categories if keys else None
    rows = search_rows(visibility, serp, competitors)
    industry = None
    if manifest.ruleset_version == INDUSTRY_RULESET:
        industry = industry_comparison(request, raw, sources, parsed_paths, rows)
        if industry.profile != "generic":
            add_organic_competition(rows, serp, request.evidence_input.context)
    return CustomerNarrative(industry=industry, customer_profile=profile, search_rows=rows,
        page_issues=page_issues(site, categories.value if categories and categories.state == "observed" else [], industry=industry is not None),
        content_samples=samples, review_gap=sorted((int(value) for value in higher), reverse=True),
        review_lead_over=int(review_lead) if review_lead is not None else None,
        rating_lead_over=rating_lead,
        same_day_service=same_day_observation(site, parsed_paths))
