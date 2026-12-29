"""Compare one field at a time, keeping the original sample time on both sides."""

from __future__ import annotations

from collections import Counter
from datetime import timedelta
import re
from urllib.parse import unquote, urlsplit

from app.local_rank_grid.comparison_models import (
    CategoryPair, MissingCategory, Observation, Pair, ProfileLink, ReplySample, ReviewWindow, ServicePage,
)
from app.local_rank_grid.provenance import Source
from app.report_v22.opening_hours import DAYS, INTERVAL, clock_minutes, normalized


def observed(value, source: Source, *, missing="not_checked") -> Observation:
    return Observation(value=value, status="observed" if value is not None else missing, source=source)


def _skip(a, b):
    if any(item.status == "not_collected" for item in (a, b)):
        return "not_collected"
    if a.value is None or b.value is None:
        return "not_checked"
    if abs(a.source.collected_at - b.source.collected_at) > timedelta(hours=24):
        return "comparison_time_gap"
    return None


def compare(a, b, decide=None) -> Pair:
    result = _skip(a, b) or (decide(a.value, b.value) if decide else "observations_only")
    return Pair(customer=a, rival=b, result=result)


def numeric(a, b):
    return "rival_higher" if b > a else "rival_lower" if b < a else "equal"


def review_order(a: ReviewWindow, b: ReviewWindow) -> str:
    if not a.lower_bound and not b.lower_bound:
        return numeric(a.count, b.count)
    if not a.lower_bound and b.count > a.count:
        return "rival_higher"
    if not b.lower_bound and a.count > b.count:
        return "rival_lower"
    return "inconclusive"


def review_observations(sample, source: Source, *, customer: bool):
    """Only a verified full customer window can be exact. A provider page is not a census."""
    if customer:
        rows = sample.reviews if sample else []
        when = sample.sampled_at if sample else None
    else:
        rows = list({r.provider_review_id or r.review_record_id: r for r in sample or []}.values())
        when = min((row.collected_at for row in rows), default=None)
    if not rows or when is None:
        missing = observed(None, source, missing="not_collected")
        return missing, missing
    source = source.at("", when)
    dated = [r.iso_date for r in rows if r.iso_date is not None and r.iso_date <= when]
    count = sum(when - timedelta(days=90) <= date for date in dated)
    exact = customer and sample.exact_window
    window = ReviewWindow(count=count, lower_bound=not exact, display=str(count) if exact else f"at least {count}")
    replies = ReplySample(
        sample_size=len(rows),
        visible_replies=sum(r.reply_state == "visible" if customer else bool(r.owner_response_text) for r in rows),
        unknown=sum(r.reply_state == "unknown" for r in rows) if customer else 0,
    )
    return observed(window if dated else None, source), observed(replies, source)


def _signals(text, signals):
    words = re.sub(r"[\W_]+", " ", text.casefold())
    return sum(bool(re.search(r"\b" + re.escape(term) + r"\b", words)) for term in signals)


def categories(values):
    # Order in a search result conveys no special meaning.
    distinct = {}
    for text in values or []:
        distinct.setdefault(text.casefold(), text)
    return [distinct[key] for key in sorted(distinct)] or None


def compare_categories(a, b, signals) -> CategoryPair:
    result = _skip(a, b)
    missing = None
    if not result:
        ours = {v.casefold() for v in a.value}
        theirs = {v.casefold() for v in b.value}
        result = "equal" if ours == theirs else "different"
        missing = [MissingCategory(category=v, relevance="relevant" if _signals(v, signals) else "other")
                   for v in b.value if v.casefold() not in ours]
    return CategoryPair(customer=a, rival=b, result=result, rival_only=missing)


def _time(minutes):
    return f"{minutes // 60:02}:{minutes % 60:02}"


def _regular_hours(text):
    text = normalized(text).casefold()
    # Remove an advisory, never an actual holiday override or an unknown condition.
    text = re.sub(r"\s*\([^()]*\bmight affect these hours\)\s*$", "", text).strip()
    if text == "closed":
        return "closed"
    if re.fullmatch(r"(?:open\s*)?24\s*(?:hours?|/\s*7)", text):
        return "open_24_hours"
    periods = []
    for part in re.split(r"[,;]", text):
        match = INTERVAL.fullmatch(part.strip())
        if not match:
            return None
        try:
            start, end = clock_minutes(match[1]), clock_minutes(match[2])
        except ValueError:
            return None
        if start == end or start == 1440:
            return None
        periods.append((start, end or 1440))
    if periods == [(0, 1440)]:
        return "open_24_hours"
    return ", ".join(f"{_time(a)}-{_time(b)}" for a, b in sorted(set(periods)))


def daily_hours(hours: Observation) -> dict[str, Observation]:
    entries = hours.value if isinstance(hours.value, list) else [hours.value or {}]
    result = {}
    for day in DAYS:
        values = {_regular_hours(entry[day]) for entry in entries if day in entry}
        # Missing, contradictory, unsupported and special-day hours are all unknown.
        value = next(iter(values)) if len(values) == 1 else None
        result[day] = observed(value, hours.source)
    return result


def _homepage(path):
    return path.rstrip("/").casefold() in {"", "/index.html", "/index.htm", "/index.php"}


def profile_link(url) -> ProfileLink | None:
    if not url:
        return None
    path = urlsplit(str(url)).path or "/"
    return ProfileLink(page="homepage" if _homepage(path) else "inner_page", path=path)


def _eligible(page):
    return (page.check_status == "checked" and 200 <= (page.status_code or 0) < 300
            and page.final_url and not getattr(page, "structural_truncated", False)
            and (page.content_type or "").split(";")[0].strip().casefold() in {"text/html", "application/xhtml+xml"}
            and not any(re.search(r"\b(?:noindex|none)\b", text, re.I) for text in page.meta_robots))


def _title_parts(title):
    # A repeated site-wide title suffix is not evidence about the individual page.
    return re.split(r"\s*\|\s*|\s+[-–—]\s+", title or "", maxsplit=1)


def service_page(inventory, source: Source, signals) -> Observation:
    if inventory is None:
        return observed(None, source, missing="not_collected")
    eligible = [(i, page) for i, page in enumerate(inventory.pages) if _eligible(page)]
    checked = len(eligible)
    suffixes = Counter(parts[1].casefold() for _, page in eligible if len(parts := _title_parts(page.title)) == 2)
    matches = []
    source = source.at("/pages", inventory.completed_at)
    for i, page in eligible:
        url = str(page.final_url)
        path = urlsplit(url).path or "/"
        if page.page_type == "home" or _homepage(path):
            continue
        parts = _title_parts(page.title)
        title = parts[0] if len(parts) == 2 and suffixes[parts[1].casefold()] > 1 else page.title or ""
        # A category archive can inherit the classifier's service type from its slug.
        if re.search(r"/(?:category|tag)/", path, re.I) and re.search(r"\barchives?\b", title, re.I):
            continue
        score = sum(_signals(field, signals) for field in (unquote(path), title, page.h1 or ""))
        if score:
            service = page.page_type in {"service_detail", "service_index"}
            matches.append((not service, -score, url, str(page.url), i, path))
    if not matches:
        return observed(ServicePage(status="not_found_in_checked_pages", checked_pages=checked), source)
    *_, index, path = min(matches)
    page = inventory.pages[index]
    return observed(ServicePage(status="found", checked_pages=checked, path=path,
                                title=page.title, h1=page.h1), source.at(f"/{index}"))
