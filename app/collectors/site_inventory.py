"""Orchestration for bounded v2.2 full-site inventory collection."""

from __future__ import annotations

import asyncio
import hashlib
from collections import Counter, deque
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import Protocol, cast
from urllib.parse import urlsplit

from app.collectors.site_inventory_discovery import (
    RobotsPolicy,
    discover_sitemap_urls,
    load_robots,
)
from app.collectors.site_inventory_fetcher import (
    BoundedSiteFetcher,
    SiteFetchError,
    SiteFetchResponse,
)
from app.collectors.site_inventory_firecrawl import FirecrawlMapResult
from app.collectors.site_inventory_html import HtmlStructure, extract_html_structure
from app.collectors.site_inventory_models import (
    DISCOVERY_SOURCE_ORDER,
    SITE_PAGE_TYPE_ORDER,
    DeepPageAttempt,
    DeepPageSnapshot,
    DiscoverySource,
    GscPagePriority,
    InventoryCount,
    InventoryErrorCode,
    InventoryPageRecord,
    SelectedPageRecord,
    SiteInventorySnapshot, SiteInventorySnapshotV2, SiteInventorySnapshotV3, InventoryPageRecordV2,
)
from app.collectors.site_inventory_selection import RankedPage, ServiceScope, classify_page, select_key_pages
from app.collectors.site_inventory_urls import SiteScope, canonicalize_inventory_url
from app.collectors.site_page_scope import SYSTEM_PAGE_EXCLUSION, is_system_page
from app.preflight_v22.urls import UrlSafetyError, UrlUnreachableError


Clock = Callable[[], datetime]
_HTML_TYPES = {"text/html", "application/xhtml+xml"}
FEWER_PAGES_THAN_TARGET = "The website exposed fewer pages than the sampling target."


class FirecrawlMapper(Protocol):
    async def map(self, root_url: str, *, limit: int) -> FirecrawlMapResult: ...


_POLITENESS_BUDGET_SECONDS = 240


def _navigation_priority(link: str) -> tuple[bool, int]:
    path = urlsplit(link).path
    # Breadth before depth, deprioritize non-service menu items.
    secondary = {"blog", "news", "career", "careers", "jobs", "coupons", "memberships", "financing"}
    return bool(secondary.intersection(path.casefold().split("/"))), path.count("/")


class SiteInventoryCollectionError(RuntimeError):
    def __init__(self, code: str, message: str, *, http_status=None) -> None:
        super().__init__(message)
        self.code = code
        self.http_status = http_status
        self.user_message = message


@dataclass
class _Candidate:
    url: str
    sources: list[DiscoverySource]
    crawl_depth: int
    prefetched: SiteFetchResponse | None = None


@dataclass(frozen=True)
class _CheckedCandidate:
    candidate: _Candidate
    record: InventoryPageRecord
    structure: HtmlStructure | None
    response: SiteFetchResponse | None


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _error_code(exc: BaseException) -> InventoryErrorCode:
    if isinstance(exc, SiteFetchError) and exc.code in {
        "unsafe_target",
        "page_timeout",
        "response_too_large",
        "content_unsupported",
        "http_error",
    }:
        return cast(InventoryErrorCode, exc.code)
    if isinstance(exc, UrlSafetyError):
        return "unsafe_target"
    return "http_error"


