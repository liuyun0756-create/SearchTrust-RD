"""Title, H1, new-page and profile-link decisions over one frozen inventory."""

from __future__ import annotations

from dataclasses import dataclass
from urllib.parse import unquote, urlsplit

from app.collectors.site_inventory_models import InventoryPageRecord
from app.local_rank_grid.action_content import broad, display_url, mentions, other_city, safe_text, wording
from app.local_rank_grid.action_models import ActionFact, GridAction, Omission
from app.local_rank_grid.comparison_metrics import _eligible, _homepage
from app.local_rank_grid.comparison_profiles import source_of
from app.local_rank_grid.provenance import Source
from app.report_v22.evidence_bindings import host
from app.report_v22.sample_locality import canonical_url


_DISCOVERY_LIMITS = {"discovery_limit_reached", "sitemap_page_limit_reached", "sitemap_file_limit_reached"}


@dataclass(frozen=True)
class Page:
    record: InventoryPageRecord
    ref: Source

    @property
    def url(self):
        return display_url(self.record.final_url)

    @property
    def home(self):
        return self.record.page_type == "home" or bool(self.url and _homepage(urlsplit(self.url).path))

    def describes(self, query, name):
        path = unquote(urlsplit(self.url or str(self.record.url)).path)
        title = (self.record.title or "").removesuffix(name)
        return any(mentions(query, field) for field in (path, title, self.record.h1))


def _successful(page):
    return (page.check_status == "checked" and 200 <= (page.status_code or 0) < 300 and page.final_url
            and not getattr(page, "structural_truncated", False)
            and (page.content_type or "").split(";")[0].strip().casefold() in {"text/html", "application/xhtml+xml"})


def _service(line):
    selected = line.main_rival or line.closer_target
    return selected.service_page.customer if selected else None


def _found(page, observed):
    return bool(observed and observed.value and observed.value.status == "found"
                and page.ref == observed.source and page.url and not page.home
                and urlsplit(page.url).path == observed.value.path)


def _queries(lines):
    return [ref.at("/query") for line in lines for ref in line.selection_sources if ref.source == "grid"]


def _notes(title):
    return ["may be shortened in search results"] if len(title) > 60 else []


