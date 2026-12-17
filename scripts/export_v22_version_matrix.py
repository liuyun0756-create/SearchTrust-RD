"""Generate offline fixtures for the complete PostgreSQL report lifecycle."""

import argparse
import gzip
from datetime import timedelta
from pathlib import Path

from pydantic import TypeAdapter
import sys
from uuid import UUID

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]

from app.jobs_v22.capability_inputs import generation_recipe
from app.jobs_v22.digest import canonical_json_bytes, verified_request_digest
from app.report_v22.action_advice import prepare_action_advice_input
from app.report_v22.capability import AnalysisInputManifest, instant
from app.report_v22.capability_public import build_public_capability_report
from app.report_v22.capability_service import build_service_capability_report
from app.report_v22.customer_report_version import promote_public_manifest
from app.report_v22.identity_input import prepare_identity_input
from app.report_v22.public_reassessment import reassess_public_report
from test_p1_02_customer_gbp_reviews import inputs as inherited_input, output_fixture
from test_p1_08_local_entity_coverage import local_entity_input


def industry_nine_input(local):
    """Exercise the extended keyword gate before and after SQL projects the base shape."""
    from collections import Counter
    from copy import deepcopy
    from app.jobs_v22.digest import request_digest
    from findings_helpers import seal

    original, request = deepcopy(local)
    manifest = promote_public_manifest(original, narrative=True, industry=True)
    sources = request.evidence_input.sources
    source = next(s for s in sources if s.kind == "serp")
    sample = source.payload
    for term in ("repiping Austin", "drain cleaning Austin", "HVAC contractor Austin",
                 "AC repair Austin", "furnace repair Austin", "Plumber near me"):
        run = deepcopy(sample.query_runs[0])
        run.query_index = len(sample.query_runs) + 1
        run.query = term
        for call in (run.maps_call, run.google_call):
            call.call_id = request_digest([term, call.engine])
            call.query = term
        for row in run.results:
            row.query = term
            row.call_id = (run.maps_call if row.result_type == "maps" else run.google_call).call_id
            row.record_id = request_digest([term, row.result_type])
            row.display_name = row.snippet = term
        if term == "Plumber near me":
            first = next(r for r in run.results if r.result_type == "maps")
            run.results.append(first.model_copy(update={
                "provider_cid": "953", "provider_place_id": "fixture-953", "provider_data_id": None,
                "record_id": request_digest([term, "unlinked"]), "display_name": "Fixture Plumbing",
                "url": None, "normalized_domain": None, "position": 1, "categories": ["Plumber"],
            }))
        sample.queries.append(term)
        sample.query_runs.append(run)
    request.evidence_input.context.queries = list(sample.queries)
    manifest.keyword_queries = list(sample.queries)
    sample.budget.logical_call_limit = 20
    sample.budget.logical_calls_planned = sample.budget.logical_calls_used = 18
    sample.budget.provider_attempts = 18
    sample.budget.provider_attempt_limit = 54
    sample.complete_query_count = sum(run.complete for run in sample.query_runs)
    counts = Counter(row.result_type for run in sample.query_runs for row in run.results)
    for count in sample.result_counts:
        count.count = counts[count.result_type]
    source = seal(source)
    for index, current in enumerate(sources):
        if current.kind == "serp":
            sources[index] = source
        if current.kind == "competitor":
            current.payload.market_snapshot_checksum = source.binding.payload_checksum
            sources[index] = seal(current)
    for ref in manifest.snapshots:
        ref.payload_checksum = next(s.binding.payload_checksum for s in sources if s.kind == ref.source_kind)
    manifest.generation_input_checksum = verified_request_digest(request.model_dump(mode="json"))
    manifest.input_checksum = verified_request_digest(manifest.model_dump(mode="json", exclude={"input_checksum"}))
    return manifest, request


def variants():
    local = local_entity_input()
    reviewed = output_fixture()[0]
    review_input = reviewed["manifest"], reviewed["request"]
    return (
        local,
        prepare_action_advice_input(*local),
        inherited_input(),
        review_input,
        (promote_public_manifest(review_input[0]), review_input[1]),
        (promote_public_manifest(local[0]), local[1]),
        (promote_public_manifest(review_input[0], narrative=True), review_input[1]),
        (promote_public_manifest(local[0], narrative=True), local[1]),
        (promote_public_manifest(review_input[0], narrative=True, industry=True), review_input[1]),
        industry_nine_input(local),
    )