class SiteInventoryCollector:
    def __init__(
        self,
        *,
        fetcher: BoundedSiteFetcher,
        firecrawl: FirecrawlMapper | None,
        structural_max_bytes: int,
        sitemap_max_bytes: int,
        sitemap_decompressed_max_bytes: int,
        sitemap_max_files: int,
        sitemap_max_depth: int,
        batch_size: int,
        deep_max_bytes: int = 2_000_000,
        resource_limits: bool = False,
        sampling_quality: bool = False,
        contact_coverage: bool = False,
        reuse_deep_structure: bool = False,
        customer_page_scope: bool = False,
        clock: Clock = _utc_now,
    ) -> None:
        self.fetcher = fetcher
        self.firecrawl = firecrawl
        self.structural_max_bytes = structural_max_bytes
        self.sitemap_max_bytes = sitemap_max_bytes
        self.sitemap_decompressed_max_bytes = sitemap_decompressed_max_bytes
        self.sitemap_max_files = sitemap_max_files
        self.sitemap_max_depth = sitemap_max_depth
        self.batch_size = batch_size
        self.deep_max_bytes = deep_max_bytes
        self.resource_limits = resource_limits
        self.sampling_quality = sampling_quality
        self.contact_coverage = contact_coverage
        self.reuse_deep_structure = reuse_deep_structure and resource_limits
        self.customer_page_scope = customer_page_scope
        self._service_scope: ServiceScope | None = None
        self._excluded_system_page = False
        self._restored_structures: dict[str, InventoryPageRecord] = {}
        self.contact_urls: list[str] = []
        self._contact_structural_success = False
        self.clock = clock

    def _exclude_system_page(self, *urls):
        if self.customer_page_scope and is_system_page(*urls):
            self._excluded_system_page = True
            return True
        return False

    async def collect(
        self,
        *,
        site_url: str,
        discovery_limit: int,
        deep_analysis_limit: int,
        primary_service: str = "",
        target_market: str = "",
        gsc_priorities: list[GscPagePriority] | None = None,
    ) -> SiteInventorySnapshot:
        discovery_limit = min(max(discovery_limit, 1), 500)
        deep_analysis_limit = min(max(deep_analysis_limit, 1), 50)
        self._restored_structures.clear()
        self._excluded_system_page = False
        started_at = self.clock()
        initial_scope = SiteScope.from_root(site_url)
        try:
            root_response = await self.fetcher.fetch(
                initial_scope.root_url,
                scope=initial_scope,
                max_bytes=self.structural_max_bytes,
                accepted_media_types=_HTML_TYPES,
                **({"allow_prefix": True} if self.resource_limits else {}),
            )
        except (SiteFetchError, UrlUnreachableError) as exc:
            raise SiteInventoryCollectionError(
                "root_unreachable",
                "The site homepage could not be reached for inventory collection.",
            ) from exc
        except UrlSafetyError as exc:
            raise SiteInventoryCollectionError(
                "unsafe_target",
                "The site homepage is not a safe public target.",
            ) from exc
        if root_response.status_code >= 400:
            raise SiteInventoryCollectionError(
                "root_unreachable",
                "The site homepage returned an HTTP error.",
                http_status=root_response.status_code,
            )
        if self._exclude_system_page(initial_scope.root_url, root_response.final_url):
            raise SiteInventoryCollectionError("empty_inventory", SYSTEM_PAGE_EXCLUSION)

        scope = SiteScope.from_root(root_response.final_url)
        robots = await load_robots(
            self.fetcher,
            scope=scope,
            max_bytes=min(self.sitemap_max_bytes, 1_000_000),
        )
        limitations = list(robots.limitations)
        # Two host slots per candidate (initial request + redirect or deep read).
        # Bound planned politeness waits, not the number of *failed* requests.
        configured_limit = discovery_limit
        if robots.crawl_delay:
            discovery_limit = min(discovery_limit, 1 + int(_POLITENESS_BUDGET_SECONDS / (2 * robots.crawl_delay)))
            if discovery_limit < configured_limit:
                limitations.append("Robots crawl delay limited the site sample; unchecked pages are not failures.")

        candidates: dict[str, _Candidate] = {}
        queue: deque[str] = deque()
        records: dict[str, InventoryPageRecord] = {}
        structural_responses: dict[str, SiteFetchResponse] = {}
        truncated = False
        known_urls: set[str] = set()
        home_contact = False

        def add_candidate(
            raw_url: str,
            source: DiscoverySource,
            depth: int,
            *,
            base_url: str | None = None,
            prefetched: SiteFetchResponse | None = None,
        ) -> bool:
            nonlocal truncated
            if self._exclude_system_page(raw_url):
                return False
            if self.contact_coverage and raw_url in self.contact_urls[1:] and self._contact_structural_success:
                return False
            if self.sampling_quality:
                from app.collectors.site_page_scope import is_admin_page
                if is_admin_page(raw_url):
                    note = "An administrative URL was excluded from the public page sample."
                    if note not in limitations:
                        limitations.append(note)
                    return False
            normalized = canonicalize_inventory_url(
                raw_url,
                base_url=base_url,
                scope=scope,
            )
            if normalized is None or (source != "seed" and not robots.allowed(normalized)):
                return False
            if normalized in records:
                current = records[normalized]
                if source not in current.discovery_sources:
                    records[normalized] = current.model_copy(
                        update={"discovery_sources": [*current.discovery_sources, source]}
                    )
                return True
            if normalized in candidates:
                current = candidates[normalized]
                if source not in current.sources:
                    current.sources.append(source)
                current.crawl_depth = min(current.crawl_depth, depth)
                if prefetched is not None:
                    current.prefetched = prefetched
                return True
            if len(records) + len(candidates) >= discovery_limit:
                truncated = True
                return False
            candidates[normalized] = _Candidate(
                url=normalized,
                sources=[source],
                crawl_depth=depth,
                prefetched=prefetched,
            )
            queue.append(normalized)
            return True

        # The v11 discovery scan only provides links; incomplete text is never evidence.
        if self.contact_coverage:
            from app.collectors.site_contact_coverage import discover_contacts
            contact_links, known_urls = discover_contacts(root_response.decode(), scope)
            if not contact_links and root_response.truncated and discovery_limit >= 2 and deep_analysis_limit >= 2 and robots.allowed(scope.root_url):
                try:
                    scan = await self.fetcher.fetch(scope.root_url, scope=scope,
                        max_bytes=4_000_000, accepted_media_types=_HTML_TYPES)
                    if scan.status_code < 400 and not scan.truncated:
                        root_response = scan
                        contact_links, known_urls = discover_contacts(scan.decode(), scope)
                    else:
                        limitations.append("contact_discovery_incomplete")
                except (SiteFetchError, UrlSafetyError, UrlUnreachableError):
                    limitations.append("contact_discovery_incomplete")
            from app.collectors.site_contact_coverage import home_contact_complete
            home_contact = not root_response.truncated and home_contact_complete(root_response.decode(), scope)
            self.contact_urls = [u for u in contact_links if robots.allowed(u)][:2] if len(known_urls | {scope.root_url}) <= 20 and not home_contact else []
            if discovery_limit < 2 or deep_analysis_limit < 2:
                self.contact_urls = []
                limitations.append("contact_not_checked:budget_limit")
        add_candidate(scope.root_url, "seed", 0, prefetched=root_response)
        for url in self.contact_urls:
            add_candidate(url, "internal_link", 1)

        if self.customer_page_scope or discovery_limit < configured_limit:
            home = extract_html_structure(root_response.decode(), page_url=root_response.final_url, scope=scope)
        if self.customer_page_scope:
            self._service_scope = ServiceScope(
                frozenset(url.rstrip("/") for url in home.navigation_links), primary_service, target_market,
            )
        if discovery_limit < configured_limit:
            # Don't let sitemap order exhaust a slow host's slots before its primary navigation.
            if "nofollow" not in home.meta_robots:
                for url in sorted(home.internal_links, key=_navigation_priority):
                    add_candidate(url, "internal_link", 1)

        declared_sitemaps = list(robots.sitemaps)
        if declared_sitemaps and len(candidates) < discovery_limit:
            result = await discover_sitemap_urls(
                self.fetcher,
                scope=scope,
                sitemap_urls=declared_sitemaps,
                robots=robots,
                max_files=self.sitemap_max_files,
                max_depth=self.sitemap_max_depth,
                max_bytes=self.sitemap_max_bytes,
                max_decompressed_bytes=self.sitemap_decompressed_max_bytes,
                page_limit=max(discovery_limit, 21) if self.contact_coverage else discovery_limit,
            )
            limitations.extend(result.limitations)
            sitemap_urls = result.page_urls
            if self.contact_coverage and not home_contact and len(set(sitemap_urls) | set(candidates) | known_urls) <= 20 and discovery_limit >= 2 and deep_analysis_limit >= 2:
                from app.collectors.site_contact_coverage import contact_path
                sitemap_contacts = sorted(u for u in sitemap_urls if contact_path(u) and robots.allowed(u))
                self.contact_urls = list(dict.fromkeys(self.contact_urls + sitemap_contacts))[:2]
                sitemap_urls = tuple(self.contact_urls) + tuple(u for u in sitemap_urls if u not in self.contact_urls)
            known_urls.update(sitemap_urls)
            for url in sitemap_urls:
                add_candidate(url, "robots_sitemap", 1)

        default_sitemap = f"{scope.root_url.rstrip('/')}/sitemap.xml"
        if default_sitemap not in declared_sitemaps and len(candidates) < discovery_limit:
            result = await discover_sitemap_urls(
                self.fetcher,
                scope=scope,
                sitemap_urls=[default_sitemap],
                robots=robots,
                max_files=self.sitemap_max_files,
                max_depth=self.sitemap_max_depth,
                max_bytes=self.sitemap_max_bytes,
                max_decompressed_bytes=self.sitemap_decompressed_max_bytes,
                page_limit=max(discovery_limit, 21) if self.contact_coverage else discovery_limit,
            )
            limitations.extend(result.limitations)
            sitemap_urls = result.page_urls
            if self.contact_coverage and not home_contact and len(set(sitemap_urls) | set(candidates) | known_urls) <= 20 and discovery_limit >= 2 and deep_analysis_limit >= 2:
                from app.collectors.site_contact_coverage import contact_path
                sitemap_contacts = sorted(u for u in sitemap_urls if contact_path(u) and robots.allowed(u))
                self.contact_urls = list(dict.fromkeys(self.contact_urls + sitemap_contacts))[:2]
                sitemap_urls = tuple(self.contact_urls) + tuple(u for u in sitemap_urls if u not in self.contact_urls)
            known_urls.update(sitemap_urls)
            for url in sitemap_urls:
                add_candidate(url, "default_sitemap", 1)

        await self._drain_candidates(
            scope=scope,
            robots=robots,
            candidates=candidates,
            queue=queue,
            records=records,
            structural_responses=structural_responses,
            add_candidate=add_candidate,
        )

        if len(records) < discovery_limit:
            if self.firecrawl is None:
                limitations.append("firecrawl_unavailable")
            else:
                firecrawl_result = await self.firecrawl.map(
                    scope.root_url,
                    limit=discovery_limit - len(records),
                )
                if firecrawl_result.limitation:
                    limitations.append(firecrawl_result.limitation)
                for url in firecrawl_result.urls:
                    add_candidate(url, "firecrawl_map", 1)
                await self._drain_candidates(
                    scope=scope,
                    robots=robots,
                    candidates=candidates,
                    queue=queue,
                    records=records,
                    structural_responses=structural_responses,
                    add_candidate=add_candidate,
                )

        if truncated:
            limitations.append("discovery_limit_reached")
        if not records or not any(page.check_status == "checked" for page in records.values()):
            raise SiteInventoryCollectionError(
                "empty_inventory",
                "No usable site pages were available for inventory collection.",
            )
        if any(page.check_status != "checked" or (page.status_code or 500) >= 400 for page in records.values()):
            limitations.append("page_failures_present")

        pages = list(records.values())[:discovery_limit]
        checked_pages = [page for page in pages if page.check_status == "checked"]
        ranked_pages = select_key_pages(
            checked_pages,
            limit=len(checked_pages),
            primary_service=primary_service,
            target_market=target_market,
            gsc_priorities=gsc_priorities or [],
            quota_budget=deep_analysis_limit if self.customer_page_scope else None,
        )
        if self.contact_coverage and len(pages) <= 20 and deep_analysis_limit >= 2:
            from app.collectors.site_contact_coverage import prioritize_contacts
            ranked_pages = prioritize_contacts(ranked_pages, checked_pages, self.contact_urls)
        selected_pages, deep_attempts, deep_limitations = await self._collect_deep_pages(
            ranked_pages,
            scope=scope,
            structural_responses=structural_responses,
            limit=deep_analysis_limit,
            all_candidates_checked="page_failures_present" not in limitations,
        )
        limitations.extend(deep_limitations)
        if self._excluded_system_page:
            limitations.append(SYSTEM_PAGE_EXCLUSION)
        if self.reuse_deep_structure:
            refreshed = self._restored_structures
            if self._service_scope and root_response.truncated:
                for page in pages:
                    url = str(page.url)
                    if page.check_status != "checked" or url.rstrip("/") not in self._service_scope.navigation:
                        continue
                    current = refreshed.get(url, page)
                    result = classify_page(
                        url=url, root_url=scope.root_url, flat_service_subjects=True,
                        service_scope=self._service_scope,
                        structure=HtmlStructure(current.title, current.h1, None, (), tuple(current.schema_types), (), ""),
                    )
                    if result.reasons == ("homepage_navigation",) and current.page_type != "contact":
                        refreshed[url] = current.model_copy(update={
                            "page_type": result.page_type, "classification_reasons": list(result.reasons),
                        })
            pages = [refreshed.get(str(page.url), page) for page in pages]
            checked_pages = [page for page in pages if page.check_status == 'checked']
            # Keep the actual selection order/scores. More discovered links do not
            # schedule another crawl or a second deep-page selection in this run.
            selected_pages = [page.model_copy(update={
                'page_type': refreshed[str(page.url)].page_type,
                'deep_snapshot': page.deep_snapshot.model_copy(update={'page_type': refreshed[str(page.url)].page_type}) if page.deep_snapshot else None,
            }) if str(page.url) in refreshed else page for page in selected_pages]
        if self.contact_coverage and not home_contact and not any(p.deep_analyzed and p.page_type == "contact" for p in selected_pages):
            limitations.append("contact_not_checked:coverage_incomplete")
        page_types = Counter(page.page_type for page in checked_pages)
        sources: Counter[str] = Counter()
        for page in pages:
            sources.update(page.discovery_sources)
        unique_limitations = list(dict.fromkeys(limitations))
        if self.resource_limits and any(getattr(p, "structural_truncated", False) for p in pages):
            limitations.append("Some page content was not checked because only a bounded prefix was available for link discovery.")
            unique_limitations = list(dict.fromkeys(limitations))
        model = SiteInventorySnapshotV3 if self.contact_coverage else SiteInventorySnapshotV2 if self.resource_limits else SiteInventorySnapshot
        return model(
            schema_version="site_inventory_snapshot_v3" if self.contact_coverage else "site_inventory_snapshot_v2" if self.resource_limits else "site_inventory_snapshot_v1",
            root_url=scope.root_url,
            canonical_host=scope.canonical_host,
            started_at=started_at,
            completed_at=self.clock(),
            discovery_limit=configured_limit,
            deep_analysis_limit=deep_analysis_limit,
            discovered_url_count=len(pages),
            structurally_checked_count=len(checked_pages),
            deep_analyzed_count=sum(page.deep_analyzed for page in selected_pages),
            pages=[InventoryPageRecordV2.model_validate(p.model_dump()) for p in pages] if self.resource_limits else pages,
            selected_pages=selected_pages,
            deep_attempts=deep_attempts,
            page_type_counts=[
                InventoryCount(label=label, count=count)
                for label in SITE_PAGE_TYPE_ORDER
                if (count := page_types.get(label, 0))
            ],
            source_counts=[
                InventoryCount(label=label, count=count)
                for label in DISCOVERY_SOURCE_ORDER
                if (count := sources.get(label, 0))
            ],
            limitations=unique_limitations,
        )

    async def _drain_candidates(
        self,
        *,
        scope: SiteScope,
        robots: RobotsPolicy,
        candidates: dict[str, _Candidate],
        queue: deque[str],
        records: dict[str, InventoryPageRecord],
        structural_responses: dict[str, SiteFetchResponse],
        add_candidate: Callable[..., bool],
    ) -> None:
        while queue:
            batch: list[_Candidate] = []
            while queue and len(batch) < (1 if robots.crawl_delay or (self.contact_coverage and self.contact_urls) else self.batch_size):
                url = queue.popleft()
                candidate = candidates.pop(url, None)
                if candidate is not None:
                    if self.contact_coverage and self._contact_structural_success and url in self.contact_urls[1:]:
                        continue
                    batch.append(candidate)
            if not batch:
                continue
            checked_batch = await asyncio.gather(
                *(self._check_candidate(candidate, scope=scope) for candidate in batch)
            )
            for checked in checked_batch:
                candidate = checked.candidate
                record = checked.record
                if self._exclude_system_page(candidate.url, record.final_url):
                    continue
                chosen_url = candidate.url
                if "seed" not in candidate.sources and record.canonical_url is not None:
                    if not self._exclude_system_page(record.canonical_url):
                        chosen_url = str(record.canonical_url)

                pending_alias = candidates.pop(chosen_url, None) if chosen_url != candidate.url else None
                sources = list(candidate.sources)
                depth = candidate.crawl_depth
                if pending_alias is not None:
                    for source in pending_alias.sources:
                        if source not in sources:
                            sources.append(source)
                    depth = min(depth, pending_alias.crawl_depth)

                if chosen_url in records:
                    existing = records[chosen_url]
                    merged_sources = list(existing.discovery_sources)
                    for source in sources:
                        if source not in merged_sources:
                            merged_sources.append(source)
                    records[chosen_url] = existing.model_copy(
                        update={
                            "discovery_sources": merged_sources,
                            "crawl_depth": min(existing.crawl_depth, depth),
                        }
                    )
                    continue

                if chosen_url != str(record.url):
                    record = type(record).model_validate(
                        {**record.model_dump(mode="json"), "url": chosen_url}
                    )
                if sources != record.discovery_sources or depth != record.crawl_depth:
                    record = record.model_copy(
                        update={"discovery_sources": sources, "crawl_depth": depth}
                    )
                records[chosen_url] = record
                if self.contact_coverage and candidate.url in self.contact_urls and record.page_type == "contact" and (record.status_code or 500) < 400 and checked.response and not checked.response.truncated:
                    self._contact_structural_success = True
                if checked.response is not None:
                    structural_responses[chosen_url] = checked.response

                if checked.structure is not None and "nofollow" not in checked.structure.meta_robots:
                    for link in checked.structure.internal_links:
                        add_candidate(
                            link,
                            "internal_link",
                            record.crawl_depth + 1,
                            base_url=str(record.final_url or record.url),
                        )

    async def _check_candidate(
        self,
        candidate: _Candidate,
        *,
        scope: SiteScope,
    ) -> _CheckedCandidate:
        try:
            response = candidate.prefetched or await self.fetcher.fetch(
                candidate.url,
                scope=scope,
                max_bytes=4_000_000 if self.contact_coverage and candidate.url in self.contact_urls else self.structural_max_bytes,
                accepted_media_types=_HTML_TYPES,
                **({"allow_prefix": True} if self.resource_limits and candidate.url not in self.contact_urls else {}),
            )
            text = response.decode()
            if response.truncated:
                from app.collectors.site_inventory_prefix import complete_tag_prefix
                text = complete_tag_prefix(text)
            structure = extract_html_structure(
                text,
                page_url=response.final_url,
                scope=scope,
            )
            if response.truncated:
                structure = HtmlStructure(None, None, None, (), (), structure.internal_links, "")
            classification = classify_page(
                url=candidate.url,
                root_url=scope.root_url,
                structure=structure,
                flat_service_subjects=self.customer_page_scope,
                service_scope=self._service_scope,
            )
            if self.contact_coverage and candidate.url in self.contact_urls and not response.truncated:
                from app.collectors.site_contact_coverage import confirmed_contact
                if confirmed_contact(structure):
                    from app.collectors.site_inventory_selection import ClassificationResult
                    classification = ClassificationResult("contact", ("verified_contact_role",))
                elif classification.page_type == "contact" and self._service_scope is None:
                    from app.collectors.site_inventory_selection import ClassificationResult
                    classification = ClassificationResult("other", ("contact_role_unconfirmed",))
            model = InventoryPageRecordV2 if self.resource_limits else InventoryPageRecord
            record = model(
                **({"structural_truncated": response.truncated} if self.resource_limits else {}),
                url=candidate.url,
                discovery_sources=candidate.sources,
                crawl_depth=candidate.crawl_depth,
                check_status="checked",
                status_code=response.status_code,
                final_url=response.final_url,
                content_type=response.content_type[:200] or "application/octet-stream",
                response_bytes=response.response_bytes,
                title=structure.title,
                h1=structure.h1,
                canonical_url=structure.canonical_url,
                meta_robots=list(structure.meta_robots),
                schema_types=list(structure.schema_types),
                internal_links=list(structure.internal_links),
                page_type=classification.page_type,
                classification_reasons=list(classification.reasons),
                error_code=None,
            )
            return _CheckedCandidate(candidate, record, structure, response)
        except (SiteFetchError, UrlSafetyError, UrlUnreachableError) as exc:
            record = InventoryPageRecord(
                url=candidate.url,
                discovery_sources=candidate.sources,
                crawl_depth=candidate.crawl_depth,
                check_status="failed",
                response_bytes=0,
                meta_robots=[],
                schema_types=[],
                internal_links=[],
                page_type="other",
                classification_reasons=["check_failed"],
                error_code=_error_code(exc),
            )
            return _CheckedCandidate(candidate, record, None, None)

    async def _collect_deep_pages(
        self,
        ranked_pages: list[RankedPage],
        *,
        scope: SiteScope,
        structural_responses: dict[str, SiteFetchResponse],
        limit: int,
        all_candidates_checked: bool,
    ) -> tuple[list[SelectedPageRecord], list[DeepPageAttempt], list[str]]:
        outcomes: list[
            tuple[int, RankedPage, DeepPageSnapshot | None, InventoryErrorCode | None]
        ] = []
        success_count = 0
        contact_succeeded = False
        for rank, ranked in enumerate(ranked_pages, start=1):
            if self.sampling_quality:
                from app.collectors.site_page_scope import is_admin_page
                if is_admin_page(ranked.page.url) or is_admin_page(ranked.page.final_url):
                    continue
            if success_count >= limit:
                break
            if self.contact_coverage and "contact_reserved" in ranked.reasons and contact_succeeded:
                continue
            try:
                snapshot = await self._deep_snapshot(
                    ranked,
                    scope=scope,
                    cached=structural_responses.get(str(ranked.page.url)),
                )
            except (SiteFetchError, UrlSafetyError, UrlUnreachableError) as exc:
                if isinstance(exc, SiteFetchError) and exc.code == "system_page_excluded":
                    continue
                outcomes.append((rank, ranked, None, _error_code(exc)))
            else:
                outcomes.append((rank, ranked, snapshot, None))
                success_count += 1
                contact_succeeded |= ranked.page.page_type == "contact"

        successful = [outcome for outcome in outcomes if outcome[2] is not None]
        failed = [outcome for outcome in outcomes if outcome[2] is None]
        failed_fill = failed[: max(0, limit - len(successful))]
        final_outcomes = sorted([*successful, *failed_fill], key=lambda item: item[0])
        final_urls = {str(outcome[1].page.url) for outcome in final_outcomes}

        selected = [
            SelectedPageRecord(
                url=ranked.page.url,
                page_type=ranked.page.page_type,
                crawl_depth=ranked.page.crawl_depth,
                selection_score=ranked.score,
                selection_reasons=list(ranked.reasons),
                deep_analyzed=snapshot is not None,
                deep_snapshot=snapshot,
            )
            for _, ranked, snapshot, _ in final_outcomes
        ]
        attempts = [
            DeepPageAttempt(
                url=ranked.page.url,
                rank=rank,
                succeeded=snapshot is not None,
                selected_final=str(ranked.page.url) in final_urls,
                error_code=error_code,
            )
            for rank, ranked, snapshot, error_code in outcomes
        ]
        limitations: list[str] = []
        if len(successful) < limit:
            limitations.append(FEWER_PAGES_THAN_TARGET if all_candidates_checked and not failed else "candidate_exhausted")
        if failed:
            limitations.append("deep_page_failures_present")
        return selected, attempts, limitations

    async def _deep_snapshot(
        self,
        ranked: RankedPage,
        *,
        scope: SiteScope,
        cached: SiteFetchResponse | None,
    ) -> DeepPageSnapshot:
        response = cached
        if (
            response is None
            or response.truncated
            or (response.response_bytes >= self.structural_max_bytes and not self.contact_coverage)
            or response.status_code >= 400
        ):
            response = await self.fetcher.fetch(
                str(ranked.page.url),
                scope=scope,
                max_bytes=4_000_000 if self.contact_coverage and ranked.page.page_type in {"home", "contact"} else self.deep_max_bytes,
                accepted_media_types=_HTML_TYPES,
            )
        if self._exclude_system_page(ranked.page.url, response.final_url):
            raise SiteFetchError("system_page_excluded", SYSTEM_PAGE_EXCLUSION)
        if response.status_code >= 400:
            raise SiteFetchError("http_error", "The deep page returned an HTTP error.")
        if self.contact_coverage:
            from app.collectors.site_page_scope import is_admin_page
            if canonicalize_inventory_url(response.final_url, scope=scope) is None or is_admin_page(response.final_url) or response.truncated:
                raise SiteFetchError("unsafe_target", "Contact evidence is outside the allowed page scope.")
        html = response.decode()
        structure = extract_html_structure(
            html,
            page_url=response.final_url,
            scope=scope,
            max_text_chars=2_000_000,
        )
        # A navigation menu can follow the structural prefix. Reuse the
        # already fetched homepage; do not enqueue new pages or re-fetch.
        if self._service_scope and ranked.page.page_type == "home":
            self._service_scope = replace(self._service_scope, navigation=frozenset(
                url.rstrip("/") for url in structure.navigation_links
            ))
        snapshot = DeepPageSnapshot(
            url=ranked.page.url,
            final_url=response.final_url,
            page_type=ranked.page.page_type,
            crawl_depth=ranked.page.crawl_depth,
            collected_at=self.clock(),
            status_code=response.status_code,
            content_type=response.content_type[:200] or "application/octet-stream",
            response_bytes=response.response_bytes,
            content_checksum=f"sha256:{hashlib.sha256(response.body).hexdigest()}",
            html=html,
            text=structure.visible_text,
            title=structure.title,
            h1=structure.h1,
        )

        if self.reuse_deep_structure and getattr(ranked.page, 'structural_truncated', False):
            from app.collectors.site_inventory_reuse import restored_record
            budget = 4_000_000 if self.contact_coverage and ranked.page.page_type in {'home', 'contact'} else self.deep_max_bytes
            refreshed = restored_record(ranked.page, response, structure, scope=scope, max_bytes=budget,
                                        flat_service_subjects=self.customer_page_scope, service_scope=self._service_scope)
            if refreshed is not ranked.page:
                self._restored_structures[str(ranked.page.url)] = refreshed
        return snapshot