class SavedSite:
    def __init__(self, source, *, name, market, target_pages, confirmation):
        self.name, self.market = name, market
        self.confirmation = confirmation
        self.targets = {canonical_url(url) for url in target_pages if display_url(url)}
        self.inventory = source.payload if source else None
        self.pages = []
        self.home = None
        if self.inventory:
            ref = source_of(source)
            self.pages = [Page(p, ref.at(f"/pages/{i}", self.inventory.completed_at))
                          for i, p in enumerate(self.inventory.pages)
                          if host(p.url) == host(self.inventory.root_url)
                          and (not p.final_url or host(p.final_url) == host(self.inventory.root_url))]
            self.home = next((p for p in self.pages if _homepage(urlsplit(str(p.record.url)).path)
                              and p.url and _successful(p.record)
                              and _homepage(urlsplit(p.url).path)), None)

    def _confirmed(self, line, found):
        # An explicitly targeted but uninspected URL must not cause an edit to
        # another page, or a suggestion to create a duplicate.
        selected = {}
        for url in sorted(self.targets):
            page = next((p for p in self.pages if canonical_url(p.record.url) == url
                         or p.url and canonical_url(p.record.final_url) == url), None)
            if not broad(line.query) and (_homepage(urlsplit(url).path) or page and page.home):
                continue
            if (mentions(line.query, unquote(urlsplit(url).path))
                    or page and (page == found or page.describes(line.query, self.name))):
                selected[url] = page
        return selected

    def _target(self, line, found):
        if not broad(line.query):
            return found
        for page in (self.home, found):
            if page and any(mentions(line.query, field) for field in (page.record.title, page.record.h1)):
                return page
        return self.home

    def _complete(self, value):
        site = self.inventory
        return (value.checked_pages >= 5 and value.checked_pages == len(self.pages)
                and site.structurally_checked_count == site.discovered_url_count == len(self.pages)
                and site.discovered_url_count < site.discovery_limit
                and _DISCOVERY_LIMITS.isdisjoint(site.limitations)
                and all(_eligible(p.record) for p in self.pages))

    def edits(self, line):
        kinds = ("page_title", "page_h1", "new_service_page")
        ids = [line.business_line_id]

        def skip(kind, reason="not_checked"):
            return Omission(business_lines=ids, kind=kind, reason=reason)

        if not self.inventory or not display_url(self.inventory.root_url):
            return [skip(k) for k in kinds]
        observed = _service(line)
        found = next((p for p in self.pages if _found(p, observed)), None)
        confirmed = self._confirmed(line, found)
        target = next(iter(confirmed.values())) if len(confirmed) == 1 else self._target(line, found)
        sources = [self.confirmation, *_queries([line])]
        title, h1 = wording(line.query, self.market, self.name)
        new = skip(kinds[2], "not_applicable" if broad(line.query) else "no_gap")
        if not target:
            if not broad(line.query):
                if len(confirmed) == 1 or not observed or not observed.value:
                    new = skip(kinds[2])
                elif observed.value.status != "not_found_in_checked_pages":
                    new = skip(kinds[2], "no_gap")
                elif not self._complete(observed.value):
                    new = skip(kinds[2], "site_not_fully_checked")
                else:
                    total = observed.value.checked_pages
                    statement = f"No page for {line.query} was found among the {total} pages checked."
                    new = GridAction(
                        business_lines=ids, kind=kinds[2], where=f"{display_url(self.inventory.root_url)} → New service page",
                        current=statement,
                        change_to=(f"Title: {title}\nH1: {h1}\nRequest from {self.name}:\n"
                                   "1. A description of what the service includes.\n2. The areas served.\n"
                                   "3. Instructions on how to book.\n4. Any genuine photos of completed work."),
                        basis=[ActionFact(
                            fact=(f"All {total} discovered pages were checked successfully. No content was "
                                  "truncated and the discovery limit was not reached."),
                            sources=[observed.source, *sources], business_line_id=line.business_line_id)],
                        confirm_first=f"Confirm that {self.name} offers {line.query} and has no existing page to update.",
                        check_after="Open the published URL. Verify its title, H1, service details, service area and booking route.",
                        internal_notes=_notes(title))
            return [skip(kinds[0]), skip(kinds[1]), new]

        page = target.record
        if not (target.url and _eligible(page) and page.canonical_url
                and canonical_url(page.canonical_url) == canonical_url(page.final_url)
                and page.title is not None and page.h1 is not None):
            return [skip(kinds[0]), skip(kinds[1]), new]
        if other_city(page.title, self.market, self.name, line.query):
            return [skip(k, "other_location_page") for k in kinds[:2]] + [new]
        result = []
        for kind, field, proposed in ((kinds[0], "title", title), (kinds[1], "h1", h1)):
            value = getattr(page, field)
            label = "H1" if field == "h1" else "title"
            if mentions(line.query, value):
                result.append(skip(kind, "no_gap"))
            elif value == "not_checked" or not safe_text(value):
                result.append(skip(kind))
            else:
                result.append(GridAction(
                    kind=kind, business_lines=ids, where=f"{target.url} → {label}", current=value if value.strip() else "empty",
                    change_to=proposed, basis=[ActionFact(
                        fact=f'The saved {label} does not describe the confirmed service "{line.query}".',
                        sources=[target.ref.at("/" + field), *sources], business_line_id=line.business_line_id)],
                    confirm_first=f"Confirm with {self.name} that this is the target page for {line.query}.",
                    check_after=f"Open {target.url} and verify the published {label} against the approved wording.",
                    internal_notes=_notes(proposed) if field == "title" else [],
                ))
        return [*result, new]

    def profile_link(self, lines, link, source):
        scope = dict(business_lines=[line.business_line_id for line in lines], kind="profile_link")
        unknown = Omission(**scope, reason="not_checked")
        fine = Omission(**scope, reason="no_gap")
        current = display_url(link)
        if not self.home or not current or not source or host(current) != host(self.home.url):
            return unknown
        if _homepage(urlsplit(current).path):
            return fine
        # Use the response of the linked request, not a 404 from a different path.
        linked = next((p for p in self.pages if canonical_url(p.record.url) == canonical_url(link)), None)
        if not linked:
            return unknown
        status = linked.record.status_code
        note = ""
        if status in {404, 410}:
            reason = f"The saved response for {current} was HTTP {status}."
        elif not _successful(linked.record):
            return unknown
        else:
            matches = [line.query for line in lines if linked.describes(line.query, self.name)
                       or _found(linked, _service(line))]
            if linked.home or len(lines) != 2 or len(matches) != 1:
                return fine
            reason = f'The linked page describes only "{matches[0]}" of the two confirmed services.'
            note = "\nThis changes what visitors see when opening the website from the profile."
        return GridAction(
            **scope, where="Google Business Profile → Website", current=current,
            change_to=f"Set the website link to the homepage: {self.home.url}{note}",
            basis=[ActionFact(fact=reason, sources=[source, linked.ref, self.home.ref, self.confirmation, *_queries(lines)])],
            confirm_first=f"Confirm that the homepage is the right landing page for visitors to {self.name}.",
            check_after=f"Open the website link from the public profile and check that it loads {self.home.url}.",
        )
