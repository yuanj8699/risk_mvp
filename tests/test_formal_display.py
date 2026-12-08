"""公文的展示精度独立于归档、核验和证据引用。"""
from types import SimpleNamespace

import pytest


def test_failed_letter_submission_preserves_pi_diagnostics(monkeypatch):
    from backend.analysis import AnalysisError, provider

    trace = [{"tool": "submit_risk_letter", "error": {"message": "正文遗漏P0底线"}}]
    runtime = {"mode": "model"}

    def reject(*args):
        raise AnalysisError("提交失败", diagnostics={"trace": trace, "runtime": runtime, "truncated": True})

    monkeypatch.setattr(provider, "_request", reject)
    with pytest.raises(AnalysisError, match="最近一次提交错误：正文遗漏P0底线") as rejected:
        provider.draft_risk_letter({})
    assert rejected.value.diagnostics == {"trace": trace, "runtime": runtime, "mode": "pi-model", "truncated": True}


@pytest.mark.parametrize(("value", "unit", "expected"), [
    ("133.7127", "%", "133.71%"), ("226.03305", "%", "226.03%"),
    ("-1.225", "%", "-1.23%"), ("0.0049", "%", "0.00%"),
    ("-0.0049", "%", "0.00%"), ("-0.005", "％", "-0.01％"),
    ("0.00495", "个百分点", "0.00个百分点"), ("-0.0049", "百分点", "0.00百分点"),
    ("0.005", "个百分点", "0.01个百分点"), ("0", "个百分点", "0.00个百分点"),
    ("26819300", "元", "2,681.93万元"), ("99999999", "元", "10,000.00万元"),
    ("100000000", "元", "1.00亿元"), ("-150000000", "元", "-1.50亿元"),
    ("2172478.57", "万元", "217.25亿元"), ("8077676.12", "万元", "807.77亿元"),
    ("1690.27", "万元", "1,690.27万元"), ("1234.125", "万元", "1,234.13万元"),
    ("-1234.125", "元", "-0.12万元"), ("-0.001", "元", "0.00万元"),
    ("5000", "元", "0.50万元"), ("0", "元", "0.00万元"),
    ("1.236", "亿元", "1.24亿元"), ("0.85", "亿元", "8,500.00万元"),
    ("1234.565", "亿元", "1,234.57亿元"),
    ("77", "名", "第77名"),
])
def test_formal_display_uses_original_precision(value, unit, expected):
    from backend.risk_letter import format_formal_display

    assert format_formal_display(value, unit, "第77名" if unit == "名" else "已舍入的展示") == expected


@pytest.mark.parametrize(("value", "unit", "expected"), [
    ("0.0001", "个百分点", "0.00个百分点"), ("0.0001", "%", "0.00%"),
    ("0.0001", "万元", "0.00万元"), ("49", "元", "0.00万元"),
    ("50", "元", "+0.01万元"), ("0.005", "百分点", "+0.01百分点"),
])
def test_derived_display_adds_positive_sign_after_rounding(value, unit, expected):
    from backend.risk_letter import _derived_display

    assert _derived_display(value, unit, signed=True) == expected


def test_render_formats_prose_and_table_measurements():
    from backend.risk_letter import _render, fetch_org_metrics_for_case

    row = dict(indicator_id="ratio", indicator_name="覆盖率", value="133.7127", value_display="133.7127%",
               quality_status="valid", org_id="甲", usable=True, evidence_id="observed",
               unit="%", rank=77, population=82, data_date="2026-09-30")
    case = SimpleNamespace(org_id="甲", evidence=[row], data_date=row["data_date"], analysis={})
    metric, = fetch_org_metrics_for_case(case, include_history=True)["metrics"]
    assert metric["value"] == "133.7127" and metric["value_display"] == "133.7127%"
    assert metric["formal_display"] == metric["history"][0]["formal_display"] == "133.71%"
    rows = {
        "observed": row,
        "loan": dict(row, indicator_name="1000万元以上对公贷款", value="26819300", unit="元", value_display="26819300元"),
        "deposit": dict(row, indicator_name="存款余额", value="2172478.57", unit="万元", value_display="2,172,478.57万元"),
        "edge": dict(row, indicator_name="贷款余额（户均500000元）", value="99999999", unit="元", value_display="99,999,999元"),
    }
    content = _render({"issue_date": "2026年10月1日"}, {
        "title": "风险报告", "recipient": "甲行", "opening": "覆盖率226.03305%。",
        "overview": "截至2026-09-30，第77 / 82名，编号R12.3456，指标133.7127%。"
                    "临界金额10,000.00万元，另一笔为10,000万元。",
        "risk_sections": [{"heading": "跟踪92.32035个百分点的变动", "body": "小幅变动-0.00495百分点。"
                           "1000万元以上对公贷款余额26,819,300元，存款余额2,172,478.57万元。"}],
        "suggestions": [{"heading": "复核", "body": "请于15个工作日内复核。"
                         "分别核对5000元以内、1亿元以下和10000万元及以上各档。"}],
        "closing_requirement": "核实1.005个百分点变动。", "appendix_evidence_ids": list(rows),
    }, rows)
    assert "覆盖率226.03%。" in content
    assert "截至2026-09-30，第77 / 82名，编号R12.3456，指标133.71%。" in content
    assert "临界金额10,000.00万元，另一笔为1.00亿元。" in content
    assert "跟踪92.32个百分点的变动。小幅变动0.00百分点。" in content
    assert "1000万元以上对公贷款余额2,681.93万元，存款余额217.25亿元。" in content
    assert "核实1.01个百分点变动。" in content and "请于15个工作日内复核。" in content
    assert "分别核对5000元以内、1亿元以下和10000万元及以上各档。" in content
    assert "| 覆盖率 | 133.71% | 第 77 / 82 名 | 2026-09-30 |" in content
    assert "| 1000万元以上对公贷款 | 2,681.93万元 | 第 77 / 82 名 | 2026-09-30 |" in content
    assert "| 存款余额 | 217.25亿元 | 第 77 / 82 名 | 2026-09-30 |" in content
    assert "| 贷款余额（户均500000元） | 10,000.00万元 | 第 77 / 82 名 | 2026-09-30 |" in content


