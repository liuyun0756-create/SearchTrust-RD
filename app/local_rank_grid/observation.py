"""North-up geometry and first-page observation. No competitor selection or scoring."""

from __future__ import annotations

import math
import re
from datetime import datetime
from urllib.parse import urlsplit, urlunsplit

from pydantic import ConfigDict, TypeAdapter, ValidationError

from app.integrations.serpapi import serpapi_payload_error
from app.local_rank_grid.config import CONFIG, Country
from app.local_rank_grid.identity import Coordinates, google_ids, gps
from app.local_rank_grid.models import Failure, GridCenter, GridListing, GridPoint, GridPosition
from app.report_v22.public_gbp_models import HoursValue


_HOURS = TypeAdapter(HoursValue, config=ConfigDict(strict=True, str_strip_whitespace=True))


def positions(center: Coordinates) -> list[GridPosition]:
    step = math.degrees(CONFIG.spacing_km / CONFIG.earth_radius_km)
    mid = CONFIG.side // 2
    result = []
    for index, direction in enumerate(CONFIG.directions):
        row, col = divmod(index, CONFIG.side)
        lat = center.latitude + (mid - row) * step
        lon = center.longitude + (col - mid) * step / math.cos(math.radians(lat))
        result.append(GridPosition(row=row + 1, column=col + 1, direction=direction,
                                   latitude=round(lat, 7), longitude=round(lon, 7)))
    return result


def search_params(point: GridPosition, query: str, hl: str, gl: Country) -> dict[str, str]:
    return {
        "engine": CONFIG.engine, "type": CONFIG.search_type, "q": query, "hl": hl, "gl": gl,
        "ll": f"@{point.latitude:.7f},{point.longitude:.7f},{CONFIG.zoom}z",
    }


def distance_km(a: Coordinates, b: Coordinates) -> float:
    lat, other = math.radians(a.latitude), math.radians(b.latitude)
    dlon = math.radians(b.longitude - a.longitude)
    h = math.sin((lat - other) / 2) ** 2 + math.cos(lat) * math.cos(other) * math.sin(dlon / 2) ** 2
    return 2 * CONFIG.earth_radius_km * math.asin(min(1.0, math.sqrt(h)))


def _advertisement(entry: dict) -> bool:
    return (str(entry.get("type")).casefold() in {"ad", "ads", "advertisement", "sponsored", "sponsored listing"}
            or any(str(entry.get(field)).casefold() in {"true", "1", "ad", "sponsored"}
                   for field in ("ad", "ads", "is_ad", "sponsored", "is_sponsored")))


def _text(value, maximum: int = 300) -> str | None:
    if not isinstance(value, str):
        return None
    value = value.strip()
    if (not value or len(value) > maximum or re.search(r"[\x00\ud800-\udfff]|api[_-]?key\s*[:=]", value, re.I)):
        return None
    return value


def _website(value) -> str | None:
    try:
        parsed = urlsplit(_text(value, 2083) or "")
        if parsed.scheme in {"http", "https"} and parsed.hostname and not parsed.username:
            return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, "", ""))
    except ValueError:
        pass
    return None


def _categories(record: dict) -> list[str]:
    values = record.get("types")
    unique = {}
    if isinstance(values, list):
        for raw in values:
            if text := _text(raw, 240):
                unique.setdefault(text.casefold(), text)
                if len(unique) == 20:
                    break
    if not unique and (fallback := _text(record.get("type"), 240)):
        return [fallback]
    return list(unique.values())


def _hours(raw) -> HoursValue | None:
    if raw is None:
        return None
    try:
        value = _HOURS.validate_python(raw)
    except ValidationError:
        return None
    days = value if isinstance(value, list) else [value]
    return value if all(_text(t, 500) for day in days for t in day.values()) else None


def _listing(record: dict, rank: int, center: GridCenter, point: GridPosition) -> GridListing:
    name = _text(record.get("title") or record.get("name"))
    if not name:
        raise ValueError("unrecognizable local listing")
    location = gps(record)
    locality = "unknown"
    if location:
        locality = "remote" if distance_km(center, location) > CONFIG.remote_km else "local"
    rating, count = record.get("rating"), record.get("reviews")
    return GridListing(
        **google_ids(record).model_dump(), rank=rank, name=name, coordinates=location,
        category=_text(record.get("type")), categories=_categories(record),
        operating_hours=_hours(record.get("operating_hours")),
        address_state="shown" if _text(record.get("address"), 500) else "not_shown",
        rating=rating if type(rating) in (int, float) and 0 <= rating <= 5 else None,
        review_count=count if type(count) is int and 0 <= count < 10**12 else None,
        website=_website(record.get("website")), locality=locality,
        distance_to_point_km=round(distance_km(point, location), 4) if location else None,
    )


def failed(point: GridPosition, reason: Failure, attempts: int, queried_at: datetime | None,
           search_id: str | None = None) -> GridPoint:
    return GridPoint(**point.model_dump(), status="failed", reason=reason,
                     attempts=attempts, queried_at=queried_at, provider_search_id=search_id)


def observe(payload: dict, *, center: GridCenter, point: GridPosition,
            attempts: int, queried_at: datetime) -> GridPoint:
    meta = payload.get("search_metadata")
    search_id = _text(meta.get("id"), 128) if isinstance(meta, dict) else None
    rows = payload.get("local_results")
    info = payload.get("search_information")
    empty = isinstance(info, dict) and str(info.get("local_results_state")).casefold() == "fully empty"
    error = serpapi_payload_error(payload)
    if error and error.casefold() in {
        "google hasn't returned any results for this query.",
        "google maps hasn't returned any results for this query.",
    }:
        empty = True
        error = serpapi_payload_error({"search_metadata": meta})
    if empty and rows is None:
        rows = []
    if error or not isinstance(rows, list) or (empty and rows):
        return failed(point, "invalid_response", attempts, queried_at, search_id)
    listings = []
    for record in rows:
        if not isinstance(record, dict):
            return failed(point, "invalid_response", attempts, queried_at, search_id)
        if _advertisement(record):
            continue
        try:
            listings.append(_listing(record, len(listings) + 1, center, point))
        except ValueError:
            return failed(point, "invalid_response", attempts, queried_at, search_id)
        if len(listings) == CONFIG.top:
            break

    local = sum(entry.locality == "local" for entry in listings)
    remote = sum(entry.locality == "remote" for entry in listings)
    match = next((entry for entry in listings if center.customer.matches(entry)), None)
    ahead = listings[:match.rank - 1] if match else []
    local_rank = None
    if remote > CONFIG.max_remote or local < CONFIG.min_local:
        status = "insufficient_local"
        reason = "too_many_remote" if remote > CONFIG.max_remote else "too_few_local"
    elif match is None:
        status, reason = "not_in_top_20", "absent"
    else:
        status, reason = "ranked", "matched"
        # Unknown coordinates stay in sequence but never count towards either threshold.
        local_rank = match.rank - sum(entry.locality == "remote" for entry in ahead)
    return GridPoint(
        **point.model_dump(), queried_at=queried_at, provider_search_id=search_id, attempts=attempts,
        status=status, reason=reason, listings=listings, local_rank=local_rank, raw_rank=match.rank if match else None,
        local_count=local, remote_count=remote, missing_coordinates_count=len(listings) - local - remote,
        missing_coordinates_ahead=any(entry.locality == "unknown" for entry in ahead),
    )
