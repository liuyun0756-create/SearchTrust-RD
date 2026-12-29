"""Read already bound, frozen sources. An ID conflict cannot be repaired by a name or host."""

from __future__ import annotations

from dataclasses import dataclass

from app.local_rank_grid.comparison_metrics import (
    categories, compare, compare_categories, daily_hours, numeric, observed, profile_link,
    review_observations, review_order, service_page,
)
from app.local_rank_grid.comparison_models import Observation, RivalComparison
from app.local_rank_grid.identity import confirmed_ids, google_ids, grid_rival_ids
from app.local_rank_grid.provenance import Source, grid_source
from app.report_v22.opening_hours import DAYS


def source_of(source) -> Source:
    return Source(source=source.kind, snapshot_id=source.binding.snapshot_id, path="/payload",
                  collected_at=source.binding.fetched_at)


def _public_field(public, key):
    field = getattr(public.record.fields, key, None) if public else None
    return field.value if field and field.state == "observed" else None


def _public_match(source, customer):
    if not source or source.binding.identity_match_status != "matched":
        return None
    public = source.payload
    ids = google_ids({key.kind: key.value for key in public.record.observed_entity_keys})
    if (public.collection_status == "succeeded" and public.identity_match_status == "matched"
            and customer.matches(ids)):
        return public
    return None


def customer_matches(grid, business, public_source):
    identity = grid.center.customer
    if not business or not identity.matches(confirmed_ids(business.public_gbp_url)):
        return False
    # A retained v2 branch is a second identity assertion, not a label.
    if branch := getattr(business, "selected_branch_ref", None):
        public = _public_match(public_source, identity)
        keys = {k.value for k in public.record.observed_entity_keys} if public else set()
        if branch not in keys | {identity.place_id, identity.data_id, identity.cid}:
            return False
    return True


def _rows(grid, identity):
    root = grid_source(grid)
    rows = []
    for i, line in enumerate(grid.businesses):
        for j, point in enumerate(line.points):
            if not point.queried_at or point.status == "failed":
                continue
            for k, row in enumerate(point.listings):
                if identity.matches(row):
                    ref = root.at(f"/businesses/{i}/points/{j}/listings/{k}", point.queried_at)
                    rows.append((row, ref))
    return sorted(rows, key=lambda pair: pair[1].collected_at, reverse=True)


@dataclass(frozen=True)
class Profile:
    categories: Observation
    rating: Observation
    review_count: Observation
    hours: dict[str, Observation]
    link: Observation
    reviews: Observation
    replies: Observation
    site: Observation


def _profile(rows, fallback, *, reviews, inventory, site_source, signals, public=None):
    def field(key, *, transform=None):
        # Resolve fields independently. An empty latest observation cannot erase an older value.
        for row, ref in rows:
            value = getattr(row, key)
            if value is not None and value != []:
                return observed(transform(value) if transform else value, ref.at("/" + key))
        if rows:
            return observed(None, rows[0][1].at("/" + key))
        if public:
            key = "website_url" if key == "website" else key
            if key == "operating_hours" and not _public_field(public, key):
                key = "hours"
            value = _public_field(public, key)
            path = "/record/fields" + ("/" + key if hasattr(public.record.fields, key) else "")
            return observed(transform(value) if transform else value, fallback.at(path))
        return observed(None, fallback)

    return Profile(
        categories=field("categories", transform=categories), rating=field("rating"), review_count=field("review_count"),
        hours=daily_hours(field("operating_hours")), link=field("website", transform=profile_link),
        reviews=reviews[0], replies=reviews[1], site=service_page(inventory, site_source, signals),
    )


def customer_profile(grid, sources, business, confirmation, signals):
    identity = grid.center.customer
    rows = _rows(grid, identity)
    source = sources.get("public_gbp")
    public = _public_match(source, identity)
    ref = source_of(source) if source else grid_source(grid)
    sample = getattr(public, "review_sample", None)
    reviews = review_observations(sample, ref.at("/review_sample") if sample else ref, customer=True)
    site = sources.get("site")
    inventory = site.payload if site and site.binding.identity_match_status == "matched" else None
    profile = _profile(rows, ref, public=public, reviews=reviews, signals=signals, inventory=inventory,
                       site_source=source_of(site) if site else confirmation)

    address_sources = [confirmation]
    if rows:
        visible = rows[0][0].address_state == "shown"
        address_sources.append(rows[0][1].at("/address_state"))
    else:
        visible = bool(_public_field(public, "address"))
        address_sources.append(ref.at("/record/fields/address") if public else grid_source(grid))
    mode = getattr(business.operating_model, "value", business.operating_model)
    if _public_field(public, "service_area_business") is True:
        address_sources.append(ref.at("/record/fields/service_area_business"))
        visible = False
    return profile, visible and mode != "service_area", address_sources


def _research(source, confirmed, identity):
    if not source or source.binding.identity_match_status != "matched":
        return None
    if not any(identity.matches(confirmed_ids(c.public_gbp_url)) for c in confirmed):
        return None
    for i, item in enumerate(source.payload.competitors):
        if not identity.matches(confirmed_ids(item.competitor.public_gbp_url)):
            continue
        profile = item.public_gbp
        samples = None
        if profile and item.public_gbp_status != "unavailable":
            ids = google_ids(dict(cid=profile.provider_cid, data_id=profile.provider_data_id,
                                  place_id=profile.provider_place_id))
            link = confirmed_ids(profile.public_gbp_url)
            if any(key.conflicting_ids or (key.tokens() and not identity.matches(key)) for key in (ids, link)):
                continue
            if identity.matches(ids) and item.reviews_status != "unavailable":
                samples = item.reviews
        return (source_of(source).at(f"/competitors/{i}"), samples, item.site_inventory)
    return None


def rival_profile(grid, score, sources, confirmed, signals):
    # Use the selected branch even when it had no website or did not make the default panel.
    identity = grid_rival_ids(grid, score.cid)
    rows = _rows(grid, identity)
    source = sources.get("competitor")
    ref = source_of(source) if source else grid_source(grid)
    research = _research(source, confirmed, identity)
    if research:
        ref, samples, inventory = research
        reviews = review_observations(samples, ref.at("/reviews"), customer=False)
        site_source = ref.at("/site_inventory") if inventory else ref
    else:
        reviews = review_observations(None, ref, customer=False)
        site_source, inventory = ref, None
    return _profile(rows, grid_source(grid), reviews=reviews, inventory=inventory, site_source=site_source, signals=signals)


def compare_profiles(name, customer: Profile, rival: Profile, signals) -> RivalComparison:
    def hours(left, right):
        return "equal" if left == right else "different"

    return RivalComparison(
        name=name,
        categories=compare_categories(customer.categories, rival.categories, signals),
        rating=compare(customer.rating, rival.rating, numeric),
        review_count=compare(customer.review_count, rival.review_count, numeric),
        reviews_90d=compare(customer.reviews, rival.reviews, review_order),
        replies=compare(customer.replies, rival.replies),
        operating_hours={day: compare(customer.hours[day], rival.hours[day], hours) for day in DAYS},
        profile_link=compare(customer.link, rival.link),
        service_page=compare(customer.site, rival.site),
    )
