"""Service wording and safe, saved URL forms; no lookups or location inference."""

import re
import unicodedata
from urllib.parse import unquote, urlsplit, urlunsplit

from app.report_v22.sample_locality import words
from app.report_v22.site_gbp_comparators import _US_REGIONS


_PROVINCES = {
    "alberta": "ab", "british columbia": "bc", "manitoba": "mb", "new brunswick": "nb",
    "newfoundland and labrador": "nl", "northwest territories": "nt", "nova scotia": "ns",
    "nunavut": "nu", "ontario": "on", "prince edward island": "pe", "quebec": "qc",
    "québec": "qc", "saskatchewan": "sk", "yukon": "yt",
}
_BROAD = {"plumber", "plumber company", "plumber contractor", "hvac", "hvac company", "hvac contractor"}
_UNSAFE = re.compile(
    r"\byou\b|\b(?:cid|data_cid|place_id|data_id|query_place_id)\b|\b(?:api_key|access_token)\s*[=:]"
    r"|\b\d{16,20}\b"
    r"|0x[a-f0-9]+:0x[a-f0-9]+|!(?:1s|3d|4d)[\w.-]+|[-+]?\d{1,3}\.\d+\s*,\s*[-+]?\d{1,3}\.\d+"
    r"|\b(?:guaranteed rankings?|expected rank|projected revenue)\b", re.I,
)


def safe_text(value):
    # Decode for inspection only. Never format a saved string as a template.
    if isinstance(value, dict):
        return all(safe_text(v) for v in value.values())
    if isinstance(value, list):
        return all(safe_text(v) for v in value)
    return not _UNSAFE.search(unquote(unquote(str(value))))


def display_url(value):
    if not value:
        return None
    try:
        p = urlsplit(str(value))
        if not p.hostname or p.username or p.password or p.scheme not in {"https", "http"}:
            return None
        text = urlunsplit((p.scheme, p.netloc, p.path or "/", "", ""))
        return text if safe_text(text) else None
    except ValueError:
        return None


def _singular(word):
    if word.endswith("ies"):
        return word[:-3] + "y"
    if word.endswith("s") and not word.endswith(("ss", "us")):
        return word[:-1]
    return word


def tokens(value):
    parts = [_singular(w) for w in words(value).split()]
    return ["plumber" if w == "plumbing" else w for w in parts]


def broad(query):
    return " ".join(tokens(query)) in _BROAD


def mentions(query, text):
    needle = tokens(query)
    if not needle or not text:
        return False
    have = set(tokens(text))
    if broad(query):
        return needle[0] in have
    wanted = set(needle) - {"in", "for", "near", "me"}
    if "repair" in have & wanted and {"furnace", "heating"} & have:
        have.update(("furnace", "heating"))
    return bool(wanted) and wanted <= have


def region_code(market):
    if not market.region:
        return None
    region = words(market.region)
    table = _PROVINCES if market.country_code == "CA" else _US_REGIONS
    code = table.get(region, region)
    return code.upper() if code in table.values() else None


def wording(query, market, name):
    service = re.sub(r"\b(?:hvac|ac)\b", lambda m: m[0].upper(), query.title(), flags=re.I)
    code = region_code(market)
    heading = f"{service} in {market.city}, {code}" if market.city and code else service
    return f"{heading} | {name}", heading


def other_city(title, market, name, query):
    """Protect explicit location titles, not every title missing the target city."""
    text = unicodedata.normalize("NFKC", title)
    if name:
        text = re.sub(re.escape(name), "", text, flags=re.I)
    city = words(market.city or "")
    for part in re.split(r"\s*[|·•]\s*|\s+[-–—]\s+", text):
        part = part.strip()
        if not part:
            continue
        place = re.search(r"\b(?:in|serving|near)\s+([^,;:!?]+)", part, re.I)
        state = re.search(r",\s*([a-z]{2})\b", part, re.I)
        if state or place:
            before = words(part.split(",")[0])
            local = [city, (city + " " + (region_code(market) or "").lower()).strip(),
                     (city + " " + words(market.region or "")).strip()]
            if city and any(before == loc or before.endswith(" " + loc) or before.startswith(loc + " ")
                            for loc in local):
                if state and region_code(market) and state[1].upper() != region_code(market):
                    return True
                continue
            if state and state[1].lower() in {*_US_REGIONS.values(), *_PROVINCES.values()}:
                return True
            if place and not mentions(query, place[1]) and re.fullmatch(
                    r"[A-ZÀ-Þ][\w'’.-]*(?:\s+[A-ZÀ-Þ][\w'’.-]*){0,3}", place[1].strip()):
                return True
    return False
