"""用同一行社归档观测核对撰函规则与知识卡的连接。"""
from types import SimpleNamespace

from backend import risk_knowledge
from backend.risk_letter import build_letter_brief, evaluate_letter_rules


def case(values):
    rows = []
    for ident, value in values.items():
        item = risk_knowledge.INDICATORS[ident]
        rows.append(dict(org_id="A", indicator_id=ident, indicator_name=item["name"], value=str(value),
                         value_display=str(value), unit=item["unit"], evidence_id=ident, usable=True,
                         quality_status="valid", data_date="2026-09-30", rank=80, population=82,
                         rank_scope="province_societies"))
    return SimpleNamespace(org_id="A", org_name="甲", run_id="run", region_name="浙江",
                           data_date="2026-09-30", analysis={}, evidence=rows)


def test_letter_floors_guards_and_related_cards():
    problem = case({"TEST_METRIC_097": 149, "TEST_METRIC_013": 10, "TEST_METRIC_015": 8,
                    "TEST_METRIC_017": 7, "TEST_METRIC_024": 1, "TEST_METRIC_028": 1,
                    "npl_ratio": 2, "funds_npl_balance": 1, "TEST_METRIC_095": 1.7,
                    "TEST_METRIC_091": -1})
    result = evaluate_letter_rules(problem)
    assert {clue["rule_id"] for clue in result["mandatory_p0_clues"]} == {
        "provision_floor", "capital_floor", "tier1_floor", "core_tier1_floor", "npl_double_rise",
        "npl_pressure", "funds_npl", "margin_floor", "profit_decline"}
    brief = build_letter_brief(problem)
    assert result["global_rules"] == brief["global_rules"]
    assert result["knowledge_cards"] == brief["knowledge_cards"]
    cards = {card["name"]: card for card in brief["knowledge_cards"]}
    margin = cards["净息差"]
    assert cards["净息差同比增长点"]["definition"] and "净息差同比增长点" in margin["related_indicators"]
    assert brief["global_rules"] == risk_knowledge.get_global_rules()
    near = evaluate_letter_rules(case({"TEST_METRIC_013": 10.5}))
    assert [clue["rule_id"] for clue in near["mandatory_p0_clues"]] == ["capital_near_floor"]
    guarded = evaluate_letter_rules(case({"TEST_METRIC_073": 34, "funds_npl_balance": 0, "TEST_METRIC_091": 1}))
    assert not guarded["mandatory_p0_clues"]
    assert {guard["rule_id"] for guard in guarded["cautions"]} == {
        "no_positive_funds_npl", "low_funds_share", "positive_profit"}
