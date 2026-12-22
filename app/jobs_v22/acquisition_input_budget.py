"""A bounded, new preparation view; persisted collection checkpoints stay intact."""
from dataclasses import replace

from app.collectors.site_inventory_models import SiteInventorySnapshotV2, SiteInventorySnapshotV3
from app.jobs_v22.digest import canonical_json_bytes, verified_canonical_json_bytes
from app.jobs_v22.errors import DeterministicJobError


RESOURCE_LIMIT = "resource_limit"
SIZE_LIMIT_NOTE = "Some page content was not checked because the saved analysis input has a size limit."


# Leave headroom for the duplicate canonical strings in the freeze RPC.
# This is a target for optional HTML, not a new rejection limit.
INDUSTRY_CANONICAL_TARGET = 15_000_000


def bound_customer_html(collected, *, max_html_bytes, required_urls=(), trim_optional_bytes=0, hard_excess=0):
    """Budget a derived snapshot, reserving homepage and selected service pages.

    Bound oversized inputs or reserve freeze headroom for the industry report.
    Retain structural observations and the real fetch-attempt history. Only the
    deep content admitted for analysis changes, with an explicit unknown marker.
    The caller rebuilds all source bindings/checksums before freezing anything.
    """
    site = collected.site_inventory
    if not isinstance(site, (SiteInventorySnapshotV2, SiteInventorySnapshotV3)):
        return collected
    selected = [page for page in site.selected_pages if page.deep_snapshot is not None]
    explicit = {str(url).rstrip("/") for url in required_urls}

    def priority(page):
        if str(page.url).rstrip("/") in explicit or str(page.url) == str(site.root_url) or page.page_type == "home":
            return 0
        if page.page_type in {"service_index", "service_detail"}:
            return 1
        return 2 if page.page_type == "contact" else 3

    # The 15 MB industry target controls optional content. The HTML and
    # generation ceilings are hard limits, including for newly identified services.
    sizes = {str(page.url): len(page.deep_snapshot.html.encode("utf-8")) for page in selected}
    optional_limit = sum(sizes.values()) - trim_optional_bytes
    used = 0
    omitted = set()
    ranked = sorted(selected, key=lambda p: (priority(p), -p.selection_score, str(p.url)))
    for page in ranked:
        url = str(page.url)
        limit = min(max_html_bytes, optional_limit) if priority(page) >= 2 else max_html_bytes
        if used + sizes[url] > limit:
            if priority(page) == 0:
                raise DeterministicJobError("V22_CAPABILITY_FREEZE_TOO_LARGE",
                    "The required pages exceed the safe preparation budget. Review the collection scope.")
            omitted.add(url)
        else:
            used += sizes[url]

    if hard_excess > 0:
        # Removing a deep snapshot also adds a limitation and per-page reason.
        # Reserve their encoded size, rather than estimating from unescaped HTML.
        remaining = hard_excess + len(SIZE_LIMIT_NOTE) + 4
        by_eviction = sorted(reversed(ranked), key=lambda p: str(p.url) not in omitted)
        for page in by_eviction:
            if remaining <= 0:
                break
            if priority(page) == 0:
                raise DeterministicJobError("V22_CAPABILITY_FREEZE_TOO_LARGE",
                    "The required pages exceed the safe preparation budget. Review the collection scope.")
            omitted.add(str(page.url))
            remaining -= len(verified_canonical_json_bytes(page.deep_snapshot.model_dump(mode="json"))) - len(RESOURCE_LIMIT) - 8
    if not omitted:
        return collected
    pages = [page.model_copy(update={
        "deep_analyzed": False, "deep_snapshot": None,
        "selection_reasons": [r for r in page.selection_reasons if r != RESOURCE_LIMIT][:19] + [RESOURCE_LIMIT],
    }) if str(page.url) in omitted else page for page in site.selected_pages]
    limited = site.model_copy(update={
        "selected_pages": pages,
        "deep_analyzed_count": sum(page.deep_analyzed for page in pages),
        "limitations": list(dict.fromkeys([*site.limitations, SIZE_LIMIT_NOTE])),
    })
    # Revalidate derived counts and existing model bounds. Never mutate the raw
    # snapshot, write its checkpoint, retimestamp evidence, or truncate HTML.
    type(site).model_validate_json(canonical_json_bytes(limited))
    # Validation may normalize whitespace. Return the derived copy containing
    # the original, already-validated retained evidence, never normalized HTML.
    return replace(collected, site_inventory=limited)