@pytest.mark.usefixtures("api")  # 导入 risk_scans 前绑定会话级临时数据库。
def test_verified_benchmark_keeps_unrounded_deviation_and_formal_display(monkeypatch):
    from backend import risk_scans
    from test_verification_layer import batch, DEFS, obs

    facts = [obs("A", "rate", "133.7127"), obs("B", "rate", "133.7119")]
    fetched = batch(facts)
    monkeypatch.setattr(risk_scans, "fetched_from_scan_archive", lambda db, run: fetched)
    monkeypatch.setattr(risk_scans, "INDICATORS", DEFS)
    from backend.metric_validator import validate_fetched_metrics

    run = SimpleNamespace(id="scan", selection={"risk_scan_result": {
        "validation_summary": validate_fetched_metrics(fetched, DEFS)}})
    case = SimpleNamespace(run_id=run.id, org_id="A", evidence=facts[:1])
    result = risk_scans.run_letter_verified_operator(None, run, case, "benchmark_deviation",
                                                     {"indicator_id": "rate", "baseline": "median"})
    assert result["status"] == "ok"
    focused, = result["rows"]
    assert (focused["value"], focused["formal_display"]) == ("133.7127", "133.71%")
    assert (focused["deviation"], focused["deviation_formal_display"]) == ("0.0004", "0.00个百分点")
    assert (result["summary"]["baseline_value"], result["summary"]["baseline_formal_display"]) == ("133.7123", "133.71%")

    from backend.services import ServiceError
    with pytest.raises(ServiceError, match="单家行社正式风险报告仅开放"):
        risk_scans.run_letter_verified_operator(None, run, case, "stress_test", {"formula_id": "npl_shock_provision_coverage"})


@pytest.fixture
def letter_submission():
    brief = {
        "org_name": "甲农商银行", "period_label": "2026年9月末",
        "business_overview": [{"evidence_id": "obs-1"}],
        "mandatory_p0_evidence_ids": ["obs-1"],
        "allowed_evidence_ids": ["obs-1"],
    }
    clean = {
        "title": "甲农商银行2026年9月末风险报告",
        "recipient": "甲农商银行",
        "opening": "截至2026年9月末，该行拨备覆盖率低于监管底线。",
        "overview": "截至2026年9月末，该行总资产规模平稳。",
        "risk_sections": [{"heading": "拨备覆盖率低于监管底线", "body": "9月末拨备覆盖率为133.71%，低于150%参考线，列全辖第77名。", "evidence_ids": ["obs-1"]}],
        "suggestions": [{"heading": "强化拨备管理", "body": "逐月核查拨备计提充足性并制定补提计划。"}],
        "closing_requirement": "该行在报告送达后15个工作日内书面报送整改方案。",
        "appendix_evidence_ids": ["obs-1"],
    }
    return brief, clean


def test_validate_letter_blocks_speculative_stress_and_fact_inference(letter_submission):
    from backend.analysis import AnalysisError
    from backend.risk_letter import validate_letter

    brief, clean = letter_submission
    validate_letter(brief, clean, ["obs-1"])
    with pytest.raises(AnalysisError, match="closing_requirement.*本函"):
        validate_letter(brief, {**clean, "closing_requirement": "收到本函后由专人跟踪。"}, ["obs-1"])
    for phrase, hit in (("全辖分位核验显示", "全辖分位核验"), ("分位反向组合", "分位反向组合"),
                        ("最低15%区间（第6位）", "最低15%区间"), ("反向分位组合", "反向分位组合"),
                        ("最高 12.5% 区间", "最高 12.5% 区间")):
        with pytest.raises(AnalysisError) as rejected:
            validate_letter(brief, {**clean, "overview": phrase}, ["obs-1"])
        assert all(token in str(rejected.value) for token in ("overview", hit, "客观数据", "源表排名"))

    with pytest.raises(AnalysisError, match="情景/压力测算"):
        validate_letter(brief, {
            **clean,
            "risk_sections": [{**clean["risk_sections"][0], "body": "情景测算显示，在不良贷款余额增加10%的假设下，拨备覆盖率将降至121.56%。"}],
        }, ["obs-1"])


    with pytest.raises(AnalysisError, match="风险现状段仅客观陈述数据与发展趋势"):
        validate_letter(brief, {
            **clean,
            "risk_sections": [{**clean["risk_sections"][0], "body": "拨备覆盖率为133.71%，水平偏低并非单期波动所致，需结合准备计提充足性一并核实。"}],
        }, ["obs-1"])


