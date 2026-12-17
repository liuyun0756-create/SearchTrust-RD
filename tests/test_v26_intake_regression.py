from types import SimpleNamespace

import pytest

from app.industry_profiles.catalog import supports_industry
from app.report_v22.public_presentation import bounded_limits


@pytest.mark.parametrize("service,country,expected", [
    ("Plumber", "US", True), ("HVAC contractor", "CA", True),
    ("Garage door supplier", "US", False), ("Plumber", "GB", False),
])
def test_generic_business_is_not_enrolled_by_account_alone(service, country, expected):
    scope = SimpleNamespace(primary_service=service, target_market=SimpleNamespace(country_code=country))
    assert supports_industry(scope) is expected


def test_fresno_nine_terms_keep_all_limit_sentences_inside_report_contract():
    limits = [f"Domain coverage for 'plumber Fresno {i}' (maps) remains unverified. " + "x" * 190
              for i in range(45)]
    for raw in [limits, ["\n".join(limits)]]:
        result = bounded_limits(raw)
        assert len(result) <= 40 and all(len(line) <= 2000 for line in result)
        assert "\n".join(result) == "\n".join(limits)
    assert bounded_limits(limits[:40]) == limits[:40]
