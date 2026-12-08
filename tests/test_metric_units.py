"""按同一单位口径核验成员、历史及源表合计，保留原始金额倍率。"""
from datetime import date
from types import SimpleNamespace

import pytest


@pytest.mark.parametrize("kind,catalog,observed,expected,usable", [
    ("rate", "%", "％", "百分比", True),
    ("rate", "百分率", "%", "％（百分比）", True),
    ("rate", "百分数", "百分比", "比率", True),
    ("delta", "百分点", "个百分点", "pct_pt", True),
    ("delta", "pct_pt", "pp", "百分点", True),
    ("amount", "元", "元", "万元/亿元", True),
    ("rate", "%", "元", "百分比", False),
    ("rate", "元", "%", "百分比", False),
    ("delta", "元", "元", "百分点", False),
    ("delta", "百分点", "%", "百分点", False),
    ("amount", "元", "万元", "金额（按源单位统一）", False),
])
def test_units_for_observations_and_source_totals(kind, catalog, observed, expected, usable):
    from backend.metric_validator import validate_fetched_metrics

    row = {"org_id": "A", "region_name": "东", "indicator_id": "m", "unit": observed, "value": "5",
           "quality_status": "valid", "usable": True, "issue": None, "data_date": "2026-09-30"}
    fetched = {
        "source": "quickbi", "organizations": [{"org_id": "A"}],
        "indicators": [{"indicator_id": "m", "indicator_name": "测试指标", "unit": catalog}],
        "latest": [row], "history": [{**row, "data_date": "2026-08-31"}], "missing": [], "missing_source": [],
        "source_totals": {"m": {"province": {**row, "org_id": "HQ"}, "regions": {"东": {**row, "org_id": "R"}}}},
    }
    summary = validate_fetched_metrics(fetched, {"m": {"metric_kind": kind, "unit_definition": expected}})
    detail, = summary["accounting_details"]
    assert row["usable"] is usable and fetched["history"][0]["usable"] is usable
    if usable:
        assert summary["unit_mismatches"] == []
        assert detail["source_province_total"] == "5" and detail["source_region_totals"] == {"东": "5"}
    else:
        assert summary["unit_mismatches"] == [{"org_id": "A", "indicator_id": "m", "unit": observed,
                                               "catalog_unit": catalog, "expected_unit": expected}]
        assert "source_province_total" not in detail and detail["source_region_totals"] == {}


def test_local_observation_quality_accepts_percent_aliases_and_rejects_currency():
    from backend.services import observation_issue

    day = date(2026, 9, 30)
    obs = SimpleNamespace(quality_status="valid", value=5, unit="％", data_date=day)
    catalog = SimpleNamespace(unit="%", frequency="日")
    snapshot = SimpleNamespace(data_date=day)
    assert observation_issue(obs, catalog, snapshot) is None
    obs.unit = "元"
    assert observation_issue(obs, catalog, snapshot) == "指标单位与目录不一致"
