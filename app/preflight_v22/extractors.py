"""Pure public-page signal extraction for v2.2 preflight."""

from __future__ import annotations

import html as html_module
import json
import re
from dataclasses import dataclass
from html.parser import HTMLParser
from typing import Any, Literal
from urllib.parse import parse_qs, urlsplit

from app.preflight_v22.contact_phone import contact_phones
from app.preflight_v22.urls import validate_gbp_url
from app.report_common.google_business import extract_data_id, extract_google_place_id

Confidence = Literal["low", "medium", "high"]


@dataclass(frozen=True)
class TextSignal:
    value: str
    source: str
    confidence: Confidence


@dataclass(frozen=True)
class MarketSignal:
    display_name: str
    country_code: str
    region: str | None
    city: str | None
    postal_code: str | None
    source: str
    confidence: Confidence


@dataclass(frozen=True)
class SiteSignals:
    names: tuple[TextSignal, ...]
    phones: tuple[TextSignal, ...]
    services: tuple[TextSignal, ...]
    markets: tuple[MarketSignal, ...]
    operating_models: tuple[TextSignal, ...]
    gbp_url: str | None


def primary_phones(signals: SiteSignals) -> tuple[TextSignal, ...]:
    """A primary CTA wins. Within other tiers keep genuine alternate business lines."""
    if not signals.phones:
        return ()
    first = signals.phones[0]
    if first.source == "primary_phone":
        return (first,)
    return tuple(s for s in signals.phones if s.source == first.source)


_COUNTRY_CODES = {
    "us": "US",
    "usa": "US",
    "united states": "US",
    "united states of america": "US",
    "ca": "CA",
    "canada": "CA",
    "gb": "GB",
    "uk": "GB",
    "united kingdom": "GB",
    "au": "AU",
    "australia": "AU",
}
_GENERIC_SERVICES = {
    "home",
    "services",
    "professional service",
    "local business",
    "organization",
}


