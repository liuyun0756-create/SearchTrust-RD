"""Bind provider-only profile coordinates to the subsequently confirmed Google entity."""

from __future__ import annotations

import logging
import re
from urllib.parse import parse_qs, unquote, urlsplit

from pydantic import Field

from app.competitors_v22.normalization import normalize_domain
from app.jobs_v22.digest import request_digest
from app.preflight_v22.urls import validate_gbp_url
from app.report_common.google_business import data_cid
from app.report_v22.models import BusinessIdentity, StrictModel


logger = logging.getLogger(__name__)


class Coordinates(StrictModel):
    latitude: float = Field(ge=-90, le=90)
    longitude: float = Field(ge=-180, le=180)


def gps(record: dict) -> Coordinates | None:
    point = record.get("gps_coordinates")
    if not isinstance(point, dict):
        return None
    lat, lon = point.get("latitude"), point.get("longitude")
    if (type(lat) in (int, float) and -90 <= lat <= 90
            and type(lon) in (int, float) and -180 <= lon <= 180):
        return Coordinates(latitude=lat, longitude=lon)
    return None


class GoogleIds(StrictModel):
    data_id: str | None = None
    place_id: str | None = None
    cid: str | None = None
    conflicting_ids: bool = False

    def tokens(self) -> list[str]:
        return [f"{key}:{value}" for key in ("cid", "place_id", "data_id")
                if (value := getattr(self, key))]

    def matches(self, other: GoogleIds) -> bool:
        if self.conflicting_ids or other.conflicting_ids:
            return False
        pairs = [(a, b) for key in ("data_id", "place_id", "cid")
                 if (a := getattr(self, key)) and (b := getattr(other, key))]
        return bool(pairs) and all(a == b for a, b in pairs)


def google_ids(record: dict) -> GoogleIds:
    data = str(record.get("data_id") or "").strip().lower()
    data = data if re.fullmatch(r"0x[0-9a-f]{1,16}:0x[0-9a-f]{1,16}", data) else None
    if data and data_cid(data) == "0":
        data = None
    place = str(record.get("place_id") or "").strip()
    cids = [record.get("data_cid"), record.get("cid"), data_cid(data)]
    if place.isascii() and place.isdigit():
        cids.append(place)
        place = ""
    valid = [str(cid).strip() for cid in cids if re.fullmatch(r"[1-9][0-9]{0,19}", str(cid).strip())]
    return GoogleIds(
        data_id=data,
        place_id=place if re.fullmatch(r"[A-Za-z0-9_-]{8,256}", place) else None,
        cid=valid[0] if valid else None,
        conflicting_ids=len(set(valid)) > 1,
    )


def grid_rival_ids(grid, cid: str) -> GoogleIds:
    """A selected CID can use a place-only observation only via a unique saved crosswalk."""
    rows = [row for line in grid.businesses for point in line.points for row in point.listings
            if point.status != "failed" and not row.conflicting_ids]
    aliases = {}
    for key in ("data_id", "place_id"):
        values = {value for row in rows if row.cid == cid and (value := getattr(row, key))}
        if len(values) == 1:
            value = values.pop()
            if not any(row.cid and row.cid != cid and getattr(row, key) == value for row in rows):
                aliases[key] = value
    return GoogleIds(cid=cid, **aliases)


def confirmed_ids(url) -> GoogleIds:
    if not url:
        return GoogleIds()
    try:
        url = validate_gbp_url(str(url))
        query = parse_qs(urlsplit(url).query)
    except ValueError:
        return GoogleIds()
    places = {v for key in ("destination_place_id", "query_place_id", "place_id", "placeid")
              for v in query.get(key, [])}
    cids = set(query.get("cid", []))
    data_ids = set(re.findall(r"0x[0-9a-f]+:0x[0-9a-f]+", unquote(url).lower()))
    if len(places) > 1 or len(cids) > 1 or len(data_ids) > 1:
        return GoogleIds(conflicting_ids=True)
    return google_ids({"data_id": next(iter(data_ids), None), "place_id": next(iter(places), None),
                       "cid": next(iter(cids), None)})


def grid_skip_reason(request) -> str | None:
    ids = confirmed_ids(request.business_identity.public_gbp_url)
    if ids.conflicting_ids or not ids.tokens():
        return "missing_customer_id"
    if request.target_market.country_code not in {"US", "CA"}:
        return "unsupported_country"
    return None


class ProviderProfile(StrictModel):
    ids: GoogleIds
    coordinates: Coordinates | None

    @classmethod
    def from_result(cls, result: dict) -> ProviderProfile:
        return cls(ids=google_ids(result), coordinates=gps(result))

    def bound_to(self, confirmed: GoogleIds) -> ProviderProfile | None:
        if not confirmed.matches(self.ids):
            return None
        # Retain every confirmed ID even if a place response only echoes one.
        return ProviderProfile(ids=GoogleIds(
            data_id=confirmed.data_id or self.ids.data_id,
            place_id=confirmed.place_id or self.ids.place_id,
            cid=confirmed.cid or self.ids.cid,
        ), coordinates=self.coordinates)


def _profile_key(store, domain: str, token: str) -> str:
    return f"{store.prefix}:local-rank-grid:gbp:v1:{request_digest([domain, token])[7:]}"


async def cache_profile(cache, profile: ProviderProfile, *, domain: str | None, ttl_seconds: int) -> None:
    """Only store ID-verified coordinates; don't replace a usable observation with a blank one."""
    if not domain or profile.coordinates is None or profile.ids.conflicting_ids:
        return
    try:
        for token in profile.ids.tokens():
            await cache.redis.set(_profile_key(cache, domain, token), profile.model_dump_json(), ex=ttl_seconds)
    except Exception:
        logger.warning("Local grid profile cache unavailable")


async def remember_profiles(cache, candidates, *, site_url: str, ttl_seconds: int) -> None:
    """These are provider observations, not a confirmation or a public preflight field."""
    try:
        domain = normalize_domain(site_url)
        if not domain or cache.redis is None:
            return
        for candidate in candidates:
            profile = candidate.provider_profile
            if not profile or not profile.ids.matches(confirmed_ids(candidate.public_gbp_url)):
                continue
            if candidate.website_url and normalize_domain(candidate.website_url) != domain:
                continue
            await cache_profile(cache, profile, domain=domain, ttl_seconds=ttl_seconds)
    except Exception:
        logger.warning("Local grid profile cache unavailable")


async def confirmed_profile(store, business: BusinessIdentity) -> ProviderProfile:
    # primary_location can be a preferred market, including for a website-only match.
    ids = confirmed_ids(business.public_gbp_url)
    domain = normalize_domain(str(business.site_url))
    if domain and not ids.conflicting_ids:
        try:
            for token in ids.tokens():
                raw = await store.redis.get(_profile_key(store, domain, token))
                if raw is not None:
                    profile = ProviderProfile.model_validate_json(raw).bound_to(ids)
                    if profile and profile.coordinates:
                        return profile
        except Exception:
            logger.warning("Local grid profile evidence unavailable")
    return ProviderProfile(ids=ids, coordinates=None)
