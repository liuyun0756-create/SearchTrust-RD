from copy import deepcopy

from app.report_v22.public_presentation import bounded_limits
from app.report_v22.public_report_budget import bound_public_graph
from app.report_v22.public_rule_catalog import AHEAD, DOMAIN, HTTP


def graph(rows):
    findings, evidence = [], []
    for i, (rule, term, channel) in enumerate(rows):
        evidence.append(dict(id=f"e{i}", observed_at="2026-12-21T00:00:00Z", object="url",
                             field_path=f"/results/{i}/url", limitations=[]))
        findings.append(dict(id=f"f{i}", rule_id=rule, severity="high" if rule == HTTP else "low",
                             target=f"{term} · {channel} · 1,2 · en · mobile", evidence_ids=[f"e{i}"],
                             observed_fact="Observed", limitations=[]))
    return dict(findings=findings, evidence=evidence, limitations=[], actions=[dict(
        id="ac_review_market_a", dependencies=[], finding_ids=[f["id"] for f in findings],
        target="sample", materials=[dict(body="Observed: sample\n\nRetest")], steps=["Target: sample"])])


def test_compresses_17_missing_pairs_and_four_map_gaps_before_ranking():
    terms = ["HVAC contractor near me", "AC repair", "duct cleaning", "furnace repair",
             "plumber", "repiping", "drain cleaning", "electrical services", "water heater repair", "sewer"]
    missing = ([(DOMAIN, q, "organic") for q in terms[:9]]
               + [(DOMAIN, q, "local_pack") for q in terms[:7]] + [(DOMAIN, terms[-1], "maps")])
    report = graph(missing + [(AHEAD, q, "maps") for q in terms[:4]])
    bound_public_graph(report)
    aggregate, = [f for f in report["findings"] if f["rule_id"] == DOMAIN]
    refs = {e["id"]: e["object"] for e in report["evidence"]}
    assert {refs[k] for k in aggregate["evidence_ids"]} == {f"{q} · {c}" for _, q, c in missing}
    assert len(report["findings"]) == 5
    assert len({a["id"] for a in report["actions"]}) == len(report["actions"]) == 7
    for action in report["actions"]:
        assert len(action["finding_ids"]) <= 20
        assert " · " in action["target"]
        for ref in action["materials"][0]["evidence_ids"]:
            if refs[ref] != "url":
                term, channel = refs[ref].split(" · ")
                assert term in action["target"] and channel in action["target"]


def test_budget_preserves_higher_priority_whole_graph_and_reports_all_drops():
    report = graph([(HTTP, "service", "site")] * 501)
    report["findings"][-1]["severity"] = "critical"
    report["contact_checks"] = [{"evidence_ids": ["e499"]}]
    bound_public_graph(report)
    assert len(report["findings"]) == 50 and len(report["evidence"]) == 500
    assert "e499" in {e["id"] for e in report["evidence"]}
    assert len(report["actions"][0]["finding_ids"]) == 20
    assert "f500" in report["actions"][0]["finding_ids"]
    assert set(report["actions"][0]["finding_ids"]) <= {f["id"] for f in report["findings"]}
    assert set(report["limitations"]) == {"451 lower priority findings omitted.",
        "1 lower priority evidence items omitted.", "30 lower priority action references omitted."}
    packed = bounded_limits(["x"*1900]*45)
    assert len(packed) == 40 and packed[-1].startswith("6 additional")
    short = graph([(DOMAIN, "plumbing", "maps")])
    original = deepcopy(short)
    bound_public_graph(short)
    assert short == original