def test_validate_letter_returns_all_business_issues(letter_submission):
    from backend.analysis import AnalysisError
    from backend.risk_letter import validate_letter

    brief, letter = letter_submission
    brief["allowed_evidence_ids"].append("unread")
    letter["suggestions"] = []
    letter["risk_sections"][0].update(body="最低15%区间，并非单期波动。", evidence_ids=["unread"])
    letter["appendix_evidence_ids"] = ["outside"]
    letter["opening"] = "压力测算显示，风险加剧。"
    letter["closing_requirement"] = "   "
    cautions = [{"forbidden_patterns": ["风险加剧"], "message": "本期风险指标已回落"}]

    with pytest.raises(AnalysisError) as rejected:
        validate_letter(brief, letter, ["obs-1"], cautions)

    lines = str(rejected.value).splitlines()
    assert lines[0].startswith("风险报告：提交未通过，共发现 9 项问题")
    issues = lines[1:-1]
    assert len(issues) == 9
    assert all(issue.startswith(f"{i}. ") for i, issue in enumerate(issues, 1))
    for words in [
        ("opening", "压力测算"), ("opening", "本期风险指标已回落"),
        ("closing_requirement", "正文为空"), ("整改建议", "一一对应"),
        ("risk_sections[0].evidence_ids", "先查后引", "unread"),
        ("risk_sections[0].body", "最低15%区间"), ("risk_sections[0].body", "并非单期波动"),
        ("正文遗漏P0底线实测引用", "obs-1"), ("appendix_evidence_ids", "超出本行社实测白名单", "outside"),
    ]:
        assert any(all(word in issue for word in words) for issue in issues)


def test_letter_thresholds_and_history_from_observations():
    from backend.risk_letter import evaluate_letter_rules, fetch_org_metrics_for_case

    rows = []
    for ident, unit, values in [
        ("TEST_METRIC_097", "%", ["145", "140.5", "133.7127"]),
        ("TEST_METRIC_013", "％", ["10.9", "10.8", "10.7136"]),
        ("amount", "万元", ["0", "100", "125"]),
        ("npl_ratio", "%", ["1.9", "2.0", "2.3"]),
        ("TEST_METRIC_091", "%", ["1", "0", "-1"]),
    ]:
        for day, value in zip(("2026-07-31", "2026-08-31", "2026-09-30"), values):
            rows.append(dict(indicator_id=ident, indicator_name="实测指标", unit=unit, value=value,
                             org_id="甲", quality_status="valid", usable=True, data_date=day,
                             rank=80, population=82, value_display=value + unit, evidence_id=ident + day))
    case = SimpleNamespace(org_id="甲", data_date="2026-09-30", analysis={}, evidence=rows)
    clues = {r["rule_id"]: r.get("gap_to_target") for r in evaluate_letter_rules(case)["mandatory_p0_clues"]}
    provision, capital = clues["provision_floor"], clues["capital_near_floor"]
    assert clues["profit_decline"] is None
    assert (clues["npl_pressure"]["direction"], clues["npl_pressure"]["target"],
            clues["npl_pressure"]["met"], clues["npl_pressure"]["shortfall"]) == ("lte", "2", False, "0.3")
    assert (provision["gap"], provision["shortfall_formal_display"], provision["met"]) == (
        "-16.2873", "16.29个百分点", False)
    assert (capital["target"], capital["gap_formal_display"], capital["shortfall"], capital["met"]) == (
        "10.5", "0.21个百分点", "0", True)
    history = {r["indicator_id"]: r["history_summary"] for r in fetch_org_metrics_for_case(case, include_history=True)["metrics"]}
    summary = history["TEST_METRIC_097"]
    assert summary == {
        "period_count": 3, "from_date": "2026-07-31", "to_date": "2026-09-30",
        "latest_change": {"from_date": "2026-08-31", "to_date": "2026-09-30",
                          "change": "-6.7873", "unit": "个百分点", "formal_display": "-6.79个百分点"},
        "cumulative_change": {"from_date": "2026-07-31", "to_date": "2026-09-30",
                              "change": "-11.2873", "unit": "个百分点", "formal_display": "-11.29个百分点"},
    }
    assert history["amount"]["latest_change"] == {
        "from_date": "2026-08-31", "to_date": "2026-09-30", "change": "25", "unit": "万元",
        "formal_display": "+25.00万元", "growth_pct": "25.00", "growth_formal_display": "+25.00%",
    }
    assert (provision["target"], provision["shortfall"], capital["gap"]) == ("150", "16.2873", "0.2136")
    assert "growth_pct" not in history["amount"]["cumulative_change"]
