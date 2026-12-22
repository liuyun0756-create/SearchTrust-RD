"""Structure-only regression from Burton-pages.csv + matching saved H1/schema."""
import json
from pathlib import Path

import pytest

from app.collectors.site_inventory_html import HtmlStructure, extract_html_structure
from app.collectors.site_inventory_selection import ServiceScope, classify_page
from app.collectors.site_inventory_urls import SiteScope


ROOT = "https://example.com/"


def test_thirteen_saved_pages_do_not_inherit_the_wordpress_article_type():
    data = json.loads((Path(__file__).parent / "fixtures" / "burton-structure.json").read_text())
    root = data[0]["url"]
    scope = ServiceScope(frozenset(row["url"].rstrip("/") for row in data if row["nav"]),
                         "HVAC contractor", "Omaha, NE")
    found = {}
    for row in data:
        structure = HtmlStructure(row["title"], row["h1"], None, (), tuple(row["schema"]), (), "")
        path = row["url"].removeprefix(root)
        if path:
            assert "Article" in structure.schema_types
        found[path] = classify_page(url=row["url"], root_url=root, structure=structure,
                                    service_scope=scope).page_type
    assert len(found) == 13
    assert found[""] == "home" and found["contact"] == "contact" and found["about"] == "about"
    for path in ("hvac", "plumbing", "electrical", "hvac/heating", "hvac/cooling",
                 "hvac/air-quality", "hvac/geothermal", "electrical/generators"):
        assert found[path] == "service_detail"
    assert "blog_post" not in found.values()


@pytest.mark.parametrize("path,h1,expected", [
    ("custom", "Welcome", "service_detail"),
    ("article", "Welcome", "other"),
    ("plumbing", "Welcome", "service_detail"),
    ("repair", "Furnace repair", "service_detail"),
    ("omaha-ac-repair", "Welcome", "service_detail"),
    ("local", "Omaha, NE Electrician", "service_detail"),
    ("blog/plumbing", "Plumbing", "blog_post"),
    ("news/update", "Electrical", "blog_post"),
    ("2026/03/01/plumbing", "Plumbing", "blog_post"),
    ("2026-12-01-offers", "Offers", "blog_post"),
    ("contact", "Plumbing", "contact"),
    ("about", "Electrical", "about"),
    ("careers", "Plumbing jobs", "other"),
])
def test_article_alone_is_not_a_blog_and_body_links_are_not_navigation(path, h1, expected):
    structure = extract_html_structure(
        '<nav><a href="/custom/#menu">Help</a><a href="/contact">Book</a></nav>'
        '<main><a href="/article">Story</a></main>',
        page_url=ROOT, scope=SiteScope.from_root(ROOT),
    )
    assert set(structure.navigation_links) == {ROOT + "custom", ROOT + "contact"}
    scope = ServiceScope(frozenset(structure.navigation_links), "Plumber", "Omaha, NE")
    item = HtmlStructure(None, h1, None, (), ("Article",), (), "")
    assert classify_page(url=ROOT + path, root_url=ROOT, structure=item, service_scope=scope).page_type == expected


@pytest.mark.anyio
@pytest.mark.parametrize("anyio_backend", ["asyncio"])
async def test_full_homepage_menu_and_restored_h1_survive_prefix_reuse(anyio_backend):
    from app.collectors.site_inventory import SiteInventoryCollector
    from app.collectors.site_inventory_fetcher import SiteFetchResponse

    class Offline:
        async def fetch(self, url, **kwargs):
            if url.endswith(("robots.txt", "sitemap.xml")):
                return SiteFetchResponse(url, url, 404, "text/plain", b"missing")
            contents = {
                ROOT: '<a href="/offers">More</a><a href="/local">More</a>' + " " * 256_000 +
                      '<nav><a href="/offers">Our work</a></nav>',
                ROOT + "offers": '<h1>Our work</h1>',
                ROOT + "local": " " * 256_000 + '<h1>Furnace repair</h1>',
            }
            body = (contents[url] + '<script type="application/ld+json">{"@type":"Article"}</script>').encode()
            limit = kwargs["max_bytes"]
            return SiteFetchResponse(url, url, 200, "text/html", body[:limit], len(body) > limit)

        def apply_crawl_delay(self, seconds):
            pass

    collector = SiteInventoryCollector(
        fetcher=Offline(), firecrawl=None, structural_max_bytes=256000, sitemap_max_bytes=100000,
        sitemap_decompressed_max_bytes=500000, sitemap_max_files=5, sitemap_max_depth=2, batch_size=1,
        resource_limits=True, reuse_deep_structure=True, customer_page_scope=True,
    )
    result = await collector.collect(site_url=ROOT, discovery_limit=10, deep_analysis_limit=10)
    assert {str(p.url): p.page_type for p in result.pages} == {
        ROOT: "home", ROOT + "offers": "service_detail", ROOT + "local": "service_detail",
    }
    assert all(p.deep_snapshot and p.deep_snapshot.page_type == p.page_type for p in result.selected_pages)
