"""自动风险报告：通过正式扫描入口验证后台任务、行社互斥与失败重试。"""
from collections import Counter
from datetime import date, datetime
import logging
from threading import Event
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import sessionmaker


def test_select_auto_report_targets(api, monkeypatch):
    from backend.risk_scans import select_auto_report_targets

    def case(org, floors, signals=0):
        ids = ["TEST_METRIC_097", "TEST_METRIC_013", "TEST_METRIC_015", "TEST_METRIC_017"]
        evidence = [dict(org_id=org, indicator_id=key, indicator_name="实测指标", unit="%", data_date="2026-09-30",
                         usable=True, quality_status="valid", value="1", value_display="1%", evidence_id=key)
                    for key in [*ids[:floors], "deposit_growth"]]
        return SimpleNamespace(org_id=org, org_name=org, data_date="2026-09-30", evidence=evidence,
                               analysis={"signals": [dict(evidence_id="deposit_growth", dimension_id="credit_risk",
                                                          reason=f"线索{i}") for i in range(signals)]})

    def selected(cases):
        return [row["org_id"] for row in select_auto_report_targets(cases)]

    monkeypatch.delenv("RISK_AUTO_REPORT_MAX", raising=False)
    assert selected([case("C", 3), case("B", 3, 1), case("A", 3, 1), case("D", 4), case("E", 2)]) == [
        "D", "A", "B", "C"]
    assert selected(case(str(i), 3) for i in range(9)) == list("01234567")
    assert selected(case(str(i), 1) for i in range(6)) == list("01234")
    assert selected(case(str(i), 0, i) for i in range(5)) == list("432")
    assert selected([case("A", 0)]) == []
    monkeypatch.setenv("RISK_AUTO_REPORT_MAX", "0")
    assert selected([case("A", 4)]) == []


@pytest.fixture
def report_batch(api, tmp_path, monkeypatch):
    from backend import data_fetcher, risk_scans
    from backend.models import Base, Indicator, Observation, Organization, Snapshot

    # 极小合成批次使用真实扫描/归档与规则；仅模型合并、撰函使用可控的离线替身。
    engine = create_engine(f"sqlite:///{(tmp_path / 'reports.db').as_posix()}")
    Base.metadata.create_all(engine)
    sessions = sessionmaker(engine, expire_on_commit=False)
    for module in (risk_scans, data_fetcher):
        monkeypatch.setattr(module, "SessionLocal", sessions)
    monkeypatch.setenv("RISK_DATA_FETCHER", "local")
    monkeypatch.setenv("RISK_AUTO_REPORT_MAX", "3")
    day = date(2026, 9, 30)
    with sessions.begin() as db:
        db.add(Snapshot(id="batch", name="测试期次", data_date=day, source="test"))
        db.add(Indicator(id="TEST_METRIC_097", name="拨备覆盖率", unit="%", frequency="月", description="测试"))
        for i in range(82):
            db.add(Organization(id=str(i), code=str(i), name=f"测试{i}行", level=3))
        for org in "012":
            db.add(Observation(snapshot_id="batch", org_id=org, indicator_id="TEST_METRIC_097", value="135",
                               unit="%", data_date=day))
    monkeypatch.setattr(risk_scans.provider, "_run_request", lambda *args, **kwargs: {"executive_summary": "测试", "issues": []})
    yield sessions, engine
    engine.dispose()


