"""Deterministic page classification and later deep-page selection rules."""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from datetime import datetime
from urllib.parse import unquote, urlsplit

from app.industry_profiles.catalog import CATALOG
from app.api.v2.models import FirstPartySnapshotEnvelope
from app.collectors.site_inventory_html import HtmlStructure
from app.collectors.site_inventory_models import (
    GscPagePriority,
    InventoryPageRecord,
    SitePageType,
)
from app.collectors.site_inventory_urls import SiteScope, canonicalize_inventory_url


@dataclass(frozen=True)
class ClassificationResult:
    page_type: SitePageType
    reasons: tuple[str, ...]


@dataclass(frozen=True)
class RankedPage:
    page: InventoryPageRecord
    score: float
    reasons: tuple[str, ...]


def _path_segments(url: str) -> list[str]:
    return [segment.casefold() for segment in urlsplit(url).path.split("/") if segment]


def _flat_service_page(segments: list[str], text: str, *, flat_service_subjects=False) -> SitePageType | None:
    """Require corroborating URL and headline signals, not site-wide schema."""
    if len(segments) != 1:
        return None
    slug = set(re.findall(r"[a-z0-9]+", segments[0]))
    excluded = {"blog", "news", "article", "articles", "tips", "how", "why", "when", "what", "guide", "guides", "careers", "jobs", "specials", "discounts", "coupons"}
    if slug & excluded or any(word.isdigit() for word in slug):
        return None
    # Normalize only the service/action terms, preserving other subject words.
    terms = {"services": "service", "repairs": "repair"}
    words = {terms.get(word, word) for word in slug}
    headline = {terms.get(word, word) for word in re.findall(r"[a-z0-9]+", text)}
    actions = {"service", "repair", "installation", "maintenance", "replacement", "cleaning", "inspection", "testing", "flushing", "remodeling"}
    signals = words & headline & actions
    subjects = {word for word in words - actions if len(word) >= 3}
    commercial_offer = "commercial" in words and "commercial" in headline and bool(headline & actions)
    if subjects & headline and (signals or commercial_offer):
        return "service_index" if "service" in words else "service_detail"
    if flat_service_subjects:
        # A flat equipment slug still needs both its subject and a commercial
        # action in the headline. One-word service verbs need trade context.
        service_subjects = {"heater", "furnace", "toilet", "hvac", "filtration", "sewer", "drain"}
        normalized = {"heaters": "heater", "furnaces": "furnace", "toilets": "toilet"}
        slug_terms = {normalized.get(word, word) for word in words}
        headline_terms = {normalized.get(word, word) for word in headline}
        if (slug_terms <= headline_terms and slug_terms & service_subjects and headline_terms & actions
                or words == {"repiping"} and "repiping" in headline and headline & {"plumbing", "plumber", "plumbers"}):
            return "service_detail"
    return None


_TRADE_TERMS = frozenset(
    term.casefold()
    for line in CATALOG["plumbing_hvac"]["lines"]
    for term in [line["head"], *line["signals"], *line["services"]]
) | {
    "electrical", "electrician", "electricians", "electrical services", "plumbers",
    "cooling", "indoor air quality", "air quality", "geothermal", "generators", "generator",
    "water heaters", "water heater", "drains", "sewer", "sewer repair", "roofing",
    "ventilation", "insulation", "ductwork", "emergency plumbing", "panel upgrade",
}
_DATED_PATH = re.compile(r"(?:^|[/_-])(?:19|20)\d{2}[/_-](?:0?[1-9]|1[0-2])(?:[/_-]|$)")


def _words(value: str) -> str:
    return " ".join(re.findall(r"[^\W_]+", unquote(value).casefold()))


@dataclass(frozen=True)
class ServiceScope:
    navigation: frozenset[str]
    primary_service: str
    market: str

    def classify(self, url: str, segments: list[str], h1: str) -> ClassificationResult | None:
        if not segments:
            return None
        leaf = segments[-1]
        if leaf in {"blog", "news", "insights", "articles"}:
            return ClassificationResult("blog_index", ("blog_index_path",))
        if set(segments) & {"blog", "news", "insights", "articles"} or _DATED_PATH.search("/".join(segments)):
            return ClassificationResult("blog_post", ("blog_path",))
        if leaf in {"contact", "contact-us", "get-in-touch"}:
            return ClassificationResult("contact", ("contact_path",))
        if leaf in {"about", "about-us", "our-story"}:
            return ClassificationResult("about", ("about_path",))
        if set(segments) & {"careers", "career", "jobs", "employment", "reviews", "testimonials",
                             "faq", "faqs", "team", "staff", "privacy", "terms", "legal"}:
            return None
        if leaf in {"service", "services", "what-we-do"}:
            return ClassificationResult("service_index", ("service_index_path",))
        if url.rstrip("/") in self.navigation:
            return ClassificationResult("service_detail", ("homepage_navigation",))
        slug, heading = _words(leaf), _words(h1)
        terms = _TRADE_TERMS | {_words(self.primary_service)}
        if any(part and part in terms for part in (slug, heading)):
            return ClassificationResult("service_detail", ("service_subject",))
        city = _words(self.market.split(",")[0])
        for part in (_words("/".join(segments)), heading):
            phrase = f" {part} "
            if city and f" {city} " in phrase and any(f" {t} " in phrase for t in terms if t):
                return ClassificationResult("service_detail", ("city_and_service",))
        return None


