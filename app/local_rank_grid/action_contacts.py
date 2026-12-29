"""Project only the existing contact comparators' mismatch results."""

from app.local_rank_grid.action_content import display_url, safe_text
from app.local_rank_grid.action_models import ActionFact, GridAction, Omission
from app.local_rank_grid.comparison_profiles import source_of
from app.report_v22.business_identity_v2 import AlignmentIdentityV2, BusinessIdentityV2
from app.report_v22.customer_report_version import RULESET as CUSTOMER_REPORT_RULESET
from app.report_v22.evidence import build_evidence_index
from app.report_v22.opening_hours import inspect_hours
from app.report_v22.site_business_facts import build_site_business_facts
from app.report_v22.site_business_models import SiteBusinessFactsInput
from app.report_v22.site_business_selection import select_site_business_candidates
from app.report_v22.site_gbp_alignment import build_site_gbp_alignment
from app.report_v22.site_gbp_comparators import compare_phones


def _profile_address(gbp):
    # A query-only listing identifier is private. Keep the *saved* address,
    # and make it clear when the sanitized form is not a branch deep link.
    for saved in (gbp.payload.record.observed_public_gbp_url, gbp.payload.request_target.public_gbp_url):
        if url := display_url(saved):
            if url.rstrip("/").split("/")[-1] in {"maps", "maps.google.com", "place"}:
                return f"{url} (profile ID omitted)"
            return url
    return None


def _change(scope, name, label, gbp, value, sites, refs, detail):
    addresses = list(dict.fromkeys(f"{url} — {text}" for url, text in sites if url and text))
    profile = _profile_address(gbp)
    if not profile or not addresses or not all(safe_text(s) for s in [value, *addresses]):
        return Omission(**scope, reason="not_checked")
    return GridAction(
        **scope, where=f"Google Business Profile → {label} and the website → {label}",
        current=f"{name} on Google: {profile} — {value}\nWebsite: " + "\n".join(addresses),
        change_to="Confirm which value is correct, then use it in both places.",
        basis=[ActionFact(fact=detail, sources=refs)],
        confirm_first=f"Ask {name} to verify the correct {label.lower()} for this location.",
        check_after=f"Reopen the public profile and the listed pages. Compare the {label.lower()} again.",
    )


def _phone(request, scope, site, gbp):
    ctx = request.evidence_input.context
    identity = request.business_identity
    if isinstance(identity, BusinessIdentityV2):
        identity = AlignmentIdentityV2(identity, ctx.target_market)
    field = gbp.payload.record.fields.phone
    unknown = Omission(**scope, reason="not_checked")
    if field.state != "observed":
        return unknown
    country = identity.primary_location.country_code
    address = gbp.payload.record.fields.address
    # No need to rebuild a report or process rival or first-party evidence.
    evidence = build_evidence_index(request.evidence_input.model_copy(update={"sources": [site, gbp]}))
    facts = build_site_business_facts(SiteBusinessFactsInput(
        context=dict(case_id=ctx.case_id, report_type=ctx.report_type, site_url=ctx.site_url,
                     evaluated_at=ctx.evaluated_at), source=site, limits=request.site_business_limits),
        text_patterns=True, gbp_phone=field.value, gbp_address=address.value if address.state == "observed" else None,
        country=country, resource_limits=True,
        ruleset_version=CUSTOMER_REPORT_RULESET, html5_attributes=True)
    limits = request.site_gbp_alignment_limits
    alignment = build_site_gbp_alignment(
        context=ctx, identity=identity, facts=facts,
        selection=select_site_business_candidates(facts, identity, limits),
        site_source=site, public_source=gbp, evidence=evidence, limits=limits,
    ).alignment
    phone = next(row for row in alignment.fields if row.field == "phone")
    if phone.state in {"exact_match", "semantic_match", "partial_match"}:
        return Omission(**scope, reason="no_gap")
    if phone.state != "mismatch":
        return unknown
    sites = []
    refs = [source_of(gbp).at("/record/fields/phone/value")]
    for item in facts.candidates:
        if item.field != "phone" or not item.scalar_value:
            continue
        # One matching dial link is a veto even if it was not strong enough
        # to stand alone as a declared primary business contact.
        if compare_phones(item.scalar_value, field.value, country).state in {"exact_match", "semantic_match"}:
            return Omission(**scope, reason="no_gap")
        if set(item.evidence_ids).intersection(phone.site_evidence_ids):
            sites.append((display_url(item.final_url), item.scalar_value))
            refs.append(source_of(site).model_copy(update={
                "path": item.origins[0].origin_path, "collected_at": item.collected_at}))
    return _change(scope, identity.business_name, "Phone number", gbp, field.value, sites, refs,
                   "The website and Google Business Profile list different phone numbers.")


def _hours(request, scope, site, gbp):
    compared = inspect_hours(request, schema_vocab=True, html5_attributes=True)
    if compared["state"] != "mismatch":
        matched = compared["state"] in {"exact_match", "partial_match"}
        return Omission(**scope, reason="no_gap" if matched else "not_checked")
    rows = [r for r in compared["site_candidates"] if r["classification"] == "parsed"]
    google = compared["gbp_candidates"]
    refs = [source_of(gbp).model_copy(update={"path": r["path"]}) for r in google]
    for row in rows:
        page = site.payload.selected_pages[int(row["path"].split("/")[3])].deep_snapshot
        refs.append(source_of(site).model_copy(update={"path": row["path"], "collected_at": page.collected_at}))
    values = "\n".join(dict.fromkeys(r["raw"] for r in google))
    sites = [(display_url(r["url"]), r["raw"]) for r in rows]
    days = ", ".join(d.capitalize() for d in compared["compared_days"])
    return _change(scope, request.business_identity.business_name, "Opening hours", gbp, values, sites, refs,
                   f"The regular hours differ on at least one of the days compared: {days}.")


def contact_edits(request, ids, site, gbp):
    for kind, compare in (("phone_mismatch", _phone), ("hours_mismatch", _hours)):
        scope = dict(business_lines=ids, kind=kind)
        if not site or not gbp:
            yield Omission(**scope, reason="not_checked")
        else:
            yield compare(request, scope, site, gbp)