def test_scan_queues_reports_and_retries_failed_only(api, report_batch, monkeypatch):
    from backend import risk_letter, risk_scans
    from backend.models import Letter, LetterHistory

    sessions, engine = report_batch
    entered = {org: Event() for org in "012"}
    release = Event()
    calls = Counter()

    def compose(case):
        calls[case.org_id] += 1
        entered[case.org_id].set()
        assert release.wait(15)
        if case.org_id == "1" and calls["1"] == 1:
            raise risk_letter.AnalysisError("测试模型生成失败")
        return f"{case.org_name}报告", {"trace": []}

    monkeypatch.setattr(risk_letter, "compose_risk_letter_with_trace", compose)
    try:
        response = api.post("/api/risk-scans", json={"snapshot_id": "batch"})
        assert response.status_code == 200, response.text
        scan = response.json()
        url = "/api/risk-scans/" + scan["id"]
        assert scan["status"] == "completed" and scan["auto_reports"]["status"] == "running"
        assert entered["0"].wait(5) and entered["1"].wait(5)
        detail = api.get(url).json()
        assert detail["observability"]["reports_finished_at"] is None
        progress = detail["auto_reports"]
        assert [item["status"] for item in progress["items"]] == ["running", "running", "queued"]
        blocked = api.post(url + "/societies/0/draft")
        assert (blocked.status_code, blocked.json()["detail"]) == (409, "正在自动生成该行社风险报告，请稍候")
        assert api.post(url + "/auto-reports").json()["status"] == "running"
        release.set()
        risk_scans.shutdown_auto_reports()
        detail = api.get(url).json()
        finished = datetime.fromisoformat(detail["observability"]["reports_finished_at"])
        assert finished >= datetime.fromisoformat(detail["observability"]["scan_visible_at"])
        progress = detail["auto_reports"]
        assert (progress["status"], progress["total"], progress["completed"], progress["failed"]) == ("partial", 3, 2, 1)
        assert progress["items"][1]["error"] == "测试模型生成失败"
        assert progress["started_at"] <= progress["updated_at"]

        release.clear()
        assert api.post(url + "/auto-reports").json()["completed"] == 2
        assert api.get(url).json()["observability"]["reports_finished_at"] is None
        release.set()
        risk_scans.shutdown_auto_reports()
        scan = api.get(url).json()
        assert datetime.fromisoformat(scan["observability"]["reports_finished_at"]) >= finished
        assert scan["auto_reports"]["status"] == "completed" and calls == {"0": 1, "1": 2, "2": 1}
        assert {org: row["revision"] for org, row in scan["letter_drafts"].items()} == dict.fromkeys("012", 1)
        assert api.post(url + "/auto-reports").json()["status"] == "completed"
        draft = api.post(url + "/societies/0/draft").json()
        with sessions.begin() as db:
            db.get(Letter, draft["id"]).status = "approved"
        assert api.post(url + "/auto-reports", json={"retry_failed_only": False}).json()["status"] == "running"
        risk_scans.shutdown_auto_reports()
        progress = api.get(url).json()["auto_reports"]
        assert [(row["org_id"], row["revision"]) for row in progress["items"]] == [("0", 1), ("1", 2), ("2", 2)]
        with sessions() as db:
            assert len(db.scalars(select(LetterHistory)).all()) == 5

        # 模型仍在生成时释放连接池，旧线程不得重开数据库写回；补跑接手未完成的草稿。
        release.clear()
        entered["1"].clear()
        entered["2"].clear()
        api.post(url + "/auto-reports", json={"retry_failed_only": False}).raise_for_status()
        assert entered["1"].wait(5) and entered["2"].wait(5)
        engine.dispose()
        release.set()
        risk_scans.shutdown_auto_reports()
        with sessions() as db:
            assert len(db.scalars(select(LetterHistory)).all()) == 5
        assert api.post(url + "/auto-reports").json()["status"] == "running"
        risk_scans.shutdown_auto_reports()
        progress = api.get(url).json()["auto_reports"]
        assert progress["completed"] == 3 and [r["revision"] for r in progress["items"]] == [1, 3, 3]
    finally:
        release.set()
        risk_scans.shutdown_auto_reports()


def test_failed_regeneration_archives_trace_and_keeps_successful_draft(api, report_batch, monkeypatch, caplog):
    from backend import risk_letter
    from backend.models import RiskCase

    sessions, _ = report_batch
    response = api.post("/api/risk-scans", json={"snapshot_id": "batch", "auto_generate_reports": False})
    response.raise_for_status()
    run_id = response.json()["id"]
    url = f"/api/risk-scans/{run_id}"
    draft_url = url + "/societies/0/draft"
    assert api.get(url).json()["letter_failures"] == {}

    diagnostics = {"trace": [{"tool": "submit_risk_letter", "isError": True}],
                   "runtime": {"mode": "demo"}, "mode": "demo", "truncated": False}
    message = "测试撰函校验失败"

    def failed(case):
        raise risk_letter.AnalysisError(message, diagnostics=diagnostics)

    monkeypatch.setattr(risk_letter, "compose_risk_letter_with_trace", lambda case: ("首版正文", {"trace": []}))
    response = api.post(draft_url)
    response.raise_for_status()
    original = response.json()
    with monkeypatch.context() as scoped, caplog.at_level(logging.WARNING, logger="backend.risk_scans"):
        scoped.setattr(risk_letter, "compose_risk_letter_with_trace", failed)
        failure = api.post(draft_url + "?regenerate=true")
        assert (failure.status_code, failure.json()["detail"]) == (502, message)
        assert api.post(url + "/societies/1/draft").status_code == 502
    assert f"风险报告生成失败 run_id={run_id} org_id=0 org_name=测试0行 regenerate=True error={message}" in caplog.messages
    scan = api.get(url).json()
    record = scan["letter_failures"]["0"]
    assert record == {**diagnostics, "org_id": "0", "org_name": "测试0行", "error": message,
                      "regenerate": True, "updated_at": record["updated_at"]}
    assert datetime.fromisoformat(record["updated_at"]).utcoffset().total_seconds() == 0
    assert scan["letter_drafts"]["0"] == original["diagnostics"]
    assert api.post(draft_url).json() == original
    with sessions() as db:
        assert db.get(RiskCase, original["case_id"]).analysis["letter_failure"] == record

    monkeypatch.setattr(risk_letter, "compose_risk_letter_with_trace", lambda case: ("修订正文", {"trace": []}))
    revised = api.post(draft_url + "?regenerate=true")
    revised.raise_for_status()
    assert (revised.json()["revision"], revised.json()["content"]) == (2, "修订正文")
    assert api.get(url).json()["letter_failures"] == {"1": scan["letter_failures"]["1"]}
    with sessions() as db:
        assert "letter_failure" not in db.get(RiskCase, original["case_id"]).analysis