def classify_page(
    *,
    url: str,
    root_url: str,
    structure: HtmlStructure,
    flat_service_subjects: bool = False,
    service_scope: ServiceScope | None = None,
) -> ClassificationResult:
    path = urlsplit(url).path.rstrip("/") or "/"
    root_path = urlsplit(root_url).path.rstrip("/") or "/"
    segments = _path_segments(url)
    joined_path = "/".join(segments)
    text = " ".join(filter(None, (structure.title, structure.h1))).casefold()
    schema_types = {item.casefold() for item in structure.schema_types}

    if path == root_path and urlsplit(url).hostname == urlsplit(root_url).hostname:
        return ClassificationResult("home", ("root_url",))
    path_tokens = {token for segment in segments for token in re.split(r"[-_]+", segment)}
    if path_tokens.intersection({"privacy", "terms", "legal", "cookie", "cookies"}):
        return ClassificationResult("legal", ("legal_path",))
    if service_scope is not None:
        match = service_scope.classify(url, segments, structure.h1 or "")
        if match is not None:
            return match
    if path_tokens.intersection({"faq", "faqs", "questions"}) or "frequently asked" in text or "common questions" in text:
        return ClassificationResult("faq", ("faq_signal",))
    if "product" in schema_types:
        return ClassificationResult("product_detail", ("schema_product",))
    if service_scope is None and schema_types.intersection({"blogposting", "newsarticle", "article"}):
        return ClassificationResult("blog_post", ("schema_article",))
    if any(token in segments for token in {"contact", "contact-us", "get-in-touch"}):
        return ClassificationResult("contact", ("contact_path",))
    if any(token in segments for token in {"about", "about-us", "our-story"}):
        return ClassificationResult("about", ("about_path",))
    if any(token in segments for token in {"team", "staff", "leadership", "people"}):
        return ClassificationResult("team", ("team_path",))
    if any(token in segments for token in {"reviews", "testimonials", "testimonial"}):
        return ClassificationResult("review_testimonial", ("review_path",))
    if any(
        token in segments
        for token in {"case-study", "case-studies", "portfolio", "projects", "our-work"}
    ):
        return ClassificationResult("case_study_portfolio", ("case_study_path",))
    if any(token in segments for token in {"service-area", "service-areas", "areas-we-serve"}):
        return ClassificationResult("service_area", ("service_area_path",))
    if any(token in segments for token in {"location", "locations", "branches", "stores"}):
        return ClassificationResult("location", ("location_path",))
    if segments and segments[-1] in {"services", "service", "what-we-do"}:
        return ClassificationResult("service_index", ("service_index_path",))
    if "services" in segments or "service" in schema_types:
        return ClassificationResult("service_detail", ("service_detail_signal",))
    if service_scope is None and segments and segments[-1] in {"blog", "news", "insights", "resources"}:
        return ClassificationResult("blog_index", ("blog_index_path",))
    if any(token in segments for token in {"blog", "news", "insights"}):
        return ClassificationResult("blog_post", ("blog_path",))
    if segments and segments[-1] in {"products", "shop", "catalog"}:
        return ClassificationResult("product_category", ("product_index_path",))
    if any(token in segments for token in {"products", "product", "shop", "items"}):
        return ClassificationResult("product_detail", ("product_path",))
    service_type = _flat_service_page(segments, text, flat_service_subjects=flat_service_subjects)
    if service_type is not None:
        return ClassificationResult(service_type, ("service_path_and_heading",))
    return ClassificationResult("other", (f"unmatched_path:{joined_path or '/'}",))


_TYPE_SCORES: dict[SitePageType, float] = {
    "home": 10_000,
    "service_index": 700,
    "service_detail": 680,
    "service_area": 650,
    "location": 640,
    "about": 560,
    "contact": 550,
    "team": 520,
    "review_testimonial": 540,
    "case_study_portfolio": 530,
    "faq": 510,
    "blog_index": 260,
    "blog_post": 180,
    "product_category": 450,
    "product_detail": 300,
    "legal": 80,
    "other": 100,
}
_COVERAGE_ORDER: tuple[SitePageType, ...] = (
    "service_index",
    "service_detail",
    "service_area",
    "location",
    "about",
    "contact",
    "team",
    "review_testimonial",
    "case_study_portfolio",
    "faq",
    "product_category",
    "blog_index",
)