def fixture(manifest, request):
    _, _, recipe = generation_recipe(manifest, request)
    report = build_public_capability_report(manifest, request)
    request_id = UUID("1d9a786c-d123-45dc-9faa-0b9a976a4f10")
    evaluated = (instant(report.generated_at) + timedelta(seconds=5)).isoformat().replace("+00:00","Z")
    branch = request.business_identity.selected_branch_ref
    reference = request.evidence_input.context.customer_public_gbp
    key = next(key for key in reference.entity_keys if key.value == branch)
    selection = {
        "branch_ref": f"{key.kind}:{key.value}",
        "operating_model": "service_area",
        "customers_can_visit": False,
        "reason": "Confirmed on the synthetic business fixture",
    }
    reassessed, updated, difference = reassess_public_report(
        report, request, selection, request_id=request_id, evaluated_at=evaluated,
    )
    _, _, new_recipe = generation_recipe(reassessed.input_manifest, updated)
    return {
        "manifest": manifest, "request": request, "recipe": recipe, "report": report,
        "review": {
            "request_id": str(request_id), "report": reassessed, "identity": updated.business_identity,
            "recipe": new_recipe, "difference": difference, "selection": selection,
            "expected_identity_revision": 0, "expected_delivery_revision": 0,
        },
    }


def historical_variants():
    """Generate the archived contracts from their original frozen inputs."""
    from test_p0_06_finding_status import labelled_service_fixture
    from test_p1_01_keyword_visibility import keyword_input
    from test_p1_02_gbp_comparison import comparison_input
    from test_p1_03_landing_pages import landing_input
    from test_p1_04_comparison_reasons import reasons_input
    from test_p1_05_identity import bound
    from test_v22_capability_service import inputs as service_input
    from test_zero_action_presentation import historical

    def retarget(manifest, ruleset):
        content = manifest.model_dump(mode="json", exclude={"input_checksum"})
        content["ruleset_version"] = ruleset
        content["input_checksum"] = verified_request_digest(content)
        return AnalysisInputManifest.model_validate_json(canonical_json_bytes(content))

    for version in range(1, 13):
        yield historical(version, "zero")

    rendered, request, _ = historical(7, "zero")
    for version in range(8, 13):
        manifest = retarget(rendered, f"v22_capability_public_v{version}")
        yield manifest, request, build_public_capability_report(manifest, request)

    manifest, identity_request, *_ = prepare_identity_input(*bound())
    yield manifest, identity_request, build_public_capability_report(manifest, identity_request)
    for make in (keyword_input, comparison_input, landing_input, reasons_input):
        manifest, request = make()
        yield manifest, request, build_public_capability_report(manifest, request)

    for version in range(1, 5):
        manifest, request, _ = service_input()
        manifest = retarget(manifest, f"v22_capability_service_v{version}")
        yield manifest, request, build_service_capability_report(manifest, request)
    yield labelled_service_fixture()


def export_historical(target, *, check):
    archived = []
    for manifest, request, report in historical_variants():
        _, _, recipe = generation_recipe(manifest, request)
        archived.append(dict(manifest=manifest, request=request, recipe=recipe, report=report))
    raw = canonical_json_bytes(TypeAdapter(list).dump_python(archived, mode="json"))
    if check:
        if gzip.decompress(target.read_bytes()) != raw:
            raise SystemExit(f"Historical frozen replay drift: {target.name}")
    else:
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("wb") as output:
            with gzip.GzipFile(fileobj=output, filename="", mode="wb", mtime=0) as archive:
                archive.write(raw)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--frontend-dir", type=Path, required=True)
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    target = args.frontend_dir / "src/lib/report-capability/fixtures/version-matrix"
    if not args.check:
        target.mkdir(parents=True, exist_ok=True)
    for manifest, request in variants():
        data = canonical_json_bytes(TypeAdapter(dict).dump_python(fixture(manifest, request), mode="json")) + b"\n"
        suffix = "-without-reviews" if manifest.customer_report_base_ruleset and not manifest.has_customer_reviews else ""
        path = target / f"{manifest.ruleset_version.removeprefix('v22_capability_public_')}{suffix}.json"
        if args.check:
            if path.read_bytes() != data:
                raise SystemExit(f"Version matrix fixture drift: {path.name}")
        else:
            path.write_bytes(data)
    export_historical(target.parent / "historical-versions/frozen.json.gz", check=args.check)


if __name__ == "__main__":
    main()
