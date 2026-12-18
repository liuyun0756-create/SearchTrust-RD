from app.report_v22.phone_review import phone_review_note
from test_a3_identity_inheritance import saved_confirmation


def test_a_changed_site_number_alone_does_not_revoke_a_bound_branch(monkeypatch):
    from app.report_v22 import identity_inheritance as inheritance
    manifest, request, saved = saved_confirmation()
    keys, match = inheritance.assess_bound_profile(request, include_observed_url=True)
    assert match.domain_match
    monkeypatch.setattr(inheritance, "assess_bound_profile", lambda *a, **kw: (
        keys, match.model_copy(update={"phone_match":False})))
    bound, _ = inheritance.inherit_identity(manifest, request, inheritance.PinnedIdentity.model_validate(saved))
    assert bound.identity_inheritance.branch == "retained"


def test_only_repeated_same_host_links_can_prompt_a_limited_review():
    _, request, _ = saved_confirmation()
    domain = request.business_identity.normalized_domain
    checks = [{"field":"phone", "not_checked_reason":"site_content_not_checked"}]
    links = [(f"https://{domain}/{path}", "5596010833") for path in ["services","about"]]
    note = phone_review_note(request, checks, links)
    assert "tracking number" in note and "+15596010833" in note
    assert phone_review_note(request, checks, links[:1]) is None
    assert phone_review_note(request, checks, links + [(links[0][0], "5595125942")]) is None
    assert phone_review_note(request, checks, [links[0], ("https://other.test", "5596010833")]) is None
    assert phone_review_note(request, [{"field":"phone","result":"match"}], links) is None