def _visible_identity_signals(document: str) -> tuple[list[TextSignal], list[TextSignal]]:
    names: list[TextSignal] = []
    phones: list[TextSignal] = []
    meta_patterns = (
        r'<meta[^>]+property=["\']og:site_name["\'][^>]+content=["\']([^"\']+)',
        r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+property=["\']og:site_name["\']',
    )
    for pattern in meta_patterns:
        match = re.search(pattern, document, re.IGNORECASE)
        if match:
            value = html_module.unescape(match.group(1)).strip()
            is_domain = bool(re.fullmatch(
                r"(?:www\.)?(?:[a-z0-9-]+\.)+[a-z]{2,}",
                value.casefold(),
            ))
            if 1 <= len(value) <= 240:
                names.append(TextSignal(
                    value,
                    "og_site_name",
                    "low" if is_domain else "medium",
                ))
            break
    for priority, value in contact_phones(document):
        source = "primary_phone" if priority <= 1 else "visible_phone"
        phones.append(TextSignal(value, source, "medium"))
    return names, phones


def _maps_priority(url: str) -> int | None:
    """Prefer direct identifiers over short links, regardless of document order."""
    try:
        parsed = urlsplit(validate_gbp_url(url))
    except ValueError:
        return None
    if parsed.scheme != "https":
        return None
    host, path = parsed.hostname, parsed.path
    if host in {"google.com", "www.google.com", "google.ca", "www.google.ca", "maps.google.com"}:
        if host != "maps.google.com" and path != "/maps" and not path.startswith("/maps/"):
            return None
        if extract_data_id(url):
            return 0
        cids = parse_qs(parsed.query).get("cid", [])
        if len(cids) == 1 and cids[0].isascii() and cids[0].isdigit():
            return 0
        if extract_google_place_id(url):
            return 1
    if host == "search.google.com" and path == "/local/reviews" and extract_google_place_id(url):
        return 2
    return {"maps.app.goo.gl": 3, "goo.gl": 4, "share.google": 5}.get(host)


class _MapsLinks(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.links: dict[str, int] = {}
        self.in_json_ld = False

    def collect(self, url: str) -> None:
        url = url.strip()
        if not url.lower().startswith("https://") or url in self.links:
            return
        priority = _maps_priority(url)
        if priority is not None:
            self.links[url] = priority

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        # HTMLParser decodes character references *after* finding the attribute
        # boundary. Do not unescape the document or unquote URL components here.
        if tag == "script":
            mime = dict(attrs).get("type") or ""
            self.in_json_ld = mime.partition(";")[0].strip().lower() == "application/ld+json"
        for key, value in attrs:
            if key in {"href", "src"} and value:
                self.collect(value)

    def handle_endtag(self, tag: str) -> None:
        if tag == "script":
            self.in_json_ld = False

    def handle_data(self, data: str) -> None:
        if not self.in_json_ld:
            return
        # Script text is raw, unlike HTML attributes. Decode entities in the
        # URL after parsing JSON; never search arbitrary executable JavaScript.
        try:
            records = _records(json.loads(data))
        except (ValueError, RecursionError):
            return
        for record in records:
            for field in ("hasMap", "sameAs"):
                value = record.get(field)
                for link in value if isinstance(value, list) else [value]:
                    if isinstance(link, dict):
                        link = link.get("@id") or link.get("url")
                    if isinstance(link, str):
                        self.collect(html_module.unescape(link))


def _maps_url(document: str) -> str | None:
    parser = _MapsLinks()
    try:
        parser.feed(document or "")
        parser.close()
    except (AssertionError, ValueError):
        # Malformed markup must not turn a partial parse into branch evidence.
        return None
    return min(parser.links, key=parser.links.__getitem__, default=None)


def _records(value: Any) -> list[dict[str, Any]]:
    if isinstance(value, list):
        return [record for item in value for record in _records(item)]
    if not isinstance(value, dict):
        return []
    records = [value]
    graph = value.get("@graph")
    if isinstance(graph, list):
        records.extend(record for item in graph for record in _records(item))
    return records


def _json_ld_records(html: str) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    for raw in re.findall(
        r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>(.*?)</script>',
        html,
        flags=re.IGNORECASE | re.DOTALL,
    ):
        try:
            records.extend(_records(json.loads(html_module.unescape(raw).strip())))
        except (json.JSONDecodeError, TypeError):
            continue
    return records


def _dedupe_text(signals: list[TextSignal]) -> tuple[TextSignal, ...]:
    result: list[TextSignal] = []
    seen: set[str] = set()
    for signal in signals:
        key = re.sub(r"\s+", " ", signal.value).strip().casefold()
        if key and key not in seen:
            seen.add(key)
            result.append(TextSignal(re.sub(r"\s+", " ", signal.value).strip(), signal.source, signal.confidence))
    return tuple(result)


def _country_code(value: Any) -> str | None:
    text = str(value or "").strip().casefold()
    if len(text) == 2 and text.isalpha():
        return text.upper()
    return _COUNTRY_CODES.get(text)


def _service_values(record: dict[str, Any]) -> list[str]:
    values: list[str] = []
    for key in ("serviceType", "category"):
        raw = record.get(key)
        items = raw if isinstance(raw, list) else [raw]
        values.extend(str(item).strip() for item in items if str(item or "").strip())
    offers = record.get("makesOffer") or record.get("hasOfferCatalog")
    for offer in _records(offers):
        item = offer.get("itemOffered") if isinstance(offer.get("itemOffered"), dict) else offer
        for key in ("serviceType", "name"):
            value = str(item.get(key) or "").strip()
            if value:
                values.append(value)
    return values


def extract_site_signals(html: str) -> SiteSignals:
    """Extract provenance-bearing candidates without filling missing facts."""

    names: list[TextSignal] = []
    phones: list[TextSignal] = []
    services: list[TextSignal] = []
    markets: list[MarketSignal] = []
    has_address = False
    has_service_area = False

    records = _json_ld_records(html)
    for record in records:
        record_types = record.get("@type")
        types = record_types if isinstance(record_types, list) else [record_types]
        normalized_types = {str(value).strip().casefold() for value in types if str(value or "").strip()}
        is_business = bool(
            normalized_types.intersection({"localbusiness", "organization", "plumber", "professionalservice"})
            or any(value.endswith("business") for value in normalized_types)
        )
        if is_business:
            name = str(record.get("name") or "").strip()
            raw_phone = record.get("telephone")
            raw_phones = raw_phone if isinstance(raw_phone, list) else [raw_phone]
            if 1 <= len(name) <= 240:
                names.append(TextSignal(name, "json_ld", "high"))
            for item in raw_phones:
                phone = item.strip() if isinstance(item, str) else ""
                if phone:
                    phones.append(TextSignal(phone, "json_ld", "high"))

        address = record.get("address")
        if isinstance(address, dict):
            city = str(address.get("addressLocality") or "").strip() or None
            region = str(address.get("addressRegion") or "").strip() or None
            postal = str(address.get("postalCode") or "").strip() or None
            country = _country_code(address.get("addressCountry"))
            street = str(address.get("streetAddress") or "").strip()
            has_address = has_address or bool(street)
            fields_fit = (
                (city is None or len(city) <= 120)
                and (region is None or len(region) <= 120)
                and (postal is None or len(postal) <= 32)
            )
            if country and (city or region or postal) and fields_fit:
                display = ", ".join(value for value in (city, region, country) if value)
                if len(display) <= 200:
                    markets.append(MarketSignal(display, country, region, city, postal, "json_ld", "high"))

        area_served = record.get("areaServed") or record.get("serviceArea")
        if area_served:
            has_service_area = True

        for value in _service_values(record):
            if value.casefold() not in _GENERIC_SERVICES and len(value) <= 200:
                services.append(TextSignal(value, "json_ld", "high"))

    visible_names, visible_phones = _visible_identity_signals(html)
    names.extend(visible_names)
    # Header/footer contacts outrank structured data. Preserve a structured
    # spelling of the same number and keep alternates for diagnostics.
    primary = [p for p in visible_phones if p.source == "primary_phone"]
    if primary:
        # Multi-location menus may list a different city first. Prefer a
        # number independently present in both the menu and business JSON-LD.
        visible = {re.sub(r"\D", "", p.value)[-10:] for p in primary}
        same = next((p for p in phones if re.sub(r"\D", "", p.value)[-10:] in visible), None)
        if same:
            primary.insert(0, TextSignal(same.value, "primary_phone", "high"))
    phones = primary + phones + [p for p in visible_phones if p.source != "primary_phone"]
    if not names and (title := re.search(r"<title\b[^>]*>([^<]+)</title>", html, re.I)):
        text = " ".join(html_module.unescape(title[1]).split())
        if 1 <= len(text) <= 240 and re.search(r"[|·]|\s[-–—]\s", text):
            names.append(TextSignal(text, "page_title", "low"))

    operating_models: list[TextSignal] = []
    if has_address and has_service_area:
        operating_models.append(TextSignal("hybrid", "json_ld", "high"))
    elif has_address:
        operating_models.append(TextSignal("storefront", "json_ld", "high"))
    elif has_service_area:
        operating_models.append(TextSignal("service_area", "json_ld", "high"))

    return SiteSignals(
        names=_dedupe_text(names),
        phones=_dedupe_text(phones),
        services=_dedupe_text(services),
        markets=tuple(dict.fromkeys(markets)),
        operating_models=_dedupe_text(operating_models),
        gbp_url=_maps_url(html),
    )
