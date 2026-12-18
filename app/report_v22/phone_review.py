"""A limited NAP observation, never a replacement for a full contact check."""
from datetime import timedelta

from app.report_v22.evidence_bindings import eligibility, host
from app.report_v22.keyword_visibility import bound_listing_ids
from app.report_v22.site_gbp_comparators import normalize_phone


def phone_review_note(request, checks, links):
    """Only describe repeated same-site dial links. Never infer branch ownership
    from a link or turn incomplete coverage into a confirmed site-wide mismatch.
    """
    if not links or not any(c["field"] == "phone" and c.get("not_checked_reason") in {
            "site_content_not_checked", "identity_unresolved"} for c in checks):
        return None
    ctx = request.evidence_input.context
    sources = {s.kind: s for s in request.evidence_input.sources}
    site, profile = sources.get("site"), sources.get("public_gbp")
    country = request.business_identity.country_code
    if (not site or not profile or not country or not bound_listing_ids(request)
            or eligibility(site, ctx.evaluated_at) or eligibility(profile, ctx.evaluated_at)
            or abs(site.payload.completed_at - profile.payload.completed_at) >
            timedelta(days=request.site_gbp_alignment_limits.max_comparison_age_days)):
        return None
    fields = profile.payload.record.fields
    domain = host(ctx.site_url)
    if (fields.website_url.state != "observed" or host(fields.website_url.value) != domain
            or fields.phone.state != "observed" or not fields.phone.value):
        return None
    gbp = normalize_phone(fields.phone.value, country).normalized_key
    pages = {url for url, _ in links if host(url) == domain}
    if not gbp or len(pages) < 2:
        return None
    numbers = {normalize_phone(value, country).normalized_key
               for value in {value for url, value in links if url in pages}}
    if len(numbers) != 1 or None in numbers or gbp in numbers:
        return None
    return (f"Phone check: call links on {len(pages)} sampled pages dial {numbers.pop()}; "
            f"Google lists {gbp}. One may be a tracking number. Verify that both reach your business.")