def test_report_storage_lock_preserves_original_502(api, report_batch, monkeypatch, caplog):
    from backend import risk_letter, risk_scans

    response = api.post("/api/risk-scans", json={"snapshot_id": "batch", "auto_generate_reports": False})
    response.raise_for_status()
    url = "/api/risk-scans/" + response.json()["id"]

    def fail_draft(case):
        raise risk_letter.AnalysisError("测试撰函失败")

    def fail_lock(db, run_id):
        raise OperationalError("BEGIN IMMEDIATE", (), RuntimeError("database is locked"))

    monkeypatch.setattr(risk_letter, "compose_risk_letter_with_trace", fail_draft)
    monkeypatch.setattr(risk_scans, "_lock_scan", fail_lock)
    with caplog.at_level(logging.WARNING, logger="backend.risk_scans"):
        failed = api.post(url + "/societies/0/draft")
    assert (failed.status_code, failed.json()["detail"]) == (502, "测试撰函失败")
    assert any("风险报告失败记录写入失败" in message for message in caplog.messages)
    assert api.get(url).json()["letter_failures"] == {}


@pytest.mark.parametrize("queue_timeout", [True, False], ids=["queue-timeout", "failed-batch"])
def test_scan_failures_keep_stage_and_no_partial_cases(api, report_batch, monkeypatch, queue_timeout):
    from contextlib import nullcontext
    from backend import risk_scans
    from backend.llm_gate import llm_slot
    from backend.models import RiskCase

    sessions, _ = report_batch
    info = dict(code="PROVIDER_ERROR", phase="synthesize", http_status=503, batch_id="b002",
                message="模型服务暂时不可用", org_ids=["1"])
    summaries = [dict(batch_id="b002", wave_index=1, org_ids=["1"], status="failed", duration_ms=12,
                      requests=1, submit_attempts=0, first_submit_ok=False,
                      error_code=info["code"], error_message=info["message"])]

    def failed(*args, **kwargs):
        assert not queue_timeout, "排队超时时不能启动模型"
        raise risk_scans.AnalysisError(info["message"], error_info=info, diagnostics={
            "trace": [], "prompt_version": "v2+ab123456", "batch_summaries": summaries})

    monkeypatch.setattr(risk_scans.provider, "_run_request", failed)
    monkeypatch.setenv("RISK_LLM_MAX_CONCURRENCY", "1")
    monkeypatch.setenv("RISK_LLM_FAST_RESERVE", "0")
    monkeypatch.setenv("RISK_LLM_QUEUE_TIMEOUT_MS", "15")
    with llm_slot("select", 1000) if queue_timeout else nullcontext():
        response = api.post("/api/risk-scans", json={"snapshot_id": "batch"})
    assert response.status_code == 502
    error = response.json()["detail"]
    assert set(error) == {"run_id", "message"}
    detail = api.get("/api/risk-scans/" + error["run_id"]).json()
    obs = detail["observability"]
    assert detail["status"] == "failed" and obs["scan_visible_at"] is None and obs["scan_wall_ms"] >= 0
    assert obs["stages"]["fetch"]["status"] == obs["stages"]["validate"]["status"] == "ok"
    if queue_timeout:
        assert set(obs["stages"]) == {"fetch", "validate", "queue"}
        assert obs["stages"]["queue"]["status"] == "timeout" and obs["stages"]["queue"]["ms"] >= 15
        assert detail["error_info"]["code"] == "QUEUE_TIMEOUT" and detail["error_info"]["phase"] == "queue"
        assert obs["versions"]["prompt_version"] is None
    else:
        assert detail["error_info"] == info and detail["batch_summaries"] == summaries
        assert obs["versions"]["prompt_version"] == "v2+ab123456"
        assert obs["stages"]["synthesize"]["status"] == "failed"
        listed = api.get("/api/risk-scans").json()[0]
        assert "batch_summaries" not in listed and "batch_summaries" not in listed["selection"]["diagnostics"]
    with sessions() as db:
        assert db.scalar(select(RiskCase.id).where(RiskCase.run_id == error["run_id"])) is None


def test_old_scan_reads_missing_diagnostics_without_backfill(api, report_batch):
    from backend.models import AnalysisRun

    sessions, _ = report_batch
    response = api.post("/api/risk-scans", json={"snapshot_id": "batch", "auto_generate_reports": False})
    response.raise_for_status()
    run_id = response.json()["id"]
    with sessions.begin() as db:
        run = db.get(AnalysisRun, run_id)
        run.selection = {k: v for k, v in run.selection.items() if k != "observability"}
    detail = api.get("/api/risk-scans/" + run_id).json()
    assert all(detail[key] is None for key in ("observability", "error_info", "batch_summaries", "summary_stats"))
    with sessions() as db:
        assert "observability" not in db.get(AnalysisRun, run_id).selection