def _business_tokens(*values: str) -> set[str]:
    tokens: set[str] = set()
    for value in values:
        tokens.update(
            token for token in re.findall(r"[a-z0-9]+", value.casefold()) if len(token) >= 3
        )
    return tokens


def _rank_page(
    page: InventoryPageRecord,
    *,
    business_tokens: set[str],
    gsc_by_url: dict[str, GscPagePriority],
) -> RankedPage:
    score = _TYPE_SCORES[page.page_type] - min(page.crawl_depth, 20) * 2
    reasons = [f"page_type:{page.page_type}"]
    haystack = " ".join(
        value for value in (str(page.url), page.title or "", page.h1 or "") if value
    ).casefold()
    matches = sorted(token for token in business_tokens if token in haystack)
    if matches:
        score += min(len(matches), 5) * 50
        reasons.append("business_match")
    priority = gsc_by_url.get(str(page.url))
    if priority is not None:
        score += min(
            250,
            math.log1p(priority.impressions) * 12 + math.log1p(priority.clicks) * 24,
        )
        reasons.append("gsc_priority")
    if page.page_type == "home":
        reasons.append("home_required")
    return RankedPage(page=page, score=round(score, 6), reasons=tuple(reasons))


def select_key_pages(
    pages: list[InventoryPageRecord],
    *,
    limit: int,
    primary_service: str,
    target_market: str,
    gsc_priorities: list[GscPagePriority],
    quota_budget: int | None = None,
) -> list[RankedPage]:
    limit = min(max(limit, 0), 500)
    if limit == 0:
        return []
    gsc_by_url = {str(item.url): item for item in gsc_priorities}
    business_tokens = _business_tokens(primary_service, target_market)
    eligible = [
        page
        for page in pages
        if page.check_status == "checked"
        and (page.status_code or 500) < 400
        and "noindex" not in page.meta_robots
    ]
    ranked = sorted(
        (
            _rank_page(
                page,
                business_tokens=business_tokens,
                gsc_by_url=gsc_by_url,
            )
            for page in eligible
        ),
        key=lambda item: (-item.score, str(item.page.url)),
    )

    chosen: list[RankedPage] = []
    chosen_urls: set[str] = set()

    def choose(item: RankedPage) -> None:
        url = str(item.page.url)
        if url not in chosen_urls and len(chosen) < limit:
            chosen.append(item)
            chosen_urls.add(url)

    for item in ranked:
        if item.page.page_type == "home":
            choose(item)
            break
    for page_type in _COVERAGE_ORDER:
        if len(chosen) >= limit:
            break
        candidate = next((item for item in ranked if item.page.page_type == page_type), None)
        if candidate is not None:
            choose(candidate)

    sample_budget = quota_budget if quota_budget is not None else limit
    capped_types = {
        "blog_post": max(2, sample_budget // 5),
        "product_detail": max(2, sample_budget // 5),
    }
    for item in ranked:
        if len(chosen) >= limit:
            break
        cap = capped_types.get(item.page.page_type)
        if cap is not None and sum(
            selected.page.page_type == item.page.page_type for selected in chosen
        ) >= cap:
            continue
        choose(item)
    return chosen


def gsc_priorities_from_snapshots(
    snapshots: list[FirstPartySnapshotEnvelope],
    *,
    scope: SiteScope,
    now: datetime,
) -> list[GscPagePriority]:
    aggregated: dict[str, tuple[float, float, datetime]] = {}
    for snapshot in snapshots:
        if (
            snapshot.source_type != "gsc"
            or snapshot.health_status != "healthy"
            or snapshot.identity_match_status != "matched"
            or (snapshot.expires_at is not None and snapshot.expires_at <= now)
        ):
            continue
        for row in snapshot.normalized_payload.rows:
            dimensions = {item.key.casefold(): item.value for item in row.dimensions}
            raw_url = next(
                (
                    dimensions[key]
                    for key in ("page", "url", "landing_page", "landingpage")
                    if key in dimensions
                ),
                None,
            )
            if raw_url is None:
                continue
            normalized = canonicalize_inventory_url(raw_url, scope=scope)
            if normalized is None:
                continue
            metrics = {item.key.casefold(): item.value for item in row.metrics}
            impressions = max(0.0, metrics.get("impressions", 0.0))
            clicks = max(0.0, metrics.get("clicks", 0.0))
            if impressions == 0 and clicks == 0:
                continue
            previous = aggregated.get(normalized)
            if previous is None:
                aggregated[normalized] = (impressions, clicks, snapshot.fetched_at)
            else:
                aggregated[normalized] = (
                    previous[0] + impressions,
                    previous[1] + clicks,
                    max(previous[2], snapshot.fetched_at),
                )
    return [
        GscPagePriority(
            url=url,
            impressions=values[0],
            clicks=values[1],
            observed_at=values[2],
        )
        for url, values in sorted(aggregated.items())
    ]
